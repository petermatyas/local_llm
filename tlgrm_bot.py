"""Egyszerű Telegram bot, ami a lokális Ollama modellel beszélget.

A választ folyamatosan (streaming) jeleníti meg: a Telegram-üzenet a generálás
közben bővül, így nem kell a teljes válaszra várni.

Beállítások a mellette lévő .env fájlban (minta: .env.example).
Később ide kerül a tool-hívás (szenzorok, vezérlés) – lásd TERV.md.
"""
import asyncio
import json
import logging
import os
import time
from collections import defaultdict, deque

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import Message
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.environ["TELEGRAM_TOKEN"]
ALLOWED = {
    int(x) for x in os.getenv("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x
}
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.getenv("OLLAMA_MODEL", "qwen3:4b-instruct")
HISTORY = int(os.getenv("HISTORY_MESSAGES", "10"))
MAX_TOKENS = int(os.getenv("MAX_TOKENS", "512"))
EDIT_INTERVAL = float(os.getenv("EDIT_INTERVAL", "1.5"))  # mp; a Telegram nem szereti a túl sűrű szerkesztést
# THINK: üres = nem küldjük (instruct modellekhez), false = gondolkodás kikapcsolása
# (pl. qwen3:1.7b), true = bekapcsolva (lassú!)
THINK = os.getenv("THINK", "").strip().lower()

SYSTEM_PROMPT = (
    "Te egy otthoni asszisztens vagy, ami egy Raspberry Pi-n fut. "
    "Mindig magyarul válaszolj, röviden és lényegre törően, "
    "legfeljebb néhány mondatban, hacsak a felhasználó nem kér részletes választ. "
    "Ha nem tudsz valamit, mondd meg őszintén, ne találj ki adatot."
)

TELEGRAM_MAX = 4000  # a Telegram limit 4096 karakter, hagyunk tartalékot

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

bot = Bot(TOKEN)
dp = Dispatcher()
http = httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=300.0, write=10.0, pool=10.0))
history: dict[int, deque] = defaultdict(lambda: deque(maxlen=HISTORY))
llm_lock = asyncio.Lock()  # a Pi egyszerre egy kérést bír jól
last_stats = "még nem volt kérdés"


def clean(text: str) -> str:
    """Gondolkodási blokk eltávolítása, ha mégis gondolkodó modell futna."""
    if "</think>" in text:
        text = text.split("</think>")[-1]
    return text.replace("<think>", "")


class TelegramStreamer:
    """Egy Telegram-üzenetet folyamatosan frissít a bővülő szöveggel.

    Ha a szöveg túllépi a Telegram üzenethosszát, lezárja az aktuális
    üzenetet és újat kezd.
    """

    def __init__(self, message: Message):
        self.message = message
        self.sent: Message | None = None
        self.offset = 0          # ennyi karakter már korábbi (lezárt) üzenetekben van
        self.last_edit = 0.0
        self.last_text = ""

    async def _show(self, text: str) -> None:
        text = text.strip() or "…"
        if text == self.last_text:
            return
        try:
            if self.sent is None:
                self.sent = await self.message.answer(text)
            else:
                await self.sent.edit_text(text)
            self.last_text = text
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except TelegramBadRequest as e:
            if "not modified" not in str(e):
                log.warning("Telegram szerkesztési hiba: %s", e)

    async def start(self) -> None:
        await self._show("⏳ …")
        self.last_text = ""  # az első valódi szöveg mindenképp felülírja

    async def update(self, text: str, final: bool = False) -> None:
        now = time.monotonic()
        if not final and now - self.last_edit < EDIT_INTERVAL:
            return
        current = text[self.offset:]
        while len(current) > TELEGRAM_MAX:
            cut = current.rfind("\n", 0, TELEGRAM_MAX)
            if cut < TELEGRAM_MAX // 2:
                cut = TELEGRAM_MAX
            await self._show(current[:cut])
            self.sent, self.last_text = None, ""
            self.offset += cut
            current = text[self.offset:]
        await self._show(current if final else current + " ▌")
        self.last_edit = now


