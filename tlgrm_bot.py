"""Telegram bot: emberi csatorna (TERV.md 5.1 pont).

Természetes nyelvű kérdés → LLM + eszközök → válasz (írás közben frissülő üzenet),
szükség esetén grafikon (kép), fájl (CSV / JSON) és jóváhagyó gombok a vezérléshez.
Gyors parancsok LLM nélkül: /most, /grafikon, /szenzorok, /allapot, /napi, /eszkozok,
/kapcsol; adminnak: /reload, /stop_all.

Háttérfeladatok: időzített visszaállítások (control), riasztások (alerts), éjszakai
elemzés (analytics), és ha be van kapcsolva, a REST API és az MQTT-átjáró is ebben a
folyamatban fut (így a modellhez egyetlen sor tartozik).

Beállítások a mellette lévő .env fájlban (minta: .env.example).
"""
import asyncio
import logging
import os
import time
from datetime import date, timedelta

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart, Filter
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

# A llm_chat importja tölti be a .env-et, ezért ennek a beállítások olvasása előtt kell lennie.
import llm_chat
from llm_chat import MODEL, ask_llm, history, llm_lock

import alerts  # noqa: E402
import analytics  # noqa: E402
import control  # noqa: E402
import sensor_tools as st  # noqa: E402
import tools  # noqa: E402
import voice  # noqa: E402
from tools import CallContext  # noqa: E402

TOKEN = os.environ["TELEGRAM_TOKEN"]
ENV_ALLOWED = {
    int(x) for x in os.getenv("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x
}
EDIT_INTERVAL = float(os.getenv("EDIT_INTERVAL", "1.5"))  # mp; a Telegram nem szereti a túl sűrű szerkesztést


def _flag(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "igen")


ALERTS_ENABLED = _flag("ALERTS_ENABLED", "true")
NIGHTLY_AT = os.getenv("NIGHTLY_AT", "03:15").strip()          # üres: nincs éjszakai elemzés
NIGHTLY_REPORT = _flag("NIGHTLY_REPORT")                       # a napi összesítő elküldése reggel
API_ENABLED = _flag("API_ENABLED")
MQTT_GATEWAY_ENABLED = _flag("MQTT_GATEWAY_ENABLED")

TELEGRAM_MAX = 4000  # a Telegram limit 4096 karakter, hagyunk tartalékot

log = logging.getLogger("bot")

bot = Bot(TOKEN)
dp = Dispatcher()


# --- felhasználók és szerepek ---------------------------------------------------
def user_role(user_id: int) -> str | None:
    """A felhasználó szerepe (admin / user), vagy None, ha nincs jogosultsága.

    Engedélyezett: aki a tools.yaml users.telegram listájában vagy az ALLOWED_USER_IDS-ben
    szerepel. Szerep: a tools.yaml szerint; ha ott senki nincs felsorolva, mindenki admin.
    """
    reg = st.registry()
    listed = reg.users.telegram if reg else []
    u = next((x for x in listed if x.id == user_id), None)
    if u is not None:
        return u.role
    if user_id in ENV_ALLOWED:
        return "user" if listed else "admin"
    return None


def admin_ids() -> list[int]:
    reg = st.registry()
    ids = [u.id for u in reg.users.telegram if u.role == "admin"] if reg else []
    if not ids:
        ids = sorted(ENV_ALLOWED)
    return ids


class Allowed(Filter):
    async def __call__(self, event) -> bool:
        return event.from_user is not None and user_role(event.from_user.id) is not None


class Admin(Filter):
    async def __call__(self, event) -> bool:
        return event.from_user is not None and user_role(event.from_user.id) == "admin"


def make_context(message: Message) -> CallContext:
    u = message.from_user
    return CallContext(channel="human", user_id=u.id, user_name=u.full_name or "",
                       role=user_role(u.id) or "user", chat_id=message.chat.id)


async def notify_admins(text: str) -> None:
    for uid in admin_ids():
        try:
            await bot.send_message(uid, text[:TELEGRAM_MAX])
        except Exception as e:  # noqa: BLE001
            log.warning("értesítés sikertelen (%s): %s", uid, e)


# --- folyamatosan frissülő üzenet ------------------------------------------------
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


def confirm_keyboard(pending_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Igen", callback_data=f"c:{pending_id}:y"),
        InlineKeyboardButton(text="❌ Nem", callback_data=f"c:{pending_id}:n"),
    ]])


