"""Sebességteszt: előre megadott kérdések több helyi Ollama-modellnek.

Minden modellnek feltesszük a konfigban megadott kérdéseket (egyenként,
előzmény nélkül), és mérjük:
    - betöltési időt (a modell memóriába töltése, az első kérdés előtt külön mérve)
    - teljes válaszidőt és az első válasz-tokenig eltelt időt (gondolkodás után)
    - a kérdés feldolgozásának és a válasz generálásának sebességét (token/s)
A végén táblázatot ír a konzolra, és elmenti Markdown + CSV formában a
benchmark_results/ mappába (a Markdown a válaszokat is tartalmazza).

Minden beállítás (modellek, kérdések, max. token, gondolkodás, eszközök…)
a benchmark.toml fájlban van.

Használat:
    python benchmark.py               # a benchmark.toml alapján
    python benchmark.py masik.toml    # másik konfigfájllal
"""
import asyncio
import csv
import json
import logging
import statistics
import sys
import time
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import httpx

import tools  # a llm_chat importja tölti be a .env-et
from llm_chat import OLLAMA_URL, SYSTEM_PROMPT, clean

logging.getLogger("httpx").setLevel(logging.WARNING)  # ne írjon ki minden HTTP-kérést

HERE = Path(__file__).parent
MAX_TOOL_ROUNDS = 3
DEFAULT_CONFIG = HERE / "benchmark.toml"


@dataclass
class Config:
    questions: list[str]
    models: list[str] = field(default_factory=list)   # üres = az összes letöltött
    max_tokens: int = 512
    temperature: float = 0.0
    think: bool | None = None                         # None = nem állítjuk ("auto")
    tools: bool = False
    keep_loaded: bool = False
    output_dir: Path = HERE / "benchmark_results"

    @classmethod
    def load(cls, path: Path) -> "Config":
        with path.open("rb") as f:
            data = tomllib.load(f)
        known = set(cls.__dataclass_fields__)
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"ismeretlen beállítás(ok): {', '.join(sorted(unknown))}")
        if not data.get("questions"):
            raise ValueError("a 'questions' lista üres vagy hiányzik")
        think = data.get("think", "auto")
        if think not in (True, False, "auto"):
            raise ValueError('a think értéke "auto", true vagy false lehet')
        data["think"] = None if think == "auto" else think
        if "output_dir" in data:
            data["output_dir"] = HERE / data["output_dir"]
        return cls(**data)


@dataclass
class Result:
    model: str
    question_no: int
    question: str
    answer: str = ""
    error: str = ""
    total_s: float = 0.0          # teljes válaszidő (falióra)
    ttft_s: float = 0.0           # első válasz-tokenig eltelt idő
    prompt_tokens: int = 0
    prompt_tps: float = 0.0       # kérdés feldolgozása, token/s
    eval_tokens: int = 0          # összes generált token (gondolkodással együtt)
    thinking_tokens: int = 0      # ebből gondolkodás (közelítés: a streamelt darabok száma)
    eval_tps: float = 0.0         # válasz generálása, token/s
    rounds: int = 0
    tools_used: list[str] = field(default_factory=list)
    done_reason: str = ""


@dataclass
class ModelSummary:
    model: str
    load_s: float
    results: list[Result]

    def _ok(self) -> list[Result]:
        return [r for r in self.results if not r.error]

    def avg(self, attr: str) -> float:
        values = [getattr(r, attr) for r in self._ok()]
        return statistics.mean(values) if values else 0.0

    @property
    def total_eval_tps(self) -> float:
        """Súlyozott átlag: összes generált token / összes generálási idő."""
        ok = self._ok()
        dur = sum(r.eval_tokens / r.eval_tps for r in ok if r.eval_tps)
        return sum(r.eval_tokens for r in ok) / dur if dur else 0.0

    @property
    def errors(self) -> int:
        return len(self.results) - len(self._ok())


# --- Ollama hívások -----------------------------------------------------------
http = httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=600.0, write=10.0, pool=10.0))


async def installed_models() -> list[str]:
    r = await http.get(f"{OLLAMA_URL}/api/tags")
    r.raise_for_status()
    return sorted(m["name"] for m in r.json().get("models", []))


async def load_model(model: str) -> float:
    """Hidegen betölti a modellt, és egy 1 tokenes kéréssel be is melegíti.

    Visszaadja az Ollama által mért betöltési időt (s). A bemelegítés miatt az
    első tesztkérdés ideje már nem tartalmazza a GPU/CPU „felpörgését”.
    """
    await unload_model(model)  # ha egy korábbi futásból bent maradt, a betöltés 0 s lenne
    r = await http.post(f"{OLLAMA_URL}/api/generate", json={
        "model": model, "prompt": "Szia", "stream": False, "options": {"num_predict": 1},
    })
    if r.status_code == 404:
        raise RuntimeError(f"a '{model}' modell nincs letöltve (ollama pull {model})")
    r.raise_for_status()
    return r.json().get("load_duration", 0) / 1e9


