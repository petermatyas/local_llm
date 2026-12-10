"""Az LLM által hívható eszközök (function calling) – adatbázis nélkül.

Új eszköz hozzáadása: írj egy async függvényt, és tedd elé a @tool(...)
dekorátort a leírással és a paraméterek JSON-sémájával. A modell a leírás
alapján dönti el, mikor hívja meg, ezért az legyen pontos és rövid.

Beállítások (.env):
    TIMEZONE        időzóna, alapból Europe/Budapest
    LOCATION_NAME   alapértelmezett hely neve az időjáráshoz, alapból Budapest
    LATITUDE        alapértelmezett hely szélessége, alapból 47.4979
    LONGITUDE       alapértelmezett hely hosszúsága, alapból 19.0402
"""
import json
import logging
import os
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

log = logging.getLogger("bot")

WEEKDAYS = ["hétfő", "kedd", "szerda", "csütörtök", "péntek", "szombat", "vasárnap"]
MONTHS = [
    "január", "február", "március", "április", "május", "június",
    "július", "augusztus", "szeptember", "október", "november", "december",
]

# WMO időjárás-kódok (Open-Meteo weather_code) magyarul
WMO_CODES = {
    0: "derült",
    1: "többnyire derült", 2: "részben felhős", 3: "borult",
    45: "köd", 48: "zúzmarás köd",
    51: "gyenge szitálás", 53: "szitálás", 55: "erős szitálás",
    56: "gyenge ónos szitálás", 57: "ónos szitálás",
    61: "gyenge eső", 63: "eső", 65: "erős eső",
    66: "gyenge ónos eső", 67: "ónos eső",
    71: "gyenge havazás", 73: "havazás", 75: "erős havazás",
    77: "hószemcse",
    80: "gyenge zápor", 81: "zápor", 82: "heves zápor",
    85: "gyenge hózápor", 86: "erős hózápor",
    95: "zivatar", 96: "zivatar jégesővel", 99: "erős zivatar jégesővel",
}

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
WEATHER_CACHE_SECONDS = 600  # ugyanarra a helyre 10 percig nem kérdezünk újra

_http = httpx.AsyncClient(timeout=httpx.Timeout(10.0))
_weather_cache: dict[tuple[float, float], tuple[float, dict]] = {}


# --- hívási környezet ---------------------------------------------------------
@dataclass
class Attachment:
    """Az eszköz által előállított, a felhasználónak küldendő melléklet."""
    kind: str                     # photo | document | confirmation
    filename: str = ""
    data: bytes = b""
    caption: str = ""
    meta: dict = field(default_factory=dict)


@dataclass
class CallContext:
    """Ki kérdez, melyik csatornán – az eszközök ebből döntik el a jogosultságot.

    A felületek (Telegram, REST, MQTT) a kérdés előtt beállítják (`use_context`);
    az eszközök a `context()`-tel olvassák, és ide teszik a mellékleteket.
    """
    channel: str = "human"        # human | machine
    user_id: int | None = None
    user_name: str = ""
    role: str = "admin"           # admin | user (emberi csatornán)
    client_id: str | None = None  # gépi kliens neve (tools.yaml api_clients)
    chat_id: int | None = None
    question: str = ""
    sensor_keys: list[str] | None = None   # előszűrt szenzorok (None = mind)
    attachments: list[Attachment] = field(default_factory=list)
    results: list[dict] = field(default_factory=list)   # az eszközök eredményei (gépi válaszhoz)

    @property
    def who(self) -> str:
        if self.channel == "machine":
            return f"kliens:{self.client_id}"
        return f"{self.user_name or 'felhasználó'} ({self.user_id})"


_ctx: ContextVar[CallContext | None] = ContextVar("tool_context", default=None)


def context() -> CallContext:
    c = _ctx.get()
    if c is None:
        c = CallContext()
        _ctx.set(c)
    return c


def use_context(ctx: CallContext) -> None:
    """Az aktuális (asyncio-)feladat hívási környezetének beállítása."""
    _ctx.set(ctx)


def attach(kind: str, filename: str = "", data: bytes = b"", caption: str = "", **meta) -> None:
    context().attachments.append(Attachment(kind, filename, data, caption, meta))


# --- eszköz-nyilvántartás -----------------------------------------------------
@dataclass
class Tool:
    name: str
    description: str | Callable[[], str]
    parameters: dict
    label: str                                   # mit írjon ki a felület hívás közben
    func: Callable[..., Awaitable[Any]]
    available: Callable[[], bool] | None = None  # None = mindig elérhető

    def is_available(self) -> bool:
        return self.available is None or self.available()


TOOLS: dict[str, Tool] = {}


def tool(name: str, description: str | Callable[[], str], parameters: dict, label: str,
         available: Callable[[], bool] | None = None):
    """Eszköz regisztrálása. A leírás függvény is lehet (pl. a registryből épített
    szenzorlistával); az `available` False-ra az eszközt a modell nem kapja meg."""
    def register(func):
        TOOLS[name] = Tool(name, description, parameters, label, func, available)
        return func
    return register