async def send_attachments(message: Message, ctx: CallContext) -> None:
    """Az eszközök mellékletei: grafikon, fájl, jóváhagyó gombok."""
    for a in ctx.attachments:
        try:
            if a.kind == "photo":
                await message.answer_photo(BufferedInputFile(a.data, a.filename or "grafikon.png"),
                                           caption=a.caption[:1000] or None)
            elif a.kind == "document":
                await message.answer_document(BufferedInputFile(a.data, a.filename or "adat.csv"),
                                              caption=a.caption[:1000] or None)
            elif a.kind == "confirmation":
                await message.answer(f"🎛 {a.meta['text']}\n(jóváhagyás {control.PENDING_TTL} másodpercig)",
                                     reply_markup=confirm_keyboard(a.meta["id"]))
        except TelegramBadRequest as e:
            log.warning("melléklet küldése sikertelen: %s", e)
    ctx.attachments.clear()


# --- nem engedélyezett felhasználók ---------------------------------------------
@dp.message(~Allowed())
async def not_allowed(message: Message):
    uid = message.from_user.id if message.from_user else "?"
    log.warning("elutasítva: %s (%s)", uid, message.from_user and message.from_user.full_name)
    await message.answer(
        f"Nincs jogosultságod ehhez a bothoz.\nA Telegram azonosítód: {uid}"
    )


@dp.callback_query(~Allowed())
async def not_allowed_cb(cb: CallbackQuery):
    await cb.answer("Nincs jogosultságod.", show_alert=True)


# --- parancsok ------------------------------------------------------------------
HELP = (
    "Szia! Lokális nyelvi modell vagyok a Raspberry Pi-n. Írj bármit, és válaszolok – a válasz "
    "írás közben jelenik meg. Kérdezhetsz a szenzorokról, kérhetsz grafikont, összehasonlítást, "
    "és (jóváhagyással) kapcsolhatsz eszközöket.\n\n"
    "Gyors parancsok (modell nélkül, azonnal):\n"
    "/most [hely] – a szenzorok aktuális értéke\n"
    "/grafikon <szenzor> [időszak] – pl. /grafikon nappali.homerseklet 24h\n"
    "/szenzorok – szenzorlista\n"
    "/allapot – szenzorok elérhetősége, utolsó adat\n"
    "/napi [nap] – az éjszakai elemzés összesítője\n"
    "/eszkozok – vezérelhető eszközök\n"
    "/kapcsol <eszköz> <művelet> [érték] – pl. /kapcsol bojler ki\n\n"
    "Beszélgetés: /stop – a válasz megállítása, /uj – új beszélgetés, /info – rendszeradatok\n"
    "Admin: /reload – registry újratöltése, /stop_all – vészleállító"
)


@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(HELP)


@dp.message(Command("help", "sugo"))
async def cmd_help(message: Message):
    await message.answer(HELP)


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
    tools.use_context(make_context(message))
    await message.answer(await llm_chat.system_info(message.chat.id))


@dp.message(Command("szenzorok"))
async def cmd_sensors(message: Message):
    tools.use_context(make_context(message))
    reg = st.registry()
    if reg is None:
        await message.answer("A szenzorleírás (registry) nem tölthető be – lásd a naplót.")
        return
    sensors = st.accessible(reg)
    lines = []
    for loc_key, loc in reg.locations.items():
        here = [(k, s) for k, s in sensors.items() if s.location == loc_key]
        if here:
            lines.append(f"📍 {loc.name}")
            lines += [f"  • {s.name} ({s.unit or 'állapot'}) – {k}" for k, s in here]
    await message.answer("\n".join(lines) or "Nincs szenzor a registryben.")


