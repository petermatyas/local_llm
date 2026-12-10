"""Shared Ollama chat logic for the Telegram and terminal interfaces."""
import asyncio
import json
import logging
import os
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx
from dotenv import load_dotenv

# A .env betöltése itt történik; a felületek (tlgrm_bot.py, terminal_bot.py)
# ezért a llm_chat importja UTÁN olvashatják a saját beállításaikat.
load_dotenv(Path(__file__).with_name(".env"), override=True)

import db  # noqa: E402
import tools  # noqa: E402 – a .env betöltése után
import sensor_tools  # noqa: E402
from tools import CallContext  # noqa: E402

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.getenv("OLLAMA_MODEL", "qwen3:4b-instruct")
HISTORY = int(os.getenv("HISTORY_MESSAGES", "10"))
MAX_TOKENS = int(os.getenv("MAX_TOKENS", "512"))
NUM_CTX = os.getenv("NUM_CTX", "").strip()  # üres: az Ollama-szerver beállítása (OLLAMA_CONTEXT_LENGTH)
THINK = os.getenv("THINK", "").strip().lower()
TOOLS_ENABLED = os.getenv("TOOLS_ENABLED", "true").strip().lower() not in ("false", "0", "no")
MAX_TOOL_ROUNDS = 3  # ennyi egymást követő eszközhívási kör után kötelező válaszolni
HISTORY_TOOL_CHARS = 600  # az eszközválaszokból ennyi karakter marad meg az előzményekben

SYSTEM_PROMPT = (
    "Te egy otthoni asszisztens vagy, ami egy Raspberry Pi-n fut. "
    "Mindig magyarul válaszolj, röviden és lényegre törően, "
    "legfeljebb néhány mondatban, hacsak a felhasználó nem kér részletes választ. "
    "Ha a válaszhoz aktuális adat kell (dátum, idő, időjárás, otthoni szenzorok), hívd meg a megfelelő "
    "eszközt, és csak az eszköz által visszaadott adatokra támaszkodj. "
    "Ha nem tudsz valamit, mondd meg őszintén, ne találj ki adatot. "
    "Ha a felhasználó eszköz kapcsolását vagy beállítását kéri (pl. bojler, fűtés), hívd meg a "
    "device_control eszközt; magadtól ne kapcsolj semmit."
)
WEEKDAYS = ["hétfő", "kedd", "szerda", "csütörtök", "péntek", "szombat", "vasárnap"]


def system_prompt(ctx: CallContext) -> str:
    """A rendszerprompt: alap + mai dátum + előszűrt szenzorok összefüggései.

    A dátum napra pontos (nem percre), így az Ollama prompt-gyorsítótára naponta
    egyszer érvénytelenedik, nem minden kérdésnél.
    """
    today = tools._now()
    parts = [SYSTEM_PROMPT,
             f"Ma {today:%Y-%m-%d}, {WEEKDAYS[today.weekday()]} van (a pontos időhöz hívd az eszközt)."]
    rel = sensor_tools.relations_text(ctx.sensor_keys)
    if rel:
        parts.append(rel)
    return " ".join(parts)

# Állapotüzenetek prefixei (a felületek ezek alapján felülírhatják őket a válasszal)
STATUS_PREFIXES = ("🤔", "🔧", "🕒", "🌦")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

http = httpx.AsyncClient(
    timeout=httpx.Timeout(connect=10.0, read=300.0, write=10.0, pool=10.0)
)
# az eszközhívások is az előzményekbe kerülnek, ezért kétszeres hely
history: dict[int, deque] = defaultdict(lambda: deque(maxlen=HISTORY * 2))
llm_lock = asyncio.Lock()
last_stats = "még nem volt kérdés"


class Streamer(Protocol):
    async def update(self, text: str, final: bool = False) -> None: ...


@dataclass
class _Running:
    chat_id: int
    task: asyncio.Task
    stop_requested: bool = False


_running: _Running | None = None  # az éppen generáló kérés (a lock miatt legfeljebb egy)