def policy_error(name: str, ctx: CallContext | None = None) -> str | None:
    """A tools.yaml szerint hívható-e az eszköz ebben a környezetben (None = igen)."""
    ctx = ctx or context()
    reg = sensor_tools.registry()
    if reg is None:
        return None
    pol = reg.tools.get(name)
    if pol is not None and not pol.enabled:
        return f"a(z) {name} eszköz ki van kapcsolva (tools.yaml)"
    if pol is not None and ctx.channel not in pol.channels:
        return f"a(z) {name} eszköz ezen a csatornán ({ctx.channel}) nem engedélyezett"
    if ctx.channel == "machine":
        client = reg.api_clients.get(ctx.client_id or "")
        if client is None or name not in client.allow_tools:
            return f"a(z) {ctx.client_id} kliens nem hívhatja a(z) {name} eszközt"
    return None


def schemas() -> list[dict]:
    """Az elérhető eszközök leírása az Ollama /api/chat `tools` mezőjéhez."""
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description() if callable(t.description) else t.description,
                "parameters": t.parameters,
            },
        }
        for t in TOOLS.values()
        if t.is_available() and policy_error(t.name) is None
    ]


def names() -> list[str]:
    """Az éppen elérhető (és ebben a környezetben engedélyezett) eszközök neve."""
    return [t.name for t in TOOLS.values() if t.is_available() and policy_error(t.name) is None]


def label(name: str) -> str:
    t = TOOLS.get(name)
    return t.label if t else name


async def call(name: str, args: Any) -> str:
    """Eszköz végrehajtása; az eredmény JSON szöveg, hiba esetén {"error": ...}."""
    t = TOOLS.get(name)
    if t is None or not t.is_available():
        return json.dumps({"error": f"ismeretlen vagy nem elérhető eszköz: {name}"},
                          ensure_ascii=False)
    denied = policy_error(name)
    if denied:
        return json.dumps({"error": denied}, ensure_ascii=False)
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except json.JSONDecodeError:
            args = {}
    if not isinstance(args, dict):
        args = {}
    # csak a sémában szereplő paramétereket adjuk tovább
    allowed = t.parameters.get("properties", {})
    args = {k: v for k, v in args.items() if k in allowed and v not in (None, "")}
    start = time.monotonic()
    try:
        result = await t.func(**args)
    except Exception as e:  # noqa: BLE001 – a hibát a modell kapja meg, ő mondja el
        log.warning("eszköz hiba: %s(%s): %s: %s", name, args, type(e).__name__, e)
        result = {"error": f"{type(e).__name__}: {e}"}
    log.info("eszköz: %s(%s) %.1f s", name, args, time.monotonic() - start)
    if isinstance(result, dict):
        context().results.append({"tool": name, "args": args, "result": result})
    return json.dumps(result, ensure_ascii=False, default=str)


async def aclose() -> None:
    await _http.aclose()
    await sensor_tools.aclose()
    import control
    await control.aclose()


# --- segédfüggvények ----------------------------------------------------------
def _timezone_name() -> str:
    return os.getenv("TIMEZONE", "Europe/Budapest")


def _now() -> datetime:
    try:
        return datetime.now(ZoneInfo(_timezone_name()))
    except ZoneInfoNotFoundError:
        return datetime.now().astimezone()  # pl. Windowson tzdata csomag nélkül


def _hu_date(d: datetime) -> str:
    return f"{d.year}. {MONTHS[d.month - 1]} {d.day}., {WEEKDAYS[d.weekday()]}"


def _default_location() -> tuple[str, float, float]:
    return (
        os.getenv("LOCATION_NAME", "Budapest"),
        float(os.getenv("LATITUDE", "47.4979")),
        float(os.getenv("LONGITUDE", "19.0402")),
    )


async def _geocode(name: str) -> tuple[str, float, float]:
    r = await _http.get(
        GEOCODING_URL, params={"name": name, "count": 1, "language": "hu", "format": "json"}
    )
    r.raise_for_status()
    results = r.json().get("results") or []
    if not results:
        raise ValueError(f"nem található ilyen település: {name}")
    p = results[0]
    full = ", ".join(x for x in (p.get("name"), p.get("country")) if x)
    return full, p["latitude"], p["longitude"]


async def _forecast(lat: float, lon: float) -> dict:
    key = (round(lat, 3), round(lon, 3))
    cached = _weather_cache.get(key)
    if cached and time.monotonic() - cached[0] < WEATHER_CACHE_SECONDS:
        return cached[1]
    r = await _http.get(
        FORECAST_URL,
        params={
            "latitude": lat,
            "longitude": lon,
            "timezone": _timezone_name(),
            "forecast_days": 7,
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                       "precipitation,weather_code,wind_speed_10m,wind_gusts_10m",
            "hourly": "temperature_2m,precipitation_probability,weather_code",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,"
                     "precipitation_probability_max,wind_speed_10m_max,wind_gusts_10m_max,"
                     "sunrise,sunset",
        },
    )
    r.raise_for_status()
    data = r.json()
    _weather_cache[key] = (time.monotonic(), data)
    return data