async def _latest_lines(keys: list[str]) -> list[str]:
    res = await st.get_latest(sensors=keys)
    lines = []
    for r in res.get("results", []):
        reg = st.registry()
        name = reg.sensors[r["sensor"]].name if reg and r["sensor"] in reg.sensors else r["sensor"]
        if "error" in r:
            lines.append(f"• {name}: hiba – {r['error']}")
        elif "value" not in r:
            lines.append(f"• {name}: {r.get('status', 'nincs adat')}")
        else:
            val = r.get("state") or f"{r['value']} {r.get('unit', '')}".strip()
            flag = " 📴" if r.get("status") == "offline" else ""
            warn = f" ⚠️ {r['warning']}" if r.get("warning") else ""
            lines.append(f"• {name}: {val} ({r['age']}){flag}{warn}")
    return lines


@dp.message(Command("most"))
async def cmd_now(message: Message, command: CommandObject):
    tools.use_context(make_context(message))
    reg = st.registry()
    if reg is None:
        await message.answer("A szenzorleírás (registry) nem tölthető be.")
        return
    sensors = st.accessible(reg)
    title = "Minden szenzor"
    if command.args:
        loc = reg.match_location(command.args)
        if loc is None:
            names = ", ".join(l.name for l in reg.locations.values())
            await message.answer(f"Ismeretlen hely: {command.args}\nHelyek: {names}")
            return
        sensors = {k: s for k, s in sensors.items() if s.location == loc}
        title = reg.locations[loc].name
    if not sensors:
        await message.answer("Itt nincs szenzor.")
        return
    lines = await _latest_lines(list(sensors))
    await message.answer(f"🌡 {title}\n" + "\n".join(lines))


@dp.message(Command("allapot"))
async def cmd_status(message: Message):
    tools.use_context(make_context(message))
    reg = st.registry()
    if reg is None:
        await message.answer("A szenzorleírás (registry) nem tölthető be.")
        return
    lines = await _latest_lines(list(st.accessible(reg)))
    online = sum(1 for x in lines if "📴" not in x and "hiba" not in x and "nincs adat" not in x)
    text = f"📡 Szenzorok: {online}/{len(lines)} rendben\n" + "\n".join(lines)
    err = st.registry_error()
    if err:
        text += f"\n\n⚠️ A registry utolsó módosítása hibás, a régi maradt érvényben:\n{err[:1000]}"
    timers = control.pending_timers()
    if timers:
        text += "\n\n⏱ Időzített visszaállítások:\n" + "\n".join(
            f"• {t['actuator']}: {t['action']} {t['due']}-kor" for t in timers)
    await message.answer(text[:TELEGRAM_MAX])


@dp.message(Command("grafikon"))
async def cmd_plot(message: Message, command: CommandObject):
    tools.use_context(make_context(message))
    reg = st.registry()
    if reg is None or not st.available():
        await message.answer("A szenzoradatok most nem érhetők el.")
        return
    parts = (command.args or "").split()
    if not parts:
        await message.answer("Használat: /grafikon <szenzor>[,<szenzor>] [időszak]\n"
                             "pl. /grafikon nappali.homerseklet 24h  vagy  /grafikon haz.pi_cpu_homerseklet 7d")
        return
    period = None
    last = parts[-1].casefold()
    if len(parts) > 1 and (st._REL_RE.match(last) or last in st._DAY_WORDS):
        period = parts.pop()
    keys, unknown = st.resolve_sensors(reg, " ".join(parts).split(","))
    if unknown:   # nem pontos név: a legjobban illeszkedő szenzor
        ranked = st.rank_sensors(reg, " ".join(parts))
        if ranked and ranked[0][1] > 0:
            keys, unknown = [ranked[0][0]], []
    if unknown or not keys:
        await message.answer(f"Ismeretlen szenzor: {', '.join(unknown)} – lásd /szenzorok")
        return
    await bot.send_chat_action(message.chat.id, "upload_photo")
    try:
        png, title, _ = await st.make_plot(keys, period, None)
    except Exception as e:  # noqa: BLE001
        await message.answer(f"⚠️ Nem sikerült a grafikon: {e}")
        return
    await message.answer_photo(BufferedInputFile(png, "grafikon.png"), caption=title[:1000])