async def unload_model(model: str) -> None:
    """Kiveszi a modellt a memóriából, hogy a következő ne versenyezzen vele a RAM-ért."""
    try:
        await http.post(f"{OLLAMA_URL}/api/chat",
                        json={"model": model, "messages": [], "keep_alive": 0})
    except httpx.HTTPError:
        pass


async def ask(model: str, no: int, question: str, cfg: Config) -> Result:
    res = Result(model, no, question)
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": question}]
    p_dur = e_dur = 0.0
    first_token_at = None
    buf = ""
    final: dict = {}
    start = time.monotonic()
    try:
        for round_no in range(MAX_TOOL_ROUNDS + 1):
            payload: dict = {
                "model": model,
                "messages": messages,
                "stream": True,
                "options": {"num_predict": cfg.max_tokens, "temperature": cfg.temperature},
            }
            if cfg.tools and round_no < MAX_TOOL_ROUNDS:
                payload["tools"] = tools.schemas()
            if cfg.think is not None:
                payload["think"] = cfg.think

            buf = ""
            tool_calls: list[dict] = []
            res.rounds += 1
            async with http.stream("POST", f"{OLLAMA_URL}/api/chat", json=payload) as r:
                r.raise_for_status()
                async for line in r.aiter_lines():
                    if not line.strip():
                        continue
                    chunk = json.loads(line)
                    if "error" in chunk:
                        raise RuntimeError(chunk["error"])
                    msg = chunk.get("message", {})
                    if msg.get("thinking"):
                        res.thinking_tokens += 1
                    if msg.get("tool_calls"):
                        tool_calls.extend(msg["tool_calls"])
                    piece = msg.get("content", "")
                    if piece:
                        if first_token_at is None:
                            first_token_at = time.monotonic()
                        buf += piece
                    if chunk.get("done"):
                        final = chunk
            res.prompt_tokens += final.get("prompt_eval_count", 0)
            p_dur += final.get("prompt_eval_duration", 0) / 1e9
            res.eval_tokens += final.get("eval_count", 0)
            e_dur += final.get("eval_duration", 0) / 1e9

            if not tool_calls:
                break
            messages.append({"role": "assistant", "content": buf, "tool_calls": tool_calls})
            for call in tool_calls:
                fn = call.get("function", {})
                name = fn.get("name", "")
                result = await tools.call(name, fn.get("arguments") or {})
                messages.append({"role": "tool", "tool_name": name, "content": result})
                args = fn.get("arguments") or {}
                if isinstance(args, dict) and args:   # a paraméterek is látszódjanak
                    name += "(" + ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}"
                                            for k, v in args.items()) + ")"
                res.tools_used.append(name)
    except Exception as e:  # noqa: BLE001 – a hiba a táblázatba kerül, a teszt megy tovább
        res.error = f"{type(e).__name__}: {e}"

    end = time.monotonic()
    res.total_s = end - start
    res.ttft_s = (first_token_at or end) - start
    res.prompt_tps = res.prompt_tokens / p_dur if p_dur else 0.0
    res.eval_tps = res.eval_tokens / e_dur if e_dur else 0.0
    res.done_reason = final.get("done_reason", "")
    res.answer = clean(buf).strip()
    return res


# --- kimenet ------------------------------------------------------------------
def md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\r", "").replace("\n", "<br>")