# --- eszközök -----------------------------------------------------------------
@tool(
    name="get_current_datetime",
    description=(
        "Visszaadja a mai dátumot, a hét napját és a pontos időt. "
        "Használd, ha a felhasználó azt kérdezi, milyen nap, hányadika vagy hány óra van, "
        "vagy ha a válaszhoz tudni kell a mai dátumot."
    ),
    parameters={"type": "object", "properties": {}, "required": []},
    label="🕒 dátum és idő lekérdezése",
)
async def get_current_datetime() -> dict:
    now = _now()
    return {
        "date": now.strftime("%Y-%m-%d"),
        "weekday": WEEKDAYS[now.weekday()],
        "time": now.strftime("%H:%M"),
        "timezone": _timezone_name(),
        "week_number": now.isocalendar().week,
        "text_hu": f"{_hu_date(now)}, {now:%H:%M}",
    }


@tool(
    name="get_weather",
    description=(
        "Időjárás és előrejelzés egy adott napra (ma és a következő 6 nap). "
        "Mai napnál a jelenlegi időjárást is visszaadja. "
        "Használd minden időjárással, hőmérséklettel, esővel, széllel kapcsolatos kérdésnél."
    ),
    parameters={
        "type": "object",
        "properties": {
            "days_ahead": {
                "type": "integer",
                "description": "Hány nap múlva: 0 = ma, 1 = holnap, 2 = holnapután, legfeljebb 6.",
            },
            "location": {
                "type": "string",
                "description": (
                    "Település neve, csak ha a felhasználó kifejezetten megnevez egyet "
                    "(pl. 'Debrecen'). Egyébként hagyd el – ekkor az otthoni helyet használja."
                ),
            },
        },
        "required": [],
    },
    label="🌦 időjárás lekérdezése",
)
async def get_weather(days_ahead: int = 0, location: str | None = None) -> dict:
    try:
        days_ahead = max(0, min(6, int(days_ahead)))
    except (TypeError, ValueError):
        days_ahead = 0
    if location:
        place, lat, lon = await _geocode(location)
    else:
        place, lat, lon = _default_location()

    data = await _forecast(lat, lon)
    daily = data["daily"]
    i = days_ahead
    day = datetime.fromisoformat(daily["time"][i])

    result: dict = {
        "location": place,
        "date": daily["time"][i],
        "weekday": WEEKDAYS[day.weekday()],
        "days_ahead": days_ahead,
        "day": {
            "description": WMO_CODES.get(daily["weather_code"][i], "ismeretlen"),
            "temp_min_c": daily["temperature_2m_min"][i],
            "temp_max_c": daily["temperature_2m_max"][i],
            "precipitation_mm": daily["precipitation_sum"][i],
            "precipitation_probability_pct": daily["precipitation_probability_max"][i],
            "wind_max_kmh": daily["wind_speed_10m_max"][i],
            "wind_gusts_max_kmh": daily["wind_gusts_10m_max"][i],
            "sunrise": daily["sunrise"][i][-5:],
            "sunset": daily["sunset"][i][-5:],
        },
    }

    if days_ahead == 0 and "current" in data:
        c = data["current"]
        result["now"] = {
            "time": c["time"][-5:],
            "description": WMO_CODES.get(c["weather_code"], "ismeretlen"),
            "temp_c": c["temperature_2m"],
            "feels_like_c": c["apparent_temperature"],
            "humidity_pct": c["relative_humidity_2m"],
            "precipitation_mm": c["precipitation"],
            "wind_kmh": c["wind_speed_10m"],
            "wind_gusts_kmh": c["wind_gusts_10m"],
        }

    # napszakok: 3 óránként reggel 6-tól este 9-ig (mai napnál csak a hátralévő órák)
    hourly = data["hourly"]
    now_hour = _now().strftime("%Y-%m-%dT%H:00") if days_ahead == 0 else ""
    parts = []
    for t, temp, prob, code in zip(
        hourly["time"], hourly["temperature_2m"],
        hourly["precipitation_probability"], hourly["weather_code"],
    ):
        if not t.startswith(daily["time"][i]) or int(t[11:13]) not in (6, 9, 12, 15, 18, 21):
            continue
        if now_hour and t < now_hour:
            continue
        parts.append({
            "time": t[11:16], "temp_c": temp, "precipitation_probability_pct": prob,
            "description": WMO_CODES.get(code, "ismeretlen"),
        })
    if parts:
        result["hourly"] = parts
    result["source"] = "Open-Meteo"
    return result


# A többi eszköz külön modulokban van; az import regisztrálja őket. A fájl végén,
# mert ezek a fenti `tool`-t használják. A sensor_tools a saját végén tölti be a
# további eszközmodulokat (analytics, docs, control), mert azok az ő függvényeit használják.
import sensor_tools  # noqa: E402