def is_running(chat_id: int | None = None) -> bool:
    """Fut-e éppen generálás (adott chathez, vagy bármelyikhez)."""
    return _running is not None and (chat_id is None or _running.chat_id == chat_id)


def stop(chat_id: int | None = None) -> bool:
    """Megállítja a futó generálást. True, ha volt mit megállítani.

    chat_id megadásakor csak az adott chat saját kérését állítja meg.
    A HTTP-kapcsolat bezárásával az Ollama is abbahagyja a generálást.
    """
    if not is_running(chat_id) or _running.task.done():
        return False
    _running.stop_requested = True
    _running.task.cancel()
    return True


def clean(text: str) -> str:
    """Gondolkodási blokk eltávolítása, ha mégis gondolkodó modell futna."""
    think_start = text.rfind("<think>")
    think_end = text.rfind("</think>")
    if think_start > think_end:
        text = text[:think_start]
    if "</think>" in text:
        text = text.split("</think>")[-1]
    return text.replace("<think>", "")


async def warmup() -> None:
    """Betölti a modellt a memóriába (üres kérés), hogy az első kérdés se legyen lassú."""
    start = time.monotonic()
    try:
        r = await http.post(
            f"{OLLAMA_URL}/api/chat",
            json={"model": MODEL, "messages": [], "stream": False},
        )
        if r.status_code == 404:
            log.error("bemelegítés: a '%s' modell nincs letöltve (ollama pull %s)", MODEL, MODEL)
            return
        r.raise_for_status()
        log.info("bemelegítés kész: %s betöltve, %.1f s", MODEL, time.monotonic() - start)
    except httpx.HTTPError as e:
        log.warning("bemelegítés sikertelen (%s: %s) – az első kérdés lassabb lehet",
                    type(e).__name__, e)


async def aclose() -> None:
    """HTTP-kliensek lezárása kilépéskor."""
    await http.aclose()
    await tools.aclose()


async def system_info(chat_id: int) -> str:
    """Modell- és rendszeradatok szövegként (/info parancs mindkét felületen)."""
    try:
        r = await http.get(f"{OLLAMA_URL}/api/ps")
        r.raise_for_status()
        models = r.json().get("models", [])
        loaded = ", ".join(m["name"] for m in models) or "nincs betöltve"
    except (httpx.HTTPError, ValueError) as e:
        loaded = f"Ollama nem elérhető ({e})"
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            temp = f"{int(f.read()) / 1000:.1f} °C"
    except OSError:
        temp = "ismeretlen"
    tool_names = ", ".join(tools.names()) if TOOLS_ENABLED else "kikapcsolva"
    return (
        f"Modell: {MODEL} (THINK={THINK or 'nincs megadva'})\n"
        f"Memóriában: {loaded}\n"
        f"CPU hőmérséklet: {temp}\n"
        f"Max. válaszhossz: {MAX_TOKENS} token\n"
        f"Eszközök: {tool_names}\n"
        f"Előzmény: {len(history[chat_id])} üzenet\n"
        f"Generálás folyamatban: {'igen' if is_running() else 'nem'}\n\n"
        f"Utolsó válasz:\n{last_stats}"
    )


class _ModelMissing(Exception):
    pass


@dataclass
class _Stats:
    first_token_at: float | None = None
    thinking_tokens: int = 0
    p_cnt: int = 0
    p_dur: float = 0.0
    e_cnt: int = 0
    e_dur: float = 0.0
    rounds: int = 0


