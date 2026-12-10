"""Szenzor-eszközök az LLM-nek: get_latest és get_range (TERV.md 7. pont).

A szenzorok listája és leírása a registryből jön (registry/*.yaml), az adat az
InfluxDB-ből. Az eszközök csak akkor jelennek meg a modellnek, ha a registry
betölthető és van InfluxDB-token (INFLUX_TOKEN a .env-ben).

Az eredmény mindig rövid és összesített (statisztika + legfeljebb ~36 pontos
idősor), hogy egy kis modell is jól kezelje; az időpontok helyi időben vannak.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

import registry_loader
from influx_reader import InfluxError, InfluxReader, Point
from registry_loader import InfluxSource, RegistryData, Sensor
from tools import tool

log = logging.getLogger("bot")

MAX_SPAN = timedelta(days=400)
MAX_POINTS = 36
NICE_STEPS = [timedelta(minutes=m) for m in (1, 2, 5, 10, 15, 30)] + \
             [timedelta(hours=h) for h in (1, 2, 3, 6, 12)] + \
             [timedelta(days=d) for d in (1, 2, 7, 14, 30)]

_http = httpx.AsyncClient(timeout=httpx.Timeout(15.0))
_registry: registry_loader.Registry | None = None
_registry_failed = False


# --- registry ------------------------------------------------------------------
def registry() -> RegistryData | None:
    """A registry aktuális állapota (automatikus újratöltéssel); None, ha nem tölthető be."""
    global _registry, _registry_failed
    if _registry is None:
        try:
            _registry = registry_loader.Registry()
        except registry_loader.RegistryError as e:
            if not _registry_failed:
                log.error("a registry nem tölthető be, a szenzor-eszközök kikapcsolva:\n%s", e)
                _registry_failed = True
            return None
    return _registry.data


def _influx_source(reg: RegistryData, sensor: Sensor) -> InfluxSource:
    src = reg.sources[sensor.source]
    assert isinstance(src, InfluxSource)  # a registry ellenőrzi
    return src


def available() -> bool:
    reg = registry()
    return bool(reg and reg.sensors and any(
        isinstance(s, InfluxSource) and s.token for s in reg.sources.values()))


def sensor_list_text(limit: int = 30) -> str:
    reg = registry()
    if not reg:
        return ""
    items = [f"{k} ({s.name}, {s.unit or 'állapot'})"
             for k, s in reg.sensors.items() if "human" in s.access]
    more = f" és még {len(items) - limit}" if len(items) > limit else ""
    return "Elérhető szenzorok: " + "; ".join(items[:limit]) + more + "."


def resolve_sensors(reg: RegistryData, names) -> tuple[list[str], list[str]]:
    """A modell által adott nevek → szenzorkulcsok. Kulcs, név vagy alias is lehet."""
    if isinstance(names, str):
        names = [n for n in re.split(r"[,;]", names)]
    if not isinstance(names, list):
        names = []
    keys, unknown = [], []
    for raw in names:
        n = str(raw).strip()
        if not n:
            continue
        t = n.casefold()
        key = next((k for k, s in reg.sensors.items()
                    if t in (k, s.name.casefold(), *(a.casefold() for a in s.aliases))), None)
        if key is None:
            unknown.append(n)
        elif key not in keys:
            keys.append(key)
    return keys, unknown


# --- idő ----------------------------------------------------------------------
def tz_of(name: str):
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return datetime.now().astimezone().tzinfo  # pl. Windowson tzdata csomag nélkül


_REL_RE = re.compile(r"^-?\s*(\d+(?:\.\d+)?)\s*(m|min|h|d|w)$")
_REL_UNITS = {"m": "minutes", "min": "minutes", "h": "hours", "d": "days", "w": "weeks"}
_DAY_WORDS = {"today": 0, "ma": 0, "mai nap": 0, "yesterday": 1, "tegnap": 1,
              "tegnapelőtt": 2, "day_before_yesterday": 2}

# Szöveges kifejezések („az elmúlt héten”, „utolsó 3 napban”, „last 24 hours”):
# a kis modellek gyakran ezt adják át a -7d forma helyett.
_HU_NUMBERS = {"egy": 1, "két": 2, "kettő": 2, "három": 3, "négy": 4, "öt": 5, "hat": 6,
               "hét": 7, "nyolc": 8, "kilenc": 9, "tíz": 10, "tizenkét": 12, "húsz": 20,
               "harminc": 30}
_HU_PHRASE_RE = re.compile(
    r"^(?:az?\s+)?(?:elmúlt|utolsó|múlt)\s+(?:(\d+|" + "|".join(_HU_NUMBERS) + r")\s+)?"
    r"(perc|órá|óra|nap|hét|het|hónap)\w*$")
_EN_PHRASE_RE = re.compile(r"^(?:the\s+)?(?:last|past)\s+(?:(\d+)\s+)?(minute|hour|day|week|month)s?$")
_PHRASE_UNITS = {"perc": timedelta(minutes=1), "órá": timedelta(hours=1), "óra": timedelta(hours=1),
                 "nap": timedelta(days=1), "hét": timedelta(weeks=1), "het": timedelta(weeks=1),
                 "hónap": timedelta(days=30), "minute": timedelta(minutes=1),
                 "hour": timedelta(hours=1), "day": timedelta(days=1), "week": timedelta(weeks=1),
                 "month": timedelta(days=30)}


def _parse_phrase(t: str) -> timedelta | None:
    for rx in (_HU_PHRASE_RE, _EN_PHRASE_RE):
        m = rx.match(t)
        if m:
            n = m.group(1)
            count = 1 if n is None else int(n) if n.isdigit() else _HU_NUMBERS[n]
            return count * _PHRASE_UNITS[m.group(2)]
    return None


def parse_when(text: str | None, now: datetime) -> tuple[datetime, bool]:
    """Időpont a modelltől → (időpont, naphatár-e).

    Elfogadott: now / most, -30m, -24h, -7d, -2w (a '-' elhagyható), today / ma,
    yesterday / tegnap (a nap kezdete), 2026-12-01, 2026-12-01T08:00, valamint
    szöveges kifejezések: „az elmúlt héten”, „utolsó 3 napban”, „last 24 hours”.
    """
    t = (text or "").strip().casefold()
    if t in ("", "now", "most"):
        return now, False
    m = _REL_RE.match(t)
    if m:
        return now - timedelta(**{_REL_UNITS[m.group(2)]: float(m.group(1))}), False
    phrase = _parse_phrase(t)
    if phrase is not None:
        return now - phrase, False
    if t in _DAY_WORDS:
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return midnight - timedelta(days=_DAY_WORDS[t]), True
    try:
        dt = datetime.fromisoformat(text.strip())
    except ValueError:
        raise ValueError(f"érthetetlen időpont: {text!r} (használj pl. -24h, -7d, "
                         "yesterday, today, 2026-12-01)") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=now.tzinfo)
    return dt, len(text.strip()) == 10


def resolve_range(start_text: str | None, end_text: str | None,
                  now: datetime) -> tuple[datetime, datetime]:
    start, start_is_day = parse_when(start_text or "-24h", now)
    end, _ = parse_when(end_text, now)
    if start_is_day and (end_text or "").strip().casefold() == (start_text or "").strip().casefold():
        end = start + timedelta(days=1)       # pl. start=end=yesterday → az egész tegnapi nap
    end = min(end, now)
    if start >= end:
        raise ValueError("a kezdő időpont nem korábbi a záró időpontnál")
    if end - start > MAX_SPAN:
        raise ValueError(f"legfeljebb {MAX_SPAN.days} napos időszak kérdezhető le")
    return start, end


def choose_every(span: timedelta, sampling: timedelta | None) -> timedelta:
    """A legkisebb „kerek” lépés, amivel legfeljebb MAX_POINTS pont lesz."""
    for step in NICE_STEPS:
        if span / step <= MAX_POINTS and (sampling is None or step >= sampling):
            return step
    return NICE_STEPS[-1]


def align_start(start: datetime, step: timedelta) -> datetime:
    """A kezdőpont lefelé kerekítése a lépésre (helyi időben), hogy az első ablak
    se legyen csonka: -7d 6 órás lépéssel pl. 14:17 helyett 12:00-tól."""
    if step > timedelta(days=1):
        return start
    midnight = start.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + ((start - midnight) // step) * step


def fmt_step(td: timedelta) -> str:
    s = int(td.total_seconds())
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s % n == 0:
            return f"{s // n}{unit}"
    return f"{s}s"


def fmt_age(td: timedelta) -> str:
    s = int(td.total_seconds())
    if s < 90:
        return "most"
    if s < 5400:
        return f"{round(s / 60)} perce"
    if s < 2 * 86400:
        return f"{round(s / 3600)} órája"
    return f"{round(s / 86400)} napja"


def fmt_when(t: datetime, now: datetime) -> str:
    """Időpont a mostanihoz képest: "ma 11:11", "tegnap 08:05", régebbi: "2026-12-03 08:05".

    A mai és a tegnapi időpont szándékosan évszám nélküli: a kis modellek (pl. ministral-3:3b)
    a kapott évszámot hajlamosak a tanítási idejük évére átírni.
    """
    t = t.astimezone(now.tzinfo)
    days = (now.date() - t.date()).days
    if days == 0:
        return f"ma {t:%H:%M}"
    if days == 1:
        return f"tegnap {t:%H:%M}"
    return f"{t:%Y-%m-%d %H:%M}"


def _round(v: float | None) -> float | None:
    return None if v is None else round(v, 2 if abs(v) < 10 else 1)


# --- eszközök -----------------------------------------------------------------
def _error_unknown(reg: RegistryData, unknown: list[str]) -> dict:
    return {"error": f"ismeretlen szenzor: {', '.join(unknown)}",
            "available_sensors": [k for k, s in reg.sensors.items() if "human" in s.access]}


def _state_text(sensor: Sensor, value: float) -> str | None:
    if not sensor.states:
        return None
    return sensor.states.get(int(round(value)))


@tool(
    name="get_latest",
    description=lambda: (
        "Otthoni szenzorok aktuális (utolsó mért) értéke: hőmérséklet, páratartalom, "
        "fogyasztás, állapotok stb. A válasz tartalmazza a mérés idejét, és hogy a szenzor "
        "online-e. Használd, ha a felhasználó egy szenzor jelenlegi értékét kérdezi. "
        + sensor_list_text()
    ),
    parameters={
        "type": "object",
        "properties": {
            "sensors": {
                "type": "array", "items": {"type": "string"},
                "description": "Szenzorkulcsok a listából, pl. [\"haz.pi_cpu_homerseklet\"].",
            },
        },
        "required": ["sensors"],
    },
    label="🌡 szenzor lekérdezése",
    available=available,
)
async def get_latest(sensors=None) -> dict:
    reg = registry()
    if reg is None:
        return {"error": "a szenzorleírás (registry) nem tölthető be"}
    keys, unknown = resolve_sensors(reg, sensors)
    if unknown or not keys:
        return _error_unknown(reg, unknown or ["(nincs megadva)"])

    async def one(key: str) -> dict:
        s = reg.sensor(key)
        src = _influx_source(reg, s)
        tz = tz_of(src.timezone)
        now = datetime.now(tz)
        item: dict = {"sensor": key, "name": s.name}
        try:
            p = await InfluxReader(src, _http).latest(s)
        except InfluxError as e:
            return {**item, "error": str(e)}
        if p is None:
            return {**item, "status": "nincs adat az elmúlt 30 napban"}
        age = now - p.time
        item.update(value=_round(p.value), unit=s.unit,
                    time=fmt_when(p.time, now), age=fmt_age(age))
        state = _state_text(s, p.value)
        if state:
            item["state"] = state
        expected = s.availability.expected_interval if s.availability else None
        item["status"] = "offline" if expected and age > expected else "online"
        if s.valid_range and not (s.valid_range[0] <= p.value <= s.valid_range[1]):
            item["warning"] = "az érték az érvényes tartományon kívül esik, valószínűleg hibás mérés"
        elif s.thresholds and s.thresholds.warn_above is not None and p.value > s.thresholds.warn_above:
            item["warning"] = s.thresholds.note or f"{s.thresholds.warn_above} {s.unit} felett"
        elif s.thresholds and s.thresholds.warn_below is not None and p.value < s.thresholds.warn_below:
            item["warning"] = s.thresholds.note or f"{s.thresholds.warn_below} {s.unit} alatt"
        if s.notes:
            item["notes"] = s.notes
        return item

    return {"results": list(await asyncio.gather(*(one(k) for k in keys)))}


@tool(
    name="get_range",
    description=lambda: (
        "Otthoni szenzor adatai egy időszakra: átlag, minimum és maximum (időponttal), "
        "és egy rövid, összesített idősor. Használd, ha a felhasználó múltbeli értéket, "
        "alakulást, csúcsot vagy átlagot kérdez (pl. 'tegnap', 'az elmúlt héten', "
        "'mikor volt a legmelegebb'). " + sensor_list_text()
    ),
    parameters={
        "type": "object",
        "properties": {
            "sensors": {
                "type": "array", "items": {"type": "string"},
                "description": "Szenzorkulcsok a listából.",
            },
            "start": {
                "type": "string",
                "description": "Az időszak kezdete. Példák: 'az elmúlt 6 órában' → -6h; "
                               "'az elmúlt héten' → -7d; 'az elmúlt hónapban' → -30d; "
                               "'ma' → today; 'tegnap' → yesterday (end=today); "
                               "adott nap → 2026-12-01. Alapból -24h.",
            },
            "end": {
                "type": "string",
                "description": "Az időszak vége; hagyd el, ha a mostani időpontig kell. "
                               "Csak a 'tegnap' kérdésnél: today.",
            },
            "agg": {
                "type": "string", "enum": ["mean", "min", "max"],
                "description": "Az idősor összesítése időablakonként, alapból mean.",
            },
        },
        "required": ["sensors"],
    },
    label="📈 szenzoradatok lekérdezése",
    available=available,
)
async def get_range(sensors=None, start: str | None = None, end: str | None = None,
                    agg: str = "mean") -> dict:
    reg = registry()
    if reg is None:
        return {"error": "a szenzorleírás (registry) nem tölthető be"}
    keys, unknown = resolve_sensors(reg, sensors)
    if unknown or not keys:
        return _error_unknown(reg, unknown or ["(nincs megadva)"])
    if agg not in ("mean", "min", "max"):
        agg = "mean"

    async def one(key: str) -> dict:
        s = reg.sensor(key)
        src = _influx_source(reg, s)
        tz = tz_of(src.timezone)
        now = datetime.now(tz)
        t0, t1 = resolve_range(start, end, now)
        every = choose_every(t1 - t0, s.sampling)
        t0 = align_start(t0, every)
        item: dict = {"sensor": key, "name": s.name, "unit": s.unit,
                      "from": t0.strftime("%Y-%m-%d %H:%M"), "to": t1.strftime("%Y-%m-%d %H:%M"),
                      "every": fmt_step(every), "agg": agg}
        try:
            r = await InfluxReader(src, _http).range(s, t0, t1, every, agg)
        except InfluxError as e:
            return {**item, "error": str(e)}
        if not r.series and r.mean is None:
            return {**item, "status": "nincs adat ebben az időszakban"}
        fmt = "%H:%M" if t1 - t0 <= timedelta(days=1) else "%m-%d %H:%M"

        def tm(p: Point) -> str:
            return fmt_when(p.time, now)

        stats: dict = {"mean": _round(r.mean)}
        if r.min:
            stats.update(min=_round(r.min.value), min_time=tm(r.min))
        if r.max:
            stats.update(max=_round(r.max.value), max_time=tm(r.max))
        if s.query.field == "energy" and r.min and r.max:
            stats["consumed"] = _round(r.max.value - r.min.value)   # növekvő számláló
        if s.is_state and r.mean is not None:
            on = s.states.get(1, "1") if s.states else "1"
            stats = {f"{on}_ratio_pct": round(r.mean * 100)}
        item["stats"] = stats
        item["series"] = [[p.time.astimezone(tz).strftime(fmt), _round(p.value)] for p in r.series]
        if s.thresholds and s.thresholds.warn_above is not None and r.max \
                and r.max.value > s.thresholds.warn_above:
            item["warning"] = (f"a maximum {s.thresholds.warn_above} {s.unit} felett volt"
                               + (f" ({s.thresholds.note})" if s.thresholds.note else ""))
        return item

    try:
        results = list(await asyncio.gather(*(one(k) for k in keys)))
    except ValueError as e:  # hibás időpont: a modell kapja meg, javíthat
        return {"error": str(e)}
    return {"results": results}


async def aclose() -> None:
    await _http.aclose()
