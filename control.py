"""Vezérlési réteg (TERV.md 6.5 és 7.1 pont): `device_control` eszköz és a megerősítés.

Folyamat:
    kérés (LLM, /kapcsol parancs vagy gépi kliens)
      → ellenőrzés: létező eszköz és művelet? csatorna, szerep, kliens jogosult?
        paraméter a min/max tartományon belül és a lépésre illeszkedik (NEM kerekít)?
        rate limit? csendes időszak?
      → emberi csatorna: függő kérés (SQLite, 60 s), a felhasználó gombbal hagyja jóvá
        gépi csatorna: csak a `machine_clients` listán lévő kliensnek hajtja végre azonnal
      → végrehajtás (HTTP / MQTT), időtúllépéssel
      → ellenőrzés a state_sensor visszaolvasásával (`expect`)
      → max_duration esetén időzített visszaállítás (SQLite – újraindulás után is)
      → napló (audit) minden lépésről

Az LLM jóváhagyást NEM adhat: a megerősítés gombnyomás (Telegram callback), amit csak
az a felhasználó adhat meg, aki a kérést indította.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

import db
import mqtt_util
from influx_reader import InfluxError
from registry_loader import Action, Actuator, RegistryData
from sensor_tools import _round, reader, registry
from tools import CallContext, attach, context, tool

log = logging.getLogger("bot")

PENDING_TTL = 60            # másodperc: ennyi ideig hagyható jóvá egy kérés
TIMER_POLL = 5              # másodperc: az időzített visszaállítások ellenőrzése
_http = httpx.AsyncClient(timeout=httpx.Timeout(10.0))
_lock = asyncio.Lock()      # egyszerre egy végrehajtás


class ControlError(Exception):
    """A kérés nem hajtható végre; az üzenet a felhasználónak / modellnek szól."""


@dataclass
class Validated:
    key: str
    actuator: Actuator
    action_key: str
    action: Action
    params: dict[str, float]

    @property
    def text(self) -> str:
        return describe(self.actuator, self.action_key, self.action, self.params)


def describe(act: Actuator, action_key: str, action: Action, params: dict) -> str:
    what = action.name or action_key
    p = ", ".join(f"{_fmt_num(v)} {action.params[k].unit}".strip() for k, v in params.items())
    return f"{act.name}: {what}" + (f" ({p})" if p else "")


def _fmt_num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else str(v)


def _tz():
    try:
        return ZoneInfo(os.getenv("TIMEZONE", "Europe/Budapest"))
    except ZoneInfoNotFoundError:
        return datetime.now().astimezone().tzinfo


# --- ellenőrzés -----------------------------------------------------------------------
def resolve(reg: RegistryData, actuator: str, action: str) -> tuple[str, Actuator, str, Action]:
    key = reg.find_actuator(actuator or "")
    if key is None:
        names = ", ".join(f"{k} ({a.name})" for k, a in reg.actuators.items()) or "nincs"
        raise ControlError(f"ismeretlen vagy nem vezérelhető eszköz: {actuator!r}. "
                           f"Vezérelhető eszközök: {names}")
    act = reg.actuators[key]
    t = (action or "").strip().casefold()
    for ak, a in act.actions.items():
        if t in (ak, (a.name or "").casefold(), *(x.casefold() for x in a.aliases)):
            return key, act, ak, a
    raise ControlError(f"a(z) {act.name} eszköznek nincs ilyen művelete: {action!r} "
                       f"(lehetséges: {', '.join(act.actions)})")


def validate_params(action: Action, params: dict | None, value=None) -> dict[str, float]:
    params = dict(params or {})
    if value is not None and len(action.params) == 1:
        params.setdefault(next(iter(action.params)), value)
    extra = set(params) - set(action.params)
    if extra:
        raise ControlError(f"ismeretlen paraméter: {', '.join(sorted(extra))}")
    out: dict[str, float] = {}
    for name, spec in action.params.items():
        if name not in params or params[name] in (None, ""):
            raise ControlError(f"hiányzik a(z) {name} paraméter ({spec.min}–{spec.max} {spec.unit})".rstrip())
        try:
            v = float(str(params[name]).replace(",", "."))
        except ValueError:
            raise ControlError(f"a(z) {name} paraméter szám legyen, nem {params[name]!r}") from None
        if not math.isfinite(v):
            raise ControlError(f"érvénytelen érték: {params[name]!r}")
        if spec.type == "integer" and not v.is_integer():
            raise ControlError(f"a(z) {name} egész szám legyen")
        if v < spec.min or v > spec.max:
            raise ControlError(f"a(z) {name} értéke ({_fmt_num(v)} {spec.unit}) a megengedett "
                               f"tartományon kívül esik: {_fmt_num(spec.min)}–{_fmt_num(spec.max)} "
                               f"{spec.unit}. Nem kerekítem, add meg újra.".replace("  ", " "))
        if spec.step:
            k = (v - spec.min) / spec.step
            if abs(k - round(k)) > 1e-6:
                raise ControlError(f"a(z) {name} csak {_fmt_num(spec.step)} {spec.unit} lépésekben "
                                   "állítható".replace("  ", " "))
        out[name] = v
    return out


def check_permission(reg: RegistryData, key: str, act: Actuator, ctx: CallContext) -> None:
    if ctx.channel not in act.channels:
        raise ControlError(f"a(z) {act.name} ezen a csatornán ({ctx.channel}) nem vezérelhető")
    if ctx.channel == "human" and ctx.role not in act.roles:
        raise ControlError(f"a(z) {act.name} vezérléséhez nincs jogosultságod ({ctx.role})")
    if ctx.channel == "machine":
        client = reg.api_clients.get(ctx.client_id or "")
        if client is None or "device_control" not in client.allow_tools:
            raise ControlError(f"a(z) {ctx.client_id} kliens nem vezérelhet eszközöket")


def check_rate(key: str, act: Actuator, now: float | None = None) -> None:
    rate = act.rate()
    if not rate:
        return
    n, period = rate
    now = now or time.time()
    rows = db.query("SELECT COUNT(*) AS c FROM audit WHERE actuator = ? AND status = 'executed'"
                    " AND channel != 'system' AND ts > ?", (key, now - period.total_seconds()))
    if rows[0]["c"] >= n:
        raise ControlError(f"a(z) {act.name} túl sokszor volt kapcsolva (legfeljebb {act.rate_limit}); "
                           "próbáld később")


def check_quiet(act: Actuator, now: datetime | None = None) -> None:
    q = act.quiet()
    if not q:
        return
    now = now or datetime.now(_tz())
    m = now.hour * 60 + now.minute
    start, end = q
    inside = start <= m < end if start <= end else (m >= start or m < end)
    if inside:
        raise ControlError(f"a(z) {act.name} csendes időszakban ({act.quiet_hours}) nem kapcsolható")


def validate(actuator: str, action: str, params: dict | None = None, value=None,
             ctx: CallContext | None = None) -> Validated:
    """A teljes ellenőrzés végrehajtás nélkül (az eval is ezt használja)."""
    reg = registry()
    if reg is None:
        raise ControlError("a registry nem tölthető be")
    ctx = ctx or context()
    key, act, ak, a = resolve(reg, actuator, action)
    check_permission(reg, key, act, ctx)
    p = validate_params(a, params, value)
    check_rate(key, act)
    check_quiet(act)
    return Validated(key, act, ak, a, p)


def _who(ctx: CallContext) -> dict:
    return {"channel": ctx.channel, "user_id": ctx.user_id, "user_name": ctx.user_name,
            "client_id": ctx.client_id}


# --- kérés, jóváhagyás --------------------------------------------------------------
async def request(actuator: str, action: str, params: dict | None = None, value=None,
                  ctx: CallContext | None = None) -> dict:
    """Vezérlési kérés: emberi csatornán függő kérés lesz, gépin végrehajtás vagy elutasítás."""
    ctx = ctx or context()
    try:
        v = validate(actuator, action, params, value, ctx)
    except ControlError as e:
        db.audit("rejected", actuator=actuator, action=action, params=params, detail=str(e), **_who(ctx))
        raise
    if ctx.channel == "machine":
        if v.actuator.confirm == "never" or (ctx.client_id in v.actuator.machine_clients):
            return await execute(v, _who(ctx))
        msg = (f"a(z) {v.actuator.name} gépi kérésre csak a machine_clients listán lévő kliensnek "
               "kapcsolható (ott nincs ember a jóváhagyáshoz)")
        db.audit("rejected", actuator=v.key, action=v.action_key, params=v.params, detail=msg, **_who(ctx))
        raise ControlError(msg)
    if v.actuator.confirm == "never":
        return await execute(v, _who(ctx))
    _expire_old()
    pid = secrets.token_hex(4)
    now = time.time()
    db.execute("INSERT INTO pending (id, created, expires, actuator, action, params, channel,"
               " user_id, user_name, client_id, chat_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (pid, now, now + PENDING_TTL, v.key, v.action_key, json.dumps(v.params),
                ctx.channel, ctx.user_id, ctx.user_name, ctx.client_id, ctx.chat_id))
    db.audit("pending", actuator=v.key, action=v.action_key, params=v.params, detail=pid, **_who(ctx))
    question = f"{v.text}?"
    attach("confirmation", caption=question, id=pid, text=question)
    return {"status": "megerősítésre vár", "request_id": pid, "what": v.text,
            "message": f"A felhasználónak {PENDING_TTL} másodpercen belül gombbal kell jóváhagynia. "
                       "Mondd el neki röviden, hogy nyomja meg a gombot; NE állítsd, hogy a művelet "
                       "már megtörtént."}


def _expire_old() -> None:
    db.execute("UPDATE pending SET status = 'expired' WHERE status = 'pending' AND expires < ?",
               (time.time(),))


async def confirm(pending_id: str, user_id: int | None, approve: bool) -> str:
    """Gombnyomás feldolgozása. Csak a kérést indító felhasználó hagyhatja jóvá."""
    rows = db.query("SELECT * FROM pending WHERE id = ?", (pending_id,))
    if not rows:
        return "Ismeretlen kérés."
    p = rows[0]
    if p["user_id"] is not None and p["user_id"] != user_id:
        return "Ezt a kérést csak az hagyhatja jóvá, aki indította."
    if p["status"] != "pending":
        return {"approved": "Ez a kérés már jóvá lett hagyva.", "denied": "Ez a kérés már el lett utasítva.",
                "expired": "A kérés lejárt."}.get(p["status"], "A kérés már nem érvényes.")
    who = {"channel": p["channel"], "user_id": p["user_id"], "user_name": p["user_name"],
           "client_id": p["client_id"]}
    params = json.loads(p["params"])
    if time.time() > p["expires"]:
        db.execute("UPDATE pending SET status = 'expired' WHERE id = ?", (pending_id,))
        db.audit("expired", actuator=p["actuator"], action=p["action"], params=params, **who)
        return f"⌛ A kérés lejárt ({PENDING_TTL} s). Kérd újra, ha még kell."
    # a jóváhagyás pillanatában újra ellenőrzünk (közben változhatott a registry, a rate limit)
    if not approve:
        db.execute("UPDATE pending SET status = 'denied' WHERE id = ?", (pending_id,))
        db.audit("denied", actuator=p["actuator"], action=p["action"], params=params, **who)
        return "❌ Rendben, nem csinálok semmit."
    db.execute("UPDATE pending SET status = 'approved' WHERE id = ?", (pending_id,))
    ctx = CallContext(channel=p["channel"], user_id=p["user_id"], user_name=p["user_name"] or "",
                      role=_role_of(p["user_id"]), client_id=p["client_id"])
    try:
        v = validate(p["actuator"], p["action"], params, ctx=ctx)
    except ControlError as e:
        db.audit("rejected", actuator=p["actuator"], action=p["action"], params=params, detail=str(e), **who)
        return f"⚠️ Nem hajtható végre: {e}"
    res = await execute(v, who)
    return res["message"]


def _role_of(user_id: int | None) -> str:
    reg = registry()
    if reg is None or user_id is None:
        return "user"
    u = reg.telegram_user(user_id)
    if u is not None:
        return u.role
    return "admin" if not reg.users.telegram else "user"


# --- végrehajtás ----------------------------------------------------------------------
_PLACEHOLDER_RE = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


def _fill(template: str, params: dict[str, float]) -> str:
    """A {param} helyőrzők cseréje. A JSON-payload többi kapcsos zárójele érintetlen marad
    (ezért nem str.format: az a {"kulcs": …} részeket is helyőrzőnek nézné)."""
    return _PLACEHOLDER_RE.sub(
        lambda m: _fmt_num(params[m.group(1)]) if m.group(1) in params else m.group(0), template)


async def _send(reg: RegistryData, act: Actuator, a: Action, params: dict[str, float]) -> str:
    if a.method == "http":
        url = act.device.url.rstrip("/") + _fill(a.request.path, params)
        body = _fill(a.request.body, params) if a.request.body else None
        r = await _http.request(a.request.verb, url, content=body)
        if r.status_code >= 400:
            raise ControlError(f"az eszköz hibát adott: HTTP {r.status_code} {r.text[:200]}")
        return f"HTTP {r.status_code}"
    src = reg.mqtt_source_of(act)
    if src is None:
        raise ControlError("nincs MQTT-forrás a sources.yaml-ben")
    topic, payload = _fill(a.topic, params), _fill(a.payload, params)
    await mqtt_util.publish(src, topic, payload)
    return f"MQTT {topic} ← {payload}"


async def _verify(reg: RegistryData, act: Actuator, a: Action) -> str:
    if not (act.state_sensor and a.expect):
        return ""
    await asyncio.sleep(act.verify_delay.total_seconds())
    s = reg.sensor(act.state_sensor)
    try:
        p = await reader(reg, s).latest(s)
    except InfluxError as e:
        return f"ellenőrzés nem sikerült: {e}"
    if p is None:
        return "ellenőrzés nem sikerült: nincs friss adat"
    ok = ((a.expect.above is None or p.value > a.expect.above)
          and (a.expect.below is None or p.value < a.expect.below))
    val = f"{_round(p.value)} {s.unit}".strip()
    return f"ellenőrizve: {s.name} = {val}" if ok else f"⚠️ a visszaolvasott érték nem a várt: {s.name} = {val}"


async def execute(v: Validated, who: dict) -> dict:
    reg = registry()
    async with _lock:
        try:
            detail = await _send(reg, v.actuator, v.action, v.params)
        except (ControlError, httpx.HTTPError, OSError, Exception) as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}" if not isinstance(e, ControlError) else str(e)
            db.audit("failed", actuator=v.key, action=v.action_key, params=v.params, detail=msg, **who)
            log.warning("vezérlés sikertelen: %s – %s", v.text, msg)
            return {"status": "sikertelen", "error": msg,
                    "message": f"⚠️ Nem sikerült: {v.text} – {msg}"}
        db.audit("executed", actuator=v.key, action=v.action_key, params=v.params, detail=detail, **who)
        log.info("vezérlés: %s (%s) – %s", v.text, who.get("user_name") or who.get("client_id") or who["channel"], detail)
        extra = ""
        if v.action.max_duration:
            due = time.time() + v.action.max_duration.total_seconds()
            db.execute("DELETE FROM timers WHERE actuator = ?", (v.key,))
            db.execute("INSERT INTO timers (actuator, action, due, created, reason) VALUES (?,?,?,?,?)",
                       (v.key, v.action.revert, due, time.time(), f"max_duration {v.action_key}"))
            back = datetime.fromtimestamp(due, _tz()).strftime("%H:%M")
            extra = f"; {back}-kor automatikusan visszaállítom ({v.action.revert})"
        elif v.action_key in {a.revert for a in v.actuator.actions.values() if a.revert}:
            db.execute("DELETE FROM timers WHERE actuator = ?", (v.key,))   # kézi visszaállítás
    check = await _verify(reg, v.actuator, v.action)
    msg = f"✅ Kész: {v.text}{extra}." + (f"\n{check}" if check else "")
    return {"status": "végrehajtva", "message": msg, "verification": check or None}


# --- időzítők, vészleállító ------------------------------------------------------------
async def run_due_timers(force: bool = False) -> list[str]:
    """A lejárt (force esetén az összes) időzített visszaállítás végrehajtása."""
    reg = registry()
    if reg is None:
        return []
    sql = "SELECT * FROM timers" + ("" if force else " WHERE due <= ?")
    rows = db.query(sql, () if force else (time.time(),))
    done = []
    for t in rows:
        db.execute("DELETE FROM timers WHERE id = ?", (t["id"],))
        act = reg.actuators.get(t["actuator"])
        if act is None or t["action"] not in act.actions:
            db.audit("failed", actuator=t["actuator"], action=t["action"], channel="system",
                     detail="az eszköz vagy a művelet már nincs a registryben")
            continue
        v = Validated(t["actuator"], act, t["action"], act.actions[t["action"]], {})
        res = await execute(v, {"channel": "system", "user_id": None, "user_name": "időzítő",
                                "client_id": None})
        done.append(res["message"])
    return done


async def stop_all() -> list[str]:
    """Vészleállító: minden max_duration-ös műveletet azonnal visszaállít."""
    msgs = await run_due_timers(force=True)
    db.audit("stop_all", channel="system", detail=f"{len(msgs)} visszaállítás")
    return msgs


async def timer_loop(notify=None) -> None:
    """Háttérfeladat: TIMER_POLL másodpercenként végrehajtja a lejárt visszaállításokat.
    Újraindulás után az elmaradtakat azonnal pótolja (az időzítők SQLite-ban vannak)."""
    while True:
        try:
            for msg in await run_due_timers():
                log.info("időzített visszaállítás: %s", msg)
                if notify:
                    await notify(f"⏱ Időzített visszaállítás: {msg}")
        except Exception:  # noqa: BLE001 – a ciklus ne álljon le egy hiba miatt
            log.exception("időzítő hiba")
        await asyncio.sleep(TIMER_POLL)


def pending_timers() -> list[dict]:
    tz = _tz()
    return [{"actuator": t["actuator"], "action": t["action"],
             "due": datetime.fromtimestamp(t["due"], tz).strftime("%H:%M")}
            for t in db.query("SELECT * FROM timers ORDER BY due")]


# --- az LLM eszköze ---------------------------------------------------------------------
def actuator_list_text() -> str:
    reg = registry()
    if not reg or not reg.actuators:
        return ""
    parts = []
    for k, a in reg.actuators.items():
        acts = []
        for ak, x in a.actions.items():
            p = "; ".join(f"{n}: {_fmt_num(sp.min)}–{_fmt_num(sp.max)} {sp.unit}".strip()
                          for n, sp in x.params.items())
            acts.append(f"{ak}{f' [{p}]' if p else ''}")
        parts.append(f"{k} ({a.name}: {', '.join(acts)})")
    return "Vezérelhető eszközök: " + "; ".join(parts) + "."


def _available() -> bool:
    reg = registry()
    return bool(reg and reg.actuators)


@tool(
    name="device_control",
    description=lambda: (
        "Otthoni eszköz kapcsolása, beállítása (pl. bojler ki/be, termosztát célhőmérséklet). "
        "Hívd meg, amikor a felhasználó kapcsolást vagy beállítást kér (pl. 'kapcsold ki a "
        "bojlert'); magadtól ne kapcsolj semmit. "
        + actuator_list_text()
    ),
    parameters={
        "type": "object",
        "properties": {
            "actuator": {"type": "string", "description": "Az eszköz kulcsa a listából, pl. bojler."},
            "action": {"type": "string", "description": "A művelet, pl. on, off, set_temperature."},
            "value": {"type": "number", "description": "A beállítandó érték, ha a művelet kér ilyet."},
        },
        "required": ["actuator", "action"],
    },
    label="🎛 vezérlési kérés",
    available=_available,
)
async def device_control(actuator: str = "", action: str = "", value=None) -> dict:
    try:
        return await request(actuator, action, value=value)
    except ControlError as e:
        return {"error": str(e), "status": "elutasítva"}


async def aclose() -> None:
    await _http.aclose()