def short(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def print_table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [max(len(h), *(len(r[i]) for r in rows)) for i, h in enumerate(headers)]
    line = "  ".join(h.ljust(w) for h, w in zip(headers, widths))
    print(line)
    print("-" * len(line))
    for r in rows:
        print("  ".join(c.rjust(w) if i else c.ljust(w) for i, (c, w) in enumerate(zip(r, widths))))


SUMMARY_HEADERS = ["Modell", "Betöltés (s)", "Átl. válaszidő (s)", "Átl. első token (s)",
                   "Kérdés tok/s", "Generálás tok/s", "Átl. token", "Átl. gondolkodás", "Hiba"]


def summary_rows(summaries: list[ModelSummary]) -> list[list[str]]:
    rows = []
    for s in sorted(summaries, key=lambda s: s.total_eval_tps, reverse=True):
        rows.append([
            s.model, f"{s.load_s:.1f}", f"{s.avg('total_s'):.1f}", f"{s.avg('ttft_s'):.2f}",
            f"{s.avg('prompt_tps'):.1f}", f"{s.total_eval_tps:.1f}",
            f"{s.avg('eval_tokens'):.0f}", f"{s.avg('thinking_tokens'):.0f}", str(s.errors),
        ])
    return rows


def write_markdown(path: Path, summaries: list[ModelSummary], questions: list[str],
                   cfg: Config) -> None:
    out = [
        f"# LLM sebességteszt – {datetime.now():%Y-%m-%d %H:%M}",
        "",
        f"Ollama: `{OLLAMA_URL}` · max. tokenek: {cfg.max_tokens} · "
        f"temperature: {cfg.temperature} · "
        f"think: {'auto' if cfg.think is None else str(cfg.think).lower()} · "
        f"eszközök: {'be' if cfg.tools else 'ki'}",
        "",
        "## Összesítés",
        "",
        "| " + " | ".join(SUMMARY_HEADERS) + " |",
        "|" + "|".join(["---"] + ["---:"] * (len(SUMMARY_HEADERS) - 1)) + "|",
    ]
    out += ["| " + " | ".join(r) + " |" for r in summary_rows(summaries)]
    out += ["", "## Válaszok kérdésenként", ""]
    for no, q in enumerate(questions, 1):
        out += [f"### {no}. {q}", "",
                "| Modell | Idő (s) | Első token (s) | Token | Gondolkodás | Generálás tok/s | Leállás | Válasz |",
                "|---|---:|---:|---:|---:|---:|---|---|"]
        for s in summaries:
            r = next(r for r in s.results if r.question_no == no)
            answer = f"**HIBA:** {r.error}" if r.error else r.answer
            if r.tools_used:
                answer = f"*(eszközök: {', '.join(r.tools_used)})*<br>{answer}"
            out.append(f"| {s.model} | {r.total_s:.1f} | {r.ttft_s:.2f} | {r.eval_tokens} | "
                       f"{r.thinking_tokens} | {r.eval_tps:.1f} | {r.done_reason} | {md_cell(answer)} |")
        out.append("")
    path.write_text("\n".join(out), encoding="utf-8")


def write_csv(path: Path, summaries: list[ModelSummary]) -> None:
    # utf-8-sig + pontosvessző: a magyar Excel így helyesen nyitja meg
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        fields = list(asdict(summaries[0].results[0]).keys()) + ["load_s"]
        w = csv.DictWriter(f, fieldnames=fields, delimiter=";")
        w.writeheader()
        for s in summaries:
            for r in s.results:
                row = asdict(r)
                row["tools_used"] = ", ".join(r.tools_used)
                row["load_s"] = round(s.load_s, 2)
                for k, v in row.items():
                    if isinstance(v, float):
                        row[k] = f"{v:.2f}".replace(".", ",")
                w.writerow(row)


# --- főprogram ----------------------------------------------------------------
async def main() -> int:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_CONFIG
    try:
        cfg = Config.load(path)
    except (OSError, tomllib.TOMLDecodeError, ValueError, TypeError) as e:
        print(f"Hibás vagy hiányzó konfig ({path}): {e}")
        return 1
    questions = cfg.questions
    models = cfg.models
    try:
        if not models:
            models = await installed_models()
    except httpx.HTTPError as e:
        print(f"Az Ollama nem érhető el ({OLLAMA_URL}): {e}")
        return 1
    if not models:
        print("Nincs letöltött modell. Tölts le egyet: ollama pull qwen3:4b-instruct")
        return 1

    print(f"{len(models)} modell × {len(questions)} kérdés: {', '.join(models)}\n")
    summaries: list[ModelSummary] = []
    try:
        for model in models:
            print(f"== {model} ==")
            try:
                load_s = await load_model(model)
            except (RuntimeError, httpx.HTTPError) as e:
                print(f"  kihagyva: {e}\n")
                continue
            print(f"  betöltés: {load_s:.1f} s")
            results = []
            for no, q in enumerate(questions, 1):
                r = await ask(model, no, q, cfg)
                results.append(r)
                status = f"HIBA: {r.error}" if r.error else short(r.answer, 60)
                print(f"  {no}. {r.total_s:6.1f} s  {r.eval_tps:6.1f} tok/s  {r.eval_tokens:4d} tok ({r.thinking_tokens:4d} gond.)  {status}")
            summaries.append(ModelSummary(model, load_s, results))
            if not cfg.keep_loaded:
                await unload_model(model)
            print()
    finally:
        await http.aclose()
        await tools.aclose()

    if not summaries:
        print("Egyetlen modellt sem sikerült tesztelni.")
        return 1

    print("Összesítés (generálási sebesség szerint):\n")
    print_table(SUMMARY_HEADERS, summary_rows(summaries))

    cfg.output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    md_path = cfg.output_dir / f"benchmark_{stamp}.md"
    csv_path = cfg.output_dir / f"benchmark_{stamp}.csv"
    write_markdown(md_path, summaries, questions, cfg)
    write_csv(csv_path, summaries)
    print(f"\nRészletes eredmény (válaszokkal): {md_path}\nCSV: {csv_path}")
    return 0


if __name__ == "__main__":
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(asyncio.run(main()))
