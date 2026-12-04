"""Egyszerű Telegram bot, ami a lokális Ollama modellel beszélget.

A választ folyamatosan (streaming) jeleníti meg: a Telegram-üzenet a generálás
közben bővül, így nem kell a teljes válaszra várni.

Beállítások a mellette lévő .env fájlban (minta: .env.example).
Később ide kerül a tool-hívás (szenzorok, vezérlés) – lásd TERV.md.
"""
import asyncio
import logging
import os
import time

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import Message
import llm_chat
from llm_chat import (
    MAX_TOKENS,
    MODEL,
    OLLAMA_URL,
    THINK,
    ask_llm,
    history,
    http,
    llm_lock,
)

TOKEN = os.environ["TELEGRAM_TOKEN"]
ALLOWED = {
    int(x) for x in os.getenv("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x
}
EDIT_INTERVAL = float(os.getenv("EDIT_INTERVAL", "1.5"))  # mp; a Telegram nem szereti a túl sűrű szerkesztést

TELEGRAM_MAX = 4000  # a Telegram limit 4096 karakter, hagyunk tartalékot

log = logging.getLogger("bot")

bot = Bot(TOKEN)
dp = Dispatcher()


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
        f"Utolsó válasz:\n{llm_chat.last_stats}"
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
