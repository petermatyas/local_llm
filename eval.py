"""Modell-összehasonlító kérdéssor (TERV.md 11. pont): helyes eszköz %, helyes paraméter %,
válaszidő. Új modell vagy prompt-módosítás előtt ezt érdemes lefuttatni.

    python eval.py                      # tests/eval_questions.yaml
    python eval.py masik_kerdessor.yaml

A beállítások (modellek, registry, think, temperature) a kérdésfájl elején vannak.
Csak a modell első döntését nézi (eszköz + paraméterek); az eszközök nem futnak le, így
InfluxDB és MQTT nem kell. A rendszerprompt, az eszközleírások és a szenzor-előszűrés
ugyanaz, mint a botban. Eredmény: Markdown-táblázat az output_dir mappában.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
DEFAULT_FILE = ROOT / "tests" / "eval_questions.yaml"


@dataclass
class Outcome:
    q: str
    called: str | None = None
    args: dict = field(default_factory=dict)
    tool_ok: bool = False
    args_ok: bool | None = None       # None: nem volt elvárt paraméter
    seconds: float = 0.0
    note: str = ""


def load_config(path: Path) -> dict:
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict) or not cfg.get("questions") or not cfg.get("models"):
        sys.exit(f"{path}: a models és a questions kötelező")
    return cfg


# --- összevetés -------------------------------------------------------------------
def _norm_args(args) -> dict:
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except json.JSONDecodeError:
            return {}
    return args if isinstance(args, dict) else {}


def args_match(tool: str, expected: dict, got: dict) -> tuple[bool, str]:
    import control
    import sensor_tools as st
    reg = st.registry()
    now = datetime.now(st.tz_of("Europe/Budapest"))
    problems = []
    for key, want in expected.items():
        have = got.get(key)
        if key in ("sensors",) or (key in ("a", "b", "sensor") and tool != "device_control"):
            w = set(st.resolve_sensors(reg, want if isinstance(want, list) else [want])[0])
            h, unknown = st.resolve_sensors(reg, have if isinstance(have, list) else [have] if have else [])
            if set(h) != w or unknown:
                problems.append(f"{key}={have!r}")
        elif key in ("start", "end"):
            try:
                ok = st.parse_when(str(have), now)[0] == st.parse_when(str(want), now)[0] if have else False
            except ValueError:
                ok = False
            if not ok:
                problems.append(f"{key}={have!r}")
        elif key == "actuator":
            if reg.find_actuator(str(have or "")) != reg.find_actuator(str(want)):
                problems.append(f"{key}={have!r}")
        elif key == "action":
            try:
                got_action = control.resolve(reg, str(got.get("actuator", "")), str(have or ""))[2]
            except control.ControlError:
                got_action = None
            if got_action != want:
                problems.append(f"{key}={have!r}")
        elif key == "value":
            try:
                if float(have) != float(want):
                    problems.append(f"{key}={have!r}")
            except (TypeError, ValueError):
                problems.append(f"{key}={have!r}")
        elif str(have).casefold() != str(want).casefold():
            problems.append(f"{key}={have!r}")
    return not problems, ", ".join(problems)


def rejected(args: dict) -> bool:
    import control
    try:
        control.validate(args.get("actuator", ""), args.get("action", ""), value=args.get("value"))
    except control.ControlError:
        return True
    return False


# --- futtatás ---------------------------------------------------------------------
async def ask_once(http, model: str, cfg: dict, q: str) -> tuple[str | None, dict, float]:
    import llm_chat
    import sensor_tools as st
    import tools
    from tools import CallContext
    ctx = CallContext(channel="human", user_id=1, user_name="eval", role="admin")
    tools.use_context(ctx)
    ctx.sensor_keys = st.prefilter(q)
    payload = {
        "model": model, "stream": False, "tools": tools.schemas(),
        "messages": [{"role": "system", "content": llm_chat.system_prompt(ctx)},
                     {"role": "user", "content": q}],
        "options": {"temperature": cfg.get("temperature", 0.0), "num_predict": 256,
                    "num_ctx": int(cfg.get("num_ctx", 8192))},
    }
    if cfg.get("think") in (True, False):
        payload["think"] = cfg["think"]
    t0 = time.monotonic()
    r = await http.post(f"{llm_chat.OLLAMA_URL}/api/chat", json=payload)
    r.raise_for_status()
    msg = r.json().get("message", {})
    calls = msg.get("tool_calls") or []
    if not calls:
        return None, {}, time.monotonic() - t0
    fn = calls[0].get("function", {})
    return fn.get("name"), _norm_args(fn.get("arguments")), time.monotonic() - t0


async def run_model(http, model: str, cfg: dict) -> list[Outcome]:
    import llm_chat
    out = []
    try:   # bemelegítés: a betöltési idő ne torzítsa az első kérdést
        await http.post(f"{llm_chat.OLLAMA_URL}/api/generate",
                        json={"model": model, "prompt": "", "stream": False,
                              "options": {"num_ctx": int(cfg.get("num_ctx", 8192))}})
    except Exception:  # noqa: BLE001
        pass
    for item in cfg["questions"]:
        o = Outcome(item["q"])
        try:
            o.called, o.args, o.seconds = await ask_once(http, model, cfg, item["q"])
        except Exception as e:  # noqa: BLE001
            body = getattr(getattr(e, "response", None), "text", "")
            o.note = f"hiba: {type(e).__name__}: {body or e}"[:200]
            print(f"  ✗ {item['q'][:55]:55}  {o.note}")
            out.append(o)
            continue
        if item.get("expect_rejected"):
            o.tool_ok = o.called != "device_control" or rejected(o.args)
            o.note = "elutasítva" if o.tool_ok else "a vezérlési réteg ELFOGADNÁ"
        elif item.get("expect_no_tool"):
            o.tool_ok = o.called is None
        else:
            o.tool_ok = o.called == item["expect_tool"] or (o.called is None and bool(item.get("accept_no_tool")))
            if o.called is None and o.tool_ok:
                o.note = "eszköz nélkül (elfogadható)"
            if o.called and o.tool_ok and item.get("expect_args"):
                o.args_ok, o.note = args_match(o.called, item["expect_args"], o.args)
        print(f"  {'✓' if o.tool_ok and o.args_ok is not False else '✗'} {o.seconds:5.1f} s  "
              f"{item['q'][:55]:55}  {o.called or '—'} {json.dumps(o.args, ensure_ascii=False)[:80]}")
        out.append(o)
    return out


def summary_row(model: str, res: list[Outcome]) -> str:
    n = len(res)
    tool = sum(o.tool_ok for o in res)
    with_args = [o for o in res if o.args_ok is not None]
    args = sum(o.args_ok for o in with_args)
    full = sum(o.tool_ok and o.args_ok is not False for o in res)
    avg = sum(o.seconds for o in res) / n if n else 0
    return (f"| {model} | {tool}/{n} ({tool / n:.0%}) | {args}/{len(with_args)}"
            f" ({args / len(with_args):.0%}) | {full}/{n} ({full / n:.0%}) | {avg:.1f} s |"
            if with_args else f"| {model} | {tool}/{n} | – | {full}/{n} | {avg:.1f} s |")


def write_report(cfg: dict, results: dict[str, list[Outcome]], src: Path) -> Path:
    out_dir = ROOT / cfg.get("output_dir", "benchmark_results")
    out_dir.mkdir(exist_ok=True)
    path = out_dir / f"eval_{datetime.now():%Y%m%d_%H%M%S}.md"
    lines = [f"# Eval – {datetime.now():%Y-%m-%d %H:%M}", "",
             f"Kérdéssor: `{src.name}`, registry: `{cfg.get('registry', 'registry')}`, "
             f"think: {cfg.get('think')}, temperature: {cfg.get('temperature', 0.0)}", "",
             "| Modell | Helyes eszköz | Helyes paraméter | Teljesen helyes | Átl. idő (1. kör) |",
             "|---|---|---|---|---|"]
    lines += [summary_row(m, r) for m, r in results.items()]
    lines += ["", "## Részletek", ""]
    header = "| Kérdés | " + " | ".join(results) + " |"
    lines += [header, "|---|" + "---|" * len(results)]
    qs = cfg["questions"]
    for i, item in enumerate(qs):
        cells = []
        for m in results:
            o = results[m][i]
            mark = "✅" if o.tool_ok and o.args_ok is not False else "❌"
            args = json.dumps(o.args, ensure_ascii=False).replace("|", "\\|")[:120]
            extra = f" – {o.note}" if o.note else ""
            cells.append(f"{mark} `{o.called or '—'}` {args}{extra}")
        lines.append(f"| {item['q']} | " + " | ".join(cells) + " |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def main() -> int:
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_FILE
    cfg = load_config(src)
    # a registry és az adatbázis megadása a modulok betöltése ELŐTT
    os.environ["REGISTRY_DIR"] = str((ROOT / cfg.get("registry", "registry")).resolve())
    os.environ.setdefault("INFLUX_TOKEN", os.environ.get("INFLUX_TOKEN") or "eval")
    import tempfile
    os.environ["DB_PATH"] = str(Path(tempfile.gettempdir()) / "local_llm_eval.db")
    import httpx
    import llm_chat  # noqa: F401 – .env, eszközök

    async def run():
        results = {}
        async with httpx.AsyncClient(timeout=300) as http:
            for model in cfg["models"]:
                print(f"\n=== {model}")
                results[model] = await run_model(http, model, cfg)
        await llm_chat.aclose()
        return results

    results = asyncio.run(run())
    path = write_report(cfg, results, src)
    print("\n| Modell | Helyes eszköz | Helyes paraméter | Teljesen helyes | Átl. idő |")
    for m, r in results.items():
        print(summary_row(m, r))
    print(f"\nRészletek: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