@dp.message(Command("napi"))
async def cmd_daily(message: Message, command: CommandObject):
    tools.use_context(make_context(message))
    try:
        day = date.fromisoformat(command.args.strip()) if command.args else \
            tools._now().date() - timedelta(days=1)
    except ValueError:
        await message.answer("Használat: /napi [ÉÉÉÉ-HH-NN]")
        return
    await message.answer(analytics.report(day.isoformat())[:TELEGRAM_MAX])


@dp.message(Command("eszkozok"))
async def cmd_actuators(message: Message):
    reg = st.registry()
    if reg is None or not reg.actuators:
        await message.answer("Nincs vezérelhető eszköz (registry/actuators.yaml).")
        return
    lines = []
    for k, a in reg.actuators.items():
        acts = []
        for ak, x in a.actions.items():
            p = "".join(f" <{n}: {control._fmt_num(sp.min)}–{control._fmt_num(sp.max)} {sp.unit}>".rstrip()
                        for n, sp in x.params.items())
            acts.append(f"{ak}{' (' + x.name + ')' if x.name else ''}{p}")
        lines.append(f"🎛 {a.name} – {k}\n   " + "\n   ".join(acts))
    timers = control.pending_timers()
    if timers:
        lines.append("\n⏱ Időzítve: " + ", ".join(f"{t['actuator']} {t['action']} {t['due']}-kor"
                                                for t in timers))
    await message.answer("\n".join(lines) + "\n\nPélda: /kapcsol bojler ki")


@dp.message(Command("kapcsol"))
async def cmd_switch(message: Message, command: CommandObject):
    ctx = make_context(message)
    tools.use_context(ctx)
    parts = (command.args or "").split()
    if len(parts) < 2:
        await message.answer("Használat: /kapcsol <eszköz> <művelet> [érték] – lásd /eszkozok")
        return
    value = parts[2] if len(parts) > 2 else None
    try:
        res = await control.request(parts[0], parts[1], value=value, ctx=ctx)
    except control.ControlError as e:
        await message.answer(f"⚠️ {e}")
        return
    if ctx.attachments:
        await send_attachments(message, ctx)
    else:
        await message.answer(res.get("message", str(res)))


@dp.message(Command("stop_all"), Admin())
async def cmd_stop_all(message: Message):
    msgs = await control.stop_all()
    await message.answer("🛑 Vészleállító: " + ("\n".join(msgs) if msgs else "nem volt időzített művelet."))


@dp.message(Command("reload"), Admin())
async def cmd_reload(message: Message):
    err = st.reload_registry()
    reg = st.registry()
    if err:
        await message.answer(f"⚠️ A registry hibás, a régi maradt érvényben:\n{err[:3500]}")
    else:
        await message.answer(f"✅ Registry újratöltve: {len(reg.sensors)} szenzor, "
                             f"{len(reg.actuators)} vezérelhető eszköz.")


@dp.message(Command("stop_all", "reload"))
async def cmd_admin_only(message: Message):
    await message.answer("Ez a parancs csak adminnak érhető el.")


# --- jóváhagyó gombok ------------------------------------------------------------
@dp.callback_query(F.data.startswith("c:"))
async def on_confirm(cb: CallbackQuery):
    try:
        _, pid, answer = cb.data.split(":")
    except ValueError:
        await cb.answer("Hibás gomb.")
        return
    await cb.answer("Feldolgozás…")
    if cb.message:
        try:
            await cb.message.edit_reply_markup(reply_markup=None)   # ne lehessen kétszer megnyomni
        except TelegramBadRequest:
            pass
    text = await control.confirm(pid, cb.from_user.id, answer == "y")
    if cb.message:
        try:
            await cb.message.edit_text(f"{cb.message.text}\n\n{text}"[:TELEGRAM_MAX])
        except TelegramBadRequest:
            await cb.message.answer(text)