async def _chat_round(
    messages: list[dict], use_tools: bool, streamer: Streamer, stats: _Stats
) -> tuple[str, list[dict], dict]:
    """Egy kérés az Ollamához. Visszaad: (szöveg, eszközhívások, záró chunk)."""
    payload: dict = {
        "model": MODEL,
        "messages": messages,
        "stream": True,
        "options": {"num_predict": MAX_TOKENS},
    }
    if NUM_CTX:
        payload["options"]["num_ctx"] = int(NUM_CTX)
    if use_tools:
        payload["tools"] = tools.schemas()
    if THINK in ("true", "false"):
        payload["think"] = THINK == "true"
    show_thinking = THINK == "true"

    buf = ""
    tool_calls: list[dict] = []
    final: dict = {}
    stats.rounds += 1
    async with http.stream("POST", f"{OLLAMA_URL}/api/chat", json=payload) as r:
        if r.status_code == 404:
            raise _ModelMissing
        r.raise_for_status()
        async for line in r.aiter_lines():
            if not line.strip():
                continue
            chunk = json.loads(line)
            if "error" in chunk:
                raise RuntimeError(chunk["error"])
            msg = chunk.get("message", {})
            if show_thinking and msg.get("thinking"):
                stats.thinking_tokens += 1
                if not buf:
                    await streamer.update(f"🤔 gondolkodik… ({stats.thinking_tokens} token)")
            if msg.get("tool_calls"):
                tool_calls.extend(msg["tool_calls"])
            piece = msg.get("content", "")
            if piece:
                if stats.first_token_at is None:
                    stats.first_token_at = time.monotonic()
                buf += piece
                await streamer.update(clean(buf))
            if chunk.get("done"):
                final = chunk
    stats.p_cnt += final.get("prompt_eval_count", 0)
    stats.p_dur += final.get("prompt_eval_duration", 0) / 1e9
    stats.e_cnt += final.get("eval_count", 0)
    stats.e_dur += final.get("eval_duration", 0) / 1e9
    return buf, tool_calls, final


def _history_messages(chat_id: int) -> list[dict]:
    """Az előzmények; az elejéről a csonka (nem kérdéssel kezdődő) részt elhagyja."""
    msgs = list(history[chat_id])
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    return msgs


def _valid_call(call: dict) -> str | None:
    """Hibaüzenet, ha az eszközhívás érvénytelen (ismeretlen eszköz, hiányzó paraméter)."""
    fn = call.get("function", {})
    name = fn.get("name", "")
    t = tools.TOOLS.get(name)
    if t is None or name not in tools.names():
        return f"nincs ilyen eszköz: {name!r}. Elérhető: {', '.join(tools.names())}"
    args = fn.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except json.JSONDecodeError:
            return f"a(z) {name} paraméterei nem érvényes JSON-ok"
    missing = [p for p in t.parameters.get("required", []) if p not in args or args[p] in (None, "", [])]
    if missing:
        return f"a(z) {name} hívásából hiányzik: {', '.join(missing)}"
    return None


