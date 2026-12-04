"""Egyszerű Telegram bot, ami a lokális Ollama modellel beszélget.

Beállítások a mellette lévő .env fájlban (minta: .env.example).
Később ide kerül a tool-hívás (szenzorok, vezérlés) – lásd TERV.md.
"""
import asyncio
import logging
import os
import time
from collections import defaultdict, deque

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import Message
from aiogram.utils.chat_action import ChatActionSender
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

SYSTEM_PROMPT = (
    "Te egy otthoni asszisztens vagy, ami egy Raspberry Pi-n fut. "
    "Mindig magyarul válaszolj, röviden és lényegre törően. "
    "Ha nem tudsz valamit, mondd meg őszintén, ne találj ki adatot."
)

TELEGRAM_MAX = 4000  # a Telegram limit 4096 karakter, hagyunk tartalékot

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

bot = Bot(TOKEN)
dp = Dispatcher()
http = httpx.AsyncClient(timeout=httpx.Timeout(300.0))
history: dict[int, deque] = defaultdict(lambda: deque(maxlen=HISTORY))
llm_lock = asyncio.Lock()  # a Pi egyszerre egy kérést bír jól


def split_text(text: str, size: int = TELEGRAM_MAX) -> list[str]:
    parts = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        if cut < size // 2:
            cut = size
        parts.append(text[:cut])
        text = text[cut:].lstrip()
    parts.append(text)
    return parts


async def ask_llm(chat_id: int, user_text: str) -> str:
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages += list(history[chat_id])
    messages.append({"role": "user", "content": user_text})

    payload = {
        "model": MODEL,
        "messages": messages,
        "stream": False,
        "options": {"num_predict": MAX_TOKENS},  # végtelen generálás ellen
    }
    start = time.monotonic()
    async with llm_lock:
        r = await http.post(f"{OLLAMA_URL}/api/chat", json=payload)
    if r.status_code == 404:
        return (
            f"A '{MODEL}' modell nincs letöltve az Ollamában.\n"
            f"A Pi-n: ollama list  /  ollama pull {MODEL}\n"
            "vagy javítsd az OLLAMA_MODEL nevet a .env fájlban."
        )
    r.raise_for_status()
    data = r.json()
    answer = data["message"]["content"]

    # biztonsági tartalék, ha mégis gondolkodó modell futna:
    # a gondolkodás néha nyitó <think> nélkül, csak záró </think>-kel jön
    if "</think>" in answer:
        answer = answer.split("</think>")[-1]
    answer = answer.replace("<think>", "").strip()
    if data.get("done_reason") == "length":
        answer += "\n\n(a válasz a hosszkorlát miatt megszakadt)"

    history[chat_id].append({"role": "user", "content": user_text})
    history[chat_id].append({"role": "assistant", "content": answer})
    log.info(
        "válasz %.1f s alatt, %s token, %d karakter",
        time.monotonic() - start, data.get("eval_count", "?"), len(answer),
    )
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
        "Írj bármit, és válaszolok (ez eltarthat fél percig is).\n"
        "/uj – új beszélgetés\n/info – rendszeradatok"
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
        f"Modell: {MODEL}\nMemóriában: {loaded}\nCPU hőmérséklet: {temp}\n"
        f"Max. válaszhossz: {MAX_TOKENS} token\n"
        f"Előzmény: {len(history[message.chat.id])} üzenet"
    )


# --- szöveges üzenetek → LLM -----------------------------------------------
@dp.message(F.text)
async def on_text(message: Message):
    if llm_lock.locked():
        await message.answer("Épp egy másik kérdésen dolgozom, sorra kerülsz…")
    try:
        async with ChatActionSender.typing(bot=bot, chat_id=message.chat.id):
            answer = await ask_llm(message.chat.id, message.text)
    except httpx.HTTPError as e:
        log.exception("LLM hiba")
        await message.answer(f"Hiba a nyelvi modell elérésekor: {type(e).__name__} {e}")
        return
    for part in split_text(answer):
        await message.answer(part)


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