async def ask_llm(chat_id: int, user_text: str, streamer: TelegramStreamer) -> str:
    global last_stats
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages += list(history[chat_id])
    messages.append({"role": "user", "content": user_text})

    payload = {
        "model": MODEL,
        "messages": messages,
        "stream": True,
        "options": {"num_predict": MAX_TOKENS},  # végtelen generálás ellen
    }
    if THINK in ("true", "false"):
        payload["think"] = THINK == "true"
    show_thinking = THINK == "true"
    start = time.monotonic()
    first_token_at = None
    buf = ""
    thinking_tokens = 0
    final: dict = {}

    async with llm_lock:
        async with http.stream("POST", f"{OLLAMA_URL}/api/chat", json=payload) as r:
            if r.status_code == 404:
                return (
                    f"A '{MODEL}' modell nincs letöltve az Ollamában.\n"
                    f"A Pi-n: ollama list  /  ollama pull {MODEL}\n"
                    "vagy javítsd az OLLAMA_MODEL nevet a .env fájlban."
                )
            r.raise_for_status()
            async for line in r.aiter_lines():
                if not line.strip():
                    continue
                chunk = json.loads(line)
                if "error" in chunk:
                    raise RuntimeError(chunk["error"])
                msg = chunk.get("message", {})
                if show_thinking and msg.get("thinking"):
                    thinking_tokens += 1
                    if not buf:
                        await streamer.update(f"🤔 gondolkodik… ({thinking_tokens} token)")
                piece = msg.get("content", "")
                if piece:
                    if first_token_at is None:
                        first_token_at = time.monotonic()
                    buf += piece
                    await streamer.update(clean(buf))
                if chunk.get("done"):
                    final = chunk

    answer = clean(buf).strip()
    raw_has_thinking = thinking_tokens > 0 or "</think>" in buf or (buf and not answer)
    if final.get("done_reason") == "length":
        if raw_has_thinking and len(answer) < 50:
            answer += (
                f"\n\n(A modell a {MAX_TOKENS} tokenes keret nagy részét gondolkodásra "
                "használta, a válaszra nem maradt hely. Használj instruct modellt, "
                "vagy a .env-ben állítsd be: THINK=false)"
            )
        else:
            answer += (
                f"\n\n(a válasz a {MAX_TOKENS} tokenes hosszkorlát miatt megszakadt – "
                "kérj rövidebb választ, vagy növeld a MAX_TOKENS értékét a .env-ben)"
            )

    history[chat_id].append({"role": "user", "content": user_text})
    history[chat_id].append({"role": "assistant", "content": answer})

    # statisztika: hol megy el az idő
    total = time.monotonic() - start
    wait = (first_token_at or time.monotonic()) - start
    p_cnt = final.get("prompt_eval_count", 0)
    p_dur = final.get("prompt_eval_duration", 0) / 1e9
    e_cnt = final.get("eval_count", 0)
    e_dur = final.get("eval_duration", 0) / 1e9
    last_stats = (
        f"összesen {total:.1f} s, első szóig {wait:.1f} s\n"
        f"kérdés feldolgozása: {p_cnt} token, {p_dur:.1f} s"
        f" ({p_cnt / p_dur if p_dur else 0:.1f} token/s)\n"
        f"válasz generálása: {e_cnt} token, {e_dur:.1f} s"
        f" ({e_cnt / e_dur if e_dur else 0:.1f} token/s)\n"
        f"ebből gondolkodás: {'igen' if raw_has_thinking else 'nem'}"
        f"{f' ({thinking_tokens} token)' if thinking_tokens else ''}, "
        f"leállás oka: {final.get('done_reason', '?')}"
    )
    log.info("válasz kész: %s", last_stats.replace("\n", " | "))
    return answer or "(üres válasz)"


# --- nem engedélyezett felhasználók ---------------------------------------
@dp.message(~F.from_user.id.in_(ALLOWED))
async def not_allowed(message: Message):
    uid = message.from_user.id if message.from_user else "?"
    log.warning("elutasítva: %s (%s)", uid, message.from_user and message.from_user.full_name)
    await message.answer(
        f"Nincs jogosultságod ehhez a bothoz.\nA Telegram azonosítód: {uid}"
    )


# --- parancsok --------------------------------------------------------------
@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "Szia! Lokális nyelvi modell vagyok a Raspberry Pi-n.\n"
        "Írj bármit, és válaszolok – a válasz írás közben jelenik meg.\n"
        "/uj – új beszélgetés\n/info – rendszeradatok és az utolsó válasz sebessége"
    )


@dp.message(Command("uj"))
async def cmd_new(message: Message):
    history[message.chat.id].clear()
    await message.answer("Előzmények törölve, kezdhetünk tiszta lappal.")


@dp.message(Command("info"))
async def cmd_info(message: Message):
    try:
        ps = (await http.get(f"{OLLAMA_URL}/api/ps")).json().get("models", [])
        loaded = ", ".join(m["name"] for m in ps) or "nincs betöltve"
    except Exception as e:  # noqa: BLE001
        loaded = f"Ollama nem elérhető ({e})"
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            temp = f"{int(f.read()) / 1000:.1f} °C"
    except OSError:
        temp = "ismeretlen"
    await message.answer(
        f"Modell: {MODEL} (THINK={THINK or 'nincs megadva'})\n"
        f"Memóriában: {loaded}\nCPU hőmérséklet: {temp}\n"
        f"Max. válaszhossz: {MAX_TOKENS} token\n"
        f"Előzmény: {len(history[message.chat.id])} üzenet\n\n"
        f"Utolsó válasz:\n{last_stats}"
    )


# --- szöveges üzenetek → LLM -----------------------------------------------
@dp.message(F.text)
async def on_text(message: Message):
    if llm_lock.locked():
        await message.answer("Épp egy másik kérdésen dolgozom, sorra kerülsz…")
    streamer = TelegramStreamer(message)
    await streamer.start()
    try:
        answer = await ask_llm(message.chat.id, message.text, streamer)
    except (httpx.HTTPError, RuntimeError) as e:
        log.exception("LLM hiba")
        await message.answer(f"Hiba a nyelvi modell elérésekor: {type(e).__name__} {e}")
        return
    await streamer.update(answer, final=True)


@dp.message()
async def other(message: Message):
    await message.answer("Egyelőre csak szöveges üzenetet értek.")


async def main():
    log.info("indul: modell=%s, engedélyezett felhasználók=%s", MODEL, ALLOWED or "nincs")
    try:
        await dp.start_polling(bot)
    finally:
        await http.aclose()


if __name__ == "__main__":
    asyncio.run(main())