async def ask_llm(chat_id: int, user_text: str, streamer: Streamer,
                  ctx: CallContext | None = None) -> str:
    """Kérdés a modellnek, eszközhívásokkal. A mellékletek (grafikon, fájl, jóváhagyó
    gombok) a `ctx.attachments`-be kerülnek – a felület küldi el őket a válasz után."""
    global last_stats, _running
    ctx = ctx or CallContext(chat_id=chat_id)
    ctx.question = user_text
    tools.use_context(ctx)
    if ctx.sensor_keys is None:
        ctx.sensor_keys = sensor_tools.prefilter(user_text)
    messages = [{"role": "system", "content": system_prompt(ctx)}]
    messages += _history_messages(chat_id)
    messages.append({"role": "user", "content": user_text})
    turn: list[dict] = []     # az eszközhívások ebben a körben (az előzményekhez)

    start = time.monotonic()
    stats = _Stats()
    buf = ""
    final: dict = {}
    used_tools: list[str] = []
    stopped = False
    repaired = False

    async with llm_lock:
        running = _Running(chat_id, asyncio.current_task())
        _running = running
        try:
            for round_no in range(MAX_TOOL_ROUNDS + 1):
                # az utolsó körben már nem adunk eszközt, hogy mindenképp válaszoljon
                use_tools = TOOLS_ENABLED and round_no < MAX_TOOL_ROUNDS
                buf, tool_calls, final = await _chat_round(messages, use_tools, streamer, stats)
                if not tool_calls:
                    break
                # A modell eszközt kért: végrehajtjuk, az eredményt visszaadjuk neki.
                call_msg = {"role": "assistant", "content": buf, "tool_calls": tool_calls}
                messages.append(call_msg)
                turn.append(call_msg)
                for call in tool_calls:
                    fn = call.get("function", {})
                    name = fn.get("name", "")
                    problem = _valid_call(call)
                    if problem and not repaired:
                        # egy javító kör: a modell megkapja a hibát, és újrapróbálhatja
                        repaired = True
                        result = json.dumps({"error": problem + " – javítsd a hívást."},
                                            ensure_ascii=False)
                        log.info("érvénytelen eszközhívás, javító kör: %s", problem)
                    else:
                        await streamer.update(f"{tools.label(name)}…", final=True)
                        result = await tools.call(name, fn.get("arguments") or {})
                        used_tools.append(name)
                    tool_msg = {"role": "tool", "tool_name": name, "content": result}
                    messages.append(tool_msg)
                    turn.append({**tool_msg, "content": result[:HISTORY_TOOL_CHARS]})
                buf = ""
        except _ModelMissing:
            return (
                f"A '{MODEL}' modell nincs letöltve az Ollamában.\n"
                f"A gépen: ollama list  /  ollama pull {MODEL}\n"
                "vagy javítsd az OLLAMA_MODEL nevet a .env fájlban."
            )
        except asyncio.CancelledError:
            if not running.stop_requested:
                raise  # valódi leállítás (pl. program kilépés) – továbbengedjük
            asyncio.current_task().uncancel()
            stopped = True
            log.info("generálás megállítva (chat %s)", chat_id)
        finally:
            _running = None

    answer = clean(buf).strip()
    note = ""
    raw_has_thinking = stats.thinking_tokens > 0 or "</think>" in buf or (buf and not answer)
    if stopped:
        note = "\n\n⏹ (megállítva)"
    elif final.get("done_reason") == "length":
        if raw_has_thinking and len(answer) < 50:
            note = (
                f"\n\n(A modell a {MAX_TOKENS} tokenes keret nagy részét gondolkodásra "
                "használta, a válaszra nem maradt hely. Használj instruct modellt, "
                "vagy a .env-ben állítsd be: THINK=false)"
            )
        else:
            note = (
                f"\n\n(a válasz a {MAX_TOKENS} tokenes hosszkorlát miatt megszakadt – "
                "kérj rövidebb választ, vagy növeld a MAX_TOKENS értékét a .env-ben)"
            )

    # Az előzményekbe a kérdés, az eszközhívások RÖVIDÍTETT eredménye (hogy a követő
    # kérdésre – pl. „mikor mérték?” – ne kelljen adatot kitalálni) és a végső válasz
    # kerül; a bot saját megjegyzése nem. Megállított válasz nem kerül az előzményekbe.
    if not stopped and answer:
        history[chat_id].append({"role": "user", "content": user_text})
        for m in turn:
            history[chat_id].append(m)
        history[chat_id].append({"role": "assistant", "content": answer})

    total = time.monotonic() - start
    wait = (stats.first_token_at or time.monotonic()) - start
    s = stats
    last_stats = (
        f"összesen {total:.1f} s, első szóig {wait:.1f} s, {s.rounds} kör\n"
        f"eszközök: {', '.join(used_tools) or 'nem volt'}\n"
        f"kérdés feldolgozása: {s.p_cnt} token, {s.p_dur:.1f} s"
        f" ({s.p_cnt / s.p_dur if s.p_dur else 0:.1f} token/s)\n"
        f"válasz generálása: {s.e_cnt} token, {s.e_dur:.1f} s"
        f" ({s.e_cnt / s.e_dur if s.e_dur else 0:.1f} token/s)\n"
        f"ebből gondolkodás: {'igen' if raw_has_thinking else 'nem'}"
        f"{f' ({s.thinking_tokens} token)' if s.thinking_tokens else ''}, "
        f"leállás oka: {'megállítva' if stopped else final.get('done_reason', '?')}"
    )
    log.info("válasz kész: %s", last_stats.replace("\n", " | "))
    try:
        db.log_request(ctx.channel, ctx.who, user_text, used_tools, int(total * 1000), answer)
    except Exception:  # noqa: BLE001 – a napló hibája ne rontsa el a választ
        log.exception("kérésnapló hiba")
    return (answer + note) if (answer or note) else "(üres válasz)"
