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

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

# A llm_chat importja tölti be a .env-et, ezért ennek a beállítások olvasása előtt kell lennie.
import llm_chat
from llm_chat import MODEL, ask_llm, history, http, llm_lock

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

    async def replace(self, text: str) -> None:
        """Az aktuális (utolsó) üzenet teljes cseréje, pl. hibaüzenetre.

        Így hiba esetén nem marad ott a „⏳ …” vagy a félkész szöveg.
        """
        self.offset = 0
        self.last_text = ""
        await self._show(text[:TELEGRAM_MAX])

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
        "/stop – a folyamatban lévő válasz megállítása\n"
        "/uj – új beszélgetés\n/info – rendszeradatok és az utolsó válasz sebessége"
    )


@dp.message(Command("stop"))
async def cmd_stop(message: Message):
    if llm_chat.stop(message.chat.id):
        log.info("megállítás kérve (chat %s)", message.chat.id)
    else:
        await message.answer("Nincs folyamatban lévő válasz.")


@dp.message(Command("uj"))
async def cmd_new(message: Message):
    history[message.chat.id].clear()
    await message.answer("Előzmények törölve, kezdhetünk tiszta lappal.")


@dp.message(Command("info"))
async def cmd_info(message: Message):
    await message.answer(await llm_chat.system_info(message.chat.id))


# --- szöveges üzenetek → LLM -----------------------------------------------
@dp.message(F.text)
async def on_text(message: Message):
    if llm_lock.locked():
        await message.answer("Épp egy másik kérdésen dolgozom, sorra kerülsz…")
    streamer = TelegramStreamer(message)
    await streamer.start()
    try:
        answer = await ask_llm(message.chat.id, message.text, streamer)
    except Exception as e:  # noqa: BLE001 – bármilyen hibánál cseréljük a „⏳ …” üzenetet
        log.exception("LLM hiba")
        await streamer.replace(f"⚠️ Hiba a nyelvi modell elérésekor: {type(e).__name__} {e}")
        return
    await streamer.update(answer, final=True)


@dp.message()
async def other(message: Message):
    await message.answer("Egyelőre csak szöveges üzenetet értek.")


async def main():
    log.info("indul: modell=%s, engedélyezett felhasználók=%s", MODEL, ALLOWED or "nincs")
    # A modell betöltése a háttérben, hogy a bot közben már fogadhasson üzeneteket.
    warmup_task = asyncio.create_task(llm_chat.warmup())
    try:
        await dp.start_polling(bot)
    finally:
        warmup_task.cancel()
        await http.aclose()


if __name__ == "__main__":
    asyncio.run(main())