# --- szöveges üzenetek → LLM ----------------------------------------------------
async def handle_question(message: Message, text: str) -> None:
    if llm_lock.locked():
        await message.answer("Épp egy másik kérdésen dolgozom, sorra kerülsz…")
    ctx = make_context(message)
    streamer = TelegramStreamer(message)
    await streamer.start()
    try:
        answer = await ask_llm(message.chat.id, text, streamer, ctx)
    except Exception as e:  # noqa: BLE001 – bármilyen hibánál cseréljük a „⏳ …” üzenetet
        log.exception("LLM hiba")
        await streamer.replace(f"⚠️ Hiba a nyelvi modell elérésekor: {type(e).__name__} {e}")
        return
    await streamer.update(answer, final=True)
    await send_attachments(message, ctx)


@dp.message(F.text)
async def on_text(message: Message):
    await handle_question(message, message.text)


@dp.message(F.voice | F.audio)
async def on_voice(message: Message):
    if not voice.enabled():
        await message.answer("A hangüzenet nincs bekapcsolva (WHISPER_CMD a .env-ben). Írd le szövegesen.")
        return
    media = message.voice or message.audio
    if media.duration and media.duration > 60:
        await message.answer("Legfeljebb 1 perces hangüzenetet értek.")
        return
    await bot.send_chat_action(message.chat.id, "typing")
    try:
        f = await bot.get_file(media.file_id)
        data = await bot.download_file(f.file_path)
        text = await voice.transcribe(data.read())
    except Exception as e:  # noqa: BLE001
        log.warning("hangfelismerés sikertelen: %s", e)
        await message.answer(f"⚠️ Nem sikerült a hangüzenet feldolgozása: {e}")
        return
    if not text:
        await message.answer("Nem értettem a hangüzenetet.")
        return
    await message.answer(f"🎤 „{text}”")
    await handle_question(message, text)


@dp.message()
async def other(message: Message):
    await message.answer("Szöveges üzenetet és hangüzenetet értek.")


# --- háttérfeladatok ------------------------------------------------------------
async def nightly_loop() -> None:
    """Naponta NIGHTLY_AT-kor (helyi idő) az éjszakai elemzés."""
    try:
        hh, mm = (int(x) for x in NIGHTLY_AT.split(":"))
    except ValueError:
        log.error("érvénytelen NIGHTLY_AT: %r (pl. 03:15) – az éjszakai elemzés kikapcsolva", NIGHTLY_AT)
        return
    while True:
        now = tools._now()
        nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        await asyncio.sleep((nxt - now).total_seconds())
        try:
            res = await analytics.nightly()
            if NIGHTLY_REPORT:
                await notify_admins(analytics.report(res["day"]))
        except Exception:  # noqa: BLE001
            log.exception("éjszakai elemzés hiba")


async def main():
    log.info("indul: modell=%s, engedélyezett felhasználók=%s", MODEL,
             sorted(ENV_ALLOWED | {u.id for u in (st.registry().users.telegram if st.registry() else [])})
             or "nincs")
    background = [asyncio.create_task(llm_chat.warmup()),
                  asyncio.create_task(control.timer_loop(notify_admins))]
    if ALERTS_ENABLED:
        background.append(asyncio.create_task(alerts.alert_loop(notify_admins)))
    if NIGHTLY_AT:
        background.append(asyncio.create_task(nightly_loop()))
    if API_ENABLED:
        import api_server
        background.append(asyncio.create_task(api_server.serve()))
    if MQTT_GATEWAY_ENABLED:
        import mqtt_gateway
        background.append(asyncio.create_task(mqtt_gateway.serve()))
    try:
        await dp.start_polling(bot)
    finally:
        for t in background:
            t.cancel()
        await llm_chat.aclose()


if __name__ == "__main__":
    asyncio.run(main())

