"""Analitika (TERV.md 8. pont): korreláció, időszakok összehasonlítása, anomáliák,
és az éjszakai elemzés.

Eszközök a modellnek:
    correlate          két szenzor összefüggése (Pearson / Spearman), a legjobb késleltetéssel
    compare_periods    egy szenzor két időszakának összevetése (pl. ez a hét vs. múlt hét)
    detect_anomalies   kiugró értékek, hirtelen ugrások, adatkiesések, küszöbátlépések

Éjszakai elemzés (`nightly`, a Telegram-bot naponta egyszer futtatja; kézzel:
`python analytics.py [YYYY-MM-DD]`): a megadott (alapból a tegnapi) nap
összesítése, anomáliái és az erős, még nem ismert összefüggések az SQLite-ba
(db.py) – így a „mi volt szokatlan a héten?” kérdés előre kiszámolt adatból is
megválaszolható, az új összefüggéseket pedig ember hagyja jóvá a relations.yaml-be.
"""
from __future__ import annotations

import asyncio
import logging
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import numpy as np

import db
from influx_reader import InfluxError, Point
from registry_loader import RegistryData, Sensor
from sensor_tools import (_error_unknown, _influx_source, _round, accessible, align_start,
                          available, choose_every, fmt_step, fmt_when, reader, registry,
                          resolve_range, resolve_sensors, sensor_list_text, tz_of)
from tools import tool

log = logging.getLogger("bot")

ANALYSIS_POINTS = 600      # ennyi pontos idősorból számolunk
MIN_PAIRS = 12             # ennél kevesebb közös pontból nem számolunk korrelációt
SUGGEST_R = 0.7            # éjszakai elemzés: ennél erősebb kapcsolat javasolt relációnak


# --- statisztika ----------------------------------------------------------------
def pearson(x: np.ndarray, y: np.ndarray) -> float | None:
    if len(x) < MIN_PAIRS or np.std(x) == 0 or np.std(y) == 0:
        return None
    return float(np.corrcoef(x, y)[0, 1])


def _ranks(a: np.ndarray) -> np.ndarray:
    order = a.argsort(kind="stable")
    ranks = np.empty(len(a))
    ranks[order] = np.arange(len(a))
    # azonos értékek átlagos rangot kapnak
    vals, inv, counts = np.unique(a, return_inverse=True, return_counts=True)
    sums = np.bincount(inv, weights=ranks)
    return (sums / counts)[inv]


def spearman(x: np.ndarray, y: np.ndarray) -> float | None:
    if len(x) < MIN_PAIRS:
        return None
    return pearson(_ranks(x), _ranks(y))


def strength_text(r: float | None) -> str:
    if r is None:
        return "nem számolható (kevés adat vagy állandó érték)"
    a = abs(r)
    if a < 0.2:
        return "nincs érdemi összefüggés"
    word = "gyenge" if a < 0.4 else "közepes" if a < 0.7 else "erős"
    return f"{word} {'pozitív (együtt nőnek)' if r > 0 else 'negatív (ellentétesen mozognak)'} összefüggés"


def lagged_pairs(a: dict[datetime, float], b: dict[datetime, float], step: timedelta,
                 k: int) -> tuple[np.ndarray, np.ndarray]:
    """Párok (a[t], b[t + k·step]) – pozitív k: b késve követi a-t."""
    xs, ys = [], []
    shift = step * k
    for t, v in a.items():
        w = b.get(t + shift)
        if w is not None:
            xs.append(v)
            ys.append(w)
    return np.array(xs), np.array(ys)


@dataclass
class Correlation:
    n: int
    r0: float | None
    rho0: float | None
    best_lag: timedelta
    r_best: float | None


def correlation(a: dict[datetime, float], b: dict[datetime, float], step: timedelta,
                max_lag: timedelta) -> Correlation:
    x0, y0 = lagged_pairs(a, b, step, 0)
    r0, rho0 = pearson(x0, y0), spearman(x0, y0)
    best_k, best_r = 0, r0
    kmax = int(max_lag / step) if step else 0
    for k in range(-kmax, kmax + 1):
        if k == 0:
            continue
        r = pearson(*lagged_pairs(a, b, step, k))
        if r is not None and (best_r is None or abs(r) > abs(best_r) + 0.02):
            best_k, best_r = k, r
    return Correlation(len(x0), r0, rho0, step * best_k, best_r)


def lag_text(lag: timedelta, a_name: str, b_name: str) -> str:
    if lag == timedelta(0):
        return "a két jel egyszerre mozog"
    if lag > timedelta(0):
        return f"{b_name} kb. {fmt_step(lag)} késéssel követi: {a_name}"
    return f"{a_name} kb. {fmt_step(-lag)} késéssel követi: {b_name}"


# --- adatkiolvasás ----------------------------------------------------------------
async def series_map(reg: RegistryData, key: str, t0: datetime, t1: datetime,
                     step: timedelta) -> dict[datetime, float]:
    s = reg.sensor(key)
    pts = await reader(reg, s).points(s, t0, t1, step, limit=ANALYSIS_POINTS * 3)
    return {p.time: p.value for p in pts}


def _sampling(reg: RegistryData, *keys: str) -> timedelta | None:
    vals = [reg.sensor(k).sampling for k in keys if reg.sensor(k).sampling]
    return max(vals) if vals else None


# --- correlate -------------------------------------------------------------------
@tool(
    name="correlate",
    description=lambda: (
        "Két szenzor adatainak összefüggése egy időszakban: korrelációs együttható és a "
        "legvalószínűbb késleltetés (pl. a kinti hőmérséklet 3 órával később hat a bentire). "
        "Használd, ha a felhasználó azt kérdezi, összefügg-e, hat-e egymásra két mennyiség. "
        + sensor_list_text()
    ),
    parameters={
        "type": "object",
        "properties": {
            "a": {"type": "string", "description": "Az első szenzor kulcsa (a feltételezett ok)."},
            "b": {"type": "string", "description": "A második szenzor kulcsa (a feltételezett hatás)."},
            "start": {"type": "string", "description": "Kezdet, pl. -7d, -30d. Alapból -7d."},
            "end": {"type": "string", "description": "Vége; hagyd el, ha a mostani időpontig kell."},
            "max_lag": {"type": "string", "description": "Legnagyobb vizsgált késleltetés, pl. 6h. Alapból 6h."},
        },
        "required": ["a", "b"],
    },
    label="🔗 összefüggés számítása",
    available=available,
)
async def correlate(a: str = "", b: str = "", start: str | None = None, end: str | None = None,
                    max_lag: str | None = None) -> dict:
    reg = registry()
    if reg is None:
        return {"error": "a szenzorleírás (registry) nem tölthető be"}
    keys, unknown = resolve_sensors(reg, [a, b])
    if unknown or len(keys) != 2:
        return _error_unknown(reg, unknown or ["két különböző szenzor kell"])
    ka, kb = keys
    tz = tz_of(_influx_source(reg, reg.sensor(ka)).timezone)
    now = datetime.now(tz)
    try:
        t0, t1 = resolve_range(start or "-7d", end, now)
        lag_max = parse_lag(max_lag)
    except ValueError as e:
        return {"error": str(e)}
    step = choose_every(t1 - t0, _sampling(reg, ka, kb), ANALYSIS_POINTS)
    t0 = align_start(t0, step)
    try:
        sa, sb = await asyncio.gather(series_map(reg, ka, t0, t1, step),
                                      series_map(reg, kb, t0, t1, step))
    except InfluxError as e:
        return {"error": str(e)}
    c = correlation(sa, sb, step, lag_max)
    na, nb = reg.sensor(ka).name, reg.sensor(kb).name
    out = {
        "a": ka, "b": kb, "from": fmt_when(t0, now), "to": fmt_when(t1, now),
        "step": fmt_step(step), "pairs": c.n,
        "pearson": _r(c.r0), "spearman": _r(c.rho0),
        "assessment": strength_text(c.r0),
    }
    if c.best_lag and c.r_best is not None:
        out.update(best_lag=fmt_step(abs(c.best_lag)), pearson_at_best_lag=_r(c.r_best),
                   lag_meaning=lag_text(c.best_lag, na, nb),
                   assessment_at_best_lag=strength_text(c.r_best))
    else:
        out["lag_meaning"] = lag_text(timedelta(0), na, nb)
    known = [r.description for r in reg.relations if {ka, kb} <= set(r.sensor_keys)]
    if known:
        out["known_relation"] = known
    out["note"] = "a korreláció nem bizonyít ok-okozatot"
    return out


def _r(v: float | None) -> float | None:
    return None if v is None else round(v, 2)


def parse_lag(text: str | None) -> timedelta:
    if not text:
        return timedelta(hours=6)
    from registry_loader import parse_duration
    lag = parse_duration(str(text).strip().lstrip("-"))
    return min(lag, timedelta(days=2))


# --- compare_periods ---------------------------------------------------------------
_PERIOD_WORDS = {
    "today": "today", "ma": "today", "mai nap": "today",
    "yesterday": "yesterday", "tegnap": "yesterday",
    "this_week": "this_week", "ez a hét": "this_week", "e hét": "this_week", "ezen a héten": "this_week",
    "last_week": "last_week", "múlt hét": "last_week", "előző hét": "last_week", "múlt héten": "last_week",
    "this_month": "this_month", "ez a hónap": "this_month", "ebben a hónapban": "this_month",
    "last_month": "last_month", "múlt hónap": "last_month", "előző hónap": "last_month",
    "múlt hónapban": "last_month",
    "this_year": "this_year", "idén": "this_year", "ez az év": "this_year",
    "last_year": "last_year", "tavaly": "last_year", "előző év": "last_year",
}
_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")


def _month_start(d: datetime) -> datetime:
    return d.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def parse_period(text: str, now: datetime) -> tuple[datetime, datetime, str]:
    """Időszak szövegből → (kezdet, vég, megnevezés). A vég legfeljebb a mostani időpont."""
    t = (text or "").strip().casefold()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    word = _PERIOD_WORDS.get(t)
    if word == "today":
        return midnight, now, "ma"
    if word == "yesterday":
        return midnight - timedelta(days=1), midnight, "tegnap"
    if word in ("this_week", "last_week"):
        monday = midnight - timedelta(days=now.weekday())
        if word == "this_week":
            return monday, now, "ez a hét"
        return monday - timedelta(days=7), monday, "múlt hét"
    if word in ("this_month", "last_month"):
        m0 = _month_start(now)
        if word == "this_month":
            return m0, now, "ez a hónap"
        prev = _month_start(m0 - timedelta(days=1))
        return prev, m0, "múlt hónap"
    if word in ("this_year", "last_year"):
        y0 = midnight.replace(month=1, day=1)
        if word == "this_year":
            return y0, now, "idén"
        return y0.replace(year=y0.year - 1), y0, "tavaly"
    m = _MONTH_RE.match(t)
    if m:
        start = now.replace(year=int(m.group(1)), month=int(m.group(2)), day=1, hour=0,
                            minute=0, second=0, microsecond=0)
        nxt = _month_start(start + timedelta(days=32))
        return start, min(nxt, now), t
    if ".." in t:
        a, b = t.split("..", 1)
        start, _ = _parse_point(a, now)
        end, end_is_day = _parse_point(b, now)
        if end_is_day:
            end += timedelta(days=1)          # a záró nap is benne van
        return start, min(end, now), t
    start, is_day = _parse_point(t, now)
    if is_day:
        return start, min(start + timedelta(days=1), now), t
    return start, now, t


def _parse_point(text: str, now: datetime) -> tuple[datetime, bool]:
    from sensor_tools import parse_when
    return parse_when(text.strip(), now)


async def period_stats(reg: RegistryData, key: str, t0: datetime, t1: datetime) -> dict:
    s = reg.sensor(key)
    step = choose_every(t1 - t0, s.sampling)
    r = await reader(reg, s).range(s, align_start(t0, step), t1, step, "mean")
    out: dict = {"mean": _round(r.mean), "min": _round(r.min.value) if r.min else None,
                 "max": _round(r.max.value) if r.max else None}
    if s.query.field == "energy" and r.min and r.max:
        out["consumed"] = _round(r.max.value - r.min.value)
    if s.is_state and r.mean is not None:
        out = {"on_ratio_pct": round(r.mean * 100)}
    return out


@tool(
    name="compare_periods",
    description=lambda: (
        "Egy szenzor két időszakának összehasonlítása (átlag, minimum, maximum, fogyasztás) és "
        "az eltérés százalékban. Használd, ha a felhasználó két időszakot vet össze, pl. 'ez a "
        "hét a múlt héthez képest', 'idén vs. tavaly', 'melegebb volt-e tegnap, mint ma'. "
        + sensor_list_text()
    ),
    parameters={
        "type": "object",
        "properties": {
            "sensor": {"type": "string", "description": "A szenzor kulcsa."},
            "period_a": {"type": "string",
                         "description": "Első időszak: today, yesterday, this_week, last_week, this_month, "
                                        "last_month, this_year, last_year, egy nap (2026-12-01), egy hónap "
                                        "(2026-11) vagy tartomány (2026-12-01..2026-12-07)."},
            "period_b": {"type": "string", "description": "Második időszak, ugyanígy."},
        },
        "required": ["sensor", "period_a", "period_b"],
    },
    label="⚖️ időszakok összehasonlítása",
    available=available,
)
async def compare_periods(sensor: str = "", period_a: str = "", period_b: str = "") -> dict:
    reg = registry()
    if reg is None:
        return {"error": "a szenzorleírás (registry) nem tölthető be"}
    keys, unknown = resolve_sensors(reg, [sensor])
    if unknown or not keys:
        return _error_unknown(reg, unknown or ["(nincs megadva)"])
    key = keys[0]
    s = reg.sensor(key)
    tz = tz_of(_influx_source(reg, s).timezone)
    now = datetime.now(tz)
    try:
        pa = parse_period(period_a, now)
        pb = parse_period(period_b, now)
    except ValueError as e:
        return {"error": str(e)}
    for p0, p1, _ in (pa, pb):
        if p0 >= p1:
            return {"error": "az egyik időszak még nem kezdődött el, vagy üres"}
    try:
        sa, sb = await asyncio.gather(period_stats(reg, key, pa[0], pa[1]),
                                      period_stats(reg, key, pb[0], pb[1]))
    except InfluxError as e:
        return {"error": str(e)}

    def label(p):
        partial = " (még tart)" if p[1] >= now - timedelta(minutes=1) else ""
        return {"name": p[2], "from": fmt_when(p[0], now), "to": fmt_when(p[1], now) + partial}

    out = {"sensor": key, "name": s.name, "unit": s.unit,
           "period_a": {**label(pa), **sa}, "period_b": {**label(pb), **sb}}
    diff: dict = {}
    for f in ("mean", "consumed", "on_ratio_pct"):
        va, vb = sa.get(f), sb.get(f)
        if va is not None and vb is not None:
            diff[f"{f}_a_minus_b"] = _round(va - vb)
            if vb:
                diff[f"{f}_change_pct"] = round((va - vb) / abs(vb) * 100, 1)
    out["difference"] = diff
    if "consumed" in sa and (pa[1] - pa[0]) != (pb[1] - pb[0]):
        out["note"] = "a két időszak hossza eltér – a fogyasztás nem közvetlenül összevethető"
    return out


# --- detect_anomalies -----------------------------------------------------------------
def robust_z(values: np.ndarray) -> np.ndarray:
    med = np.median(values)
    mad = np.median(np.abs(values - med)) * 1.4826
    if mad == 0:
        return np.zeros_like(values)
    return (values - med) / mad


def find_anomalies(s: Sensor, pts: list[Point], step: timedelta, now: datetime,
                   t0: datetime, t1: datetime, limit: int = 5) -> list[dict]:
    """Anomáliák egy idősorban: kiesés, kiugró érték, hirtelen ugrás, küszöbátlépés."""
    out: list[dict] = []
    expected = s.availability.expected_interval if s.availability else None
    gap_min = max(step * 2, (expected or step) * 3)
    # kiesések (a kezdet és a vég is számít)
    edges = [t0] + [p.time for p in pts] + [t1]
    for prev, nxt in zip(edges, edges[1:]):
        if nxt - prev > gap_min:
            out.append({"kind": "adatkiesés", "from": fmt_when(prev, now), "to": fmt_when(nxt, now),
                        "duration": fmt_step(_round_td(nxt - prev))})
    if len(pts) >= MIN_PAIRS and not s.is_state:
        vals = np.array([p.value for p in pts])
        # egy eseményt (pl. egy terhelési csúcsot) csak egyszer jelzünk: a közeli
        # (3 lépésen belüli) további kiugrásokat és ugrásokat összevonjuk
        events: list[datetime] = []

        def new_event(t: datetime) -> bool:
            if any(abs(t - e) <= step * 3 for e in events):
                return False
            events.append(t)
            return True

        z = robust_z(vals)
        for i in np.argsort(-np.abs(z))[:10]:
            if abs(z[i]) >= 4 and new_event(pts[i].time) and len(events) <= 3:
                out.append({"kind": "kiugró érték", "time": fmt_when(pts[i].time, now),
                            "value": _round(float(vals[i])), "typical": _round(float(np.median(vals)))})
        d = np.diff(vals)
        if len(d) >= MIN_PAIRS:
            zd = robust_z(d)
            for i in np.argsort(-np.abs(zd))[:10]:
                if abs(zd[i]) >= 6 and abs(d[i]) > 0 and new_event(pts[i + 1].time) and len(events) <= 5:
                    out.append({"kind": "hirtelen változás", "time": fmt_when(pts[i + 1].time, now),
                                "change": _round(float(d[i])), "from_value": _round(float(vals[i])),
                                "to_value": _round(float(vals[i + 1]))})
    th = s.thresholds
    if th and pts:
        if th.warn_above is not None:
            above = [p for p in pts if p.value > th.warn_above]
            if above:
                top = max(above, key=lambda p: p.value)
                out.append({"kind": f"{th.warn_above} {s.unit} felett", "first": fmt_when(above[0].time, now),
                            "max": _round(top.value), "max_time": fmt_when(top.time, now),
                            "duration_approx": fmt_step(step * len(above))})
        if th.warn_below is not None:
            below = [p for p in pts if p.value < th.warn_below]
            if below:
                low = min(below, key=lambda p: p.value)
                out.append({"kind": f"{th.warn_below} {s.unit} alatt", "first": fmt_when(below[0].time, now),
                            "min": _round(low.value), "min_time": fmt_when(low.time, now),
                            "duration_approx": fmt_step(step * len(below))})
    return out[:limit]


def _round_td(td: timedelta) -> timedelta:
    return timedelta(minutes=max(1, round(td.total_seconds() / 60)))


async def anomalies_for(reg: RegistryData, key: str, t0: datetime, t1: datetime,
                        now: datetime) -> tuple[list[dict], timedelta]:
    s = reg.sensor(key)
    step = choose_every(t1 - t0, s.sampling, ANALYSIS_POINTS)
    t0a = align_start(t0, step)
    pts = await reader(reg, s).points(s, t0a, t1, step, limit=ANALYSIS_POINTS * 3)
    return find_anomalies(s, pts, step, now, t0a, t1), step


@tool(
    name="detect_anomalies",
    description=lambda: (
        "Szokatlan események keresése szenzoradatokban: kiugró értékek, hirtelen változások, "
        "adatkiesések, küszöbátlépések. Használd, ha a felhasználó azt kérdezi, mi volt "
        "szokatlan, volt-e valami gond, kiesett-e egy szenzor. Szenzor nélkül az összeset "
        "megnézi. " + sensor_list_text()
    ),
    parameters={
        "type": "object",
        "properties": {
            "sensors": {"type": "array", "items": {"type": "string"},
                        "description": "Szenzorkulcsok; hagyd el, ha mindet meg kell nézni."},
            "start": {"type": "string", "description": "Kezdet, pl. -24h, -7d. Alapból -7d."},
            "end": {"type": "string", "description": "Vége; hagyd el, ha a mostani időpontig kell."},
        },
        "required": [],
    },
    label="🚨 anomáliák keresése",
    available=available,
)
async def detect_anomalies(sensors=None, start: str | None = None, end: str | None = None) -> dict:
    reg = registry()
    if reg is None:
        return {"error": "a szenzorleírás (registry) nem tölthető be"}
    if sensors:
        keys, unknown = resolve_sensors(reg, sensors)
        if unknown or not keys:
            return _error_unknown(reg, unknown or ["(nincs megadva)"])
    else:
        keys = list(accessible(reg))[:20]
    results, quiet = [], []
    for key in keys:
        s = reg.sensor(key)
        tz = tz_of(_influx_source(reg, s).timezone)
        now = datetime.now(tz)
        try:
            t0, t1 = resolve_range(start or "-7d", end, now)
            found, _ = await anomalies_for(reg, key, t0, t1, now)
        except ValueError as e:
            return {"error": str(e)}
        except InfluxError as e:
            results.append({"sensor": key, "error": str(e)})
            continue
        if found:
            results.append({"sensor": key, "name": s.name, "unit": s.unit, "anomalies": found})
        else:
            quiet.append(key)
    return {"results": results, "without_anomaly": quiet,
            "summary": f"{len(results)} szenzornál találtam szokatlant, {len(quiet)} rendben"}


# --- éjszakai elemzés ----------------------------------------------------------------
async def nightly(day: date | None = None) -> dict:
    """A nap összesítése, anomáliái és új összefüggés-javaslatok → SQLite. Összefoglalót ad."""
    reg = registry()
    if reg is None:
        raise RuntimeError("a registry nem tölthető be")
    summary = {"day": None, "sensors": 0, "anomalies": 0, "suggestions": 0, "errors": []}
    known_pairs = set()
    for r in reg.relations:
        ks = r.sensor_keys
        known_pairs |= {frozenset((x, y)) for x in ks for y in ks if x != y}
    for key, s in reg.sensors.items():
        src = _influx_source(reg, s)
        tz = tz_of(src.timezone)
        now = datetime.now(tz)
        d = day or (now - timedelta(days=1)).date()
        t0 = datetime(d.year, d.month, d.day, tzinfo=tz)
        t1 = t0 + timedelta(days=1)
        summary["day"] = d.isoformat()
        try:
            step = choose_every(t1 - t0, s.sampling)
            r = await reader(reg, s).range(s, t0, t1, step, "mean")
            db.execute("INSERT OR REPLACE INTO daily_summary (day, sensor, mean, min, max, min_time,"
                       " max_time, count) VALUES (?,?,?,?,?,?,?,?)",
                       (d.isoformat(), key, r.mean, r.min.value if r.min else None,
                        r.max.value if r.max else None,
                        r.min.time.astimezone(tz).strftime("%H:%M") if r.min else None,
                        r.max.time.astimezone(tz).strftime("%H:%M") if r.max else None, r.count))
            # now = a nap eleje: így az időpontok „ma HH:MM” alakúak, a „ma ” levágható
            found, _ = await anomalies_for(reg, key, t0, t1, t0)
            db.execute("DELETE FROM anomalies WHERE day = ? AND sensor = ?", (d.isoformat(), key))
            for a in found:
                detail = {k: v for k, v in a.items() if k not in ("kind", "time")}
                db.execute("INSERT INTO anomalies (day, sensor, kind, time, value, detail)"
                           " VALUES (?,?,?,?,?,?)",
                           (d.isoformat(), key, a["kind"],
                            _clock(a.get("time") or a.get("from") or a.get("first")),
                            a.get("value"), str(detail)))
            summary["sensors"] += 1
            summary["anomalies"] += len(found)
        except InfluxError as e:
            summary["errors"].append(f"{key}: {e}")
    # összefüggések a csoportokon belül (az elmúlt 7 nap alapján)
    for group, keys in reg.groups.items():
        for i, ka in enumerate(keys):
            for kb in keys[i + 1:]:
                if frozenset((ka, kb)) in known_pairs:
                    continue
                try:
                    tz = tz_of(_influx_source(reg, reg.sensor(ka)).timezone)
                    now = datetime.now(tz)
                    t0, t1 = now - timedelta(days=7), now
                    step = choose_every(t1 - t0, _sampling(reg, ka, kb), ANALYSIS_POINTS)
                    sa, sb = await asyncio.gather(series_map(reg, ka, t0, t1, step),
                                                  series_map(reg, kb, t0, t1, step))
                    c = correlation(sa, sb, step, timedelta(hours=6))
                except InfluxError as e:
                    summary["errors"].append(f"{group}: {e}")
                    continue
                if c.r_best is not None and abs(c.r_best) >= SUGGEST_R:
                    db.execute("INSERT OR REPLACE INTO relation_suggestions (a, b, r, lag_s, day)"
                               " VALUES (?,?,?,?,?)",
                               (ka, kb, round(c.r_best, 3), int(c.best_lag.total_seconds()),
                                summary["day"]))
                    summary["suggestions"] += 1
    log.info("éjszakai elemzés kész: %s", summary)
    return summary


def _clock(text: str | None) -> str | None:
    return text.removeprefix("ma ") if text else text


def report(day: str) -> str:
    """Az éjszakai elemzés eredménye szövegként (/napi parancs)."""
    rows = db.query("SELECT * FROM daily_summary WHERE day = ? ORDER BY sensor", (day,))
    if not rows:
        return f"{day}: még nincs napi összesítő (az éjszakai elemzés hajnalban fut)."
    reg = registry()
    lines = [f"📅 {day} összesítője"]
    for r in rows:
        s = reg.sensors.get(r["sensor"]) if reg else None
        name, unit = (s.name, s.unit) if s else (r["sensor"], "")
        if r["mean"] is None:
            lines.append(f"• {name}: nincs adat")
        elif s and s.is_state:
            lines.append(f"• {name}: az idő {round(r['mean'] * 100)}%-ában aktív")
        else:
            lines.append(f"• {name}: átlag {r['mean']:.1f} {unit}, min {r['min']:.1f} ({r['min_time']}),"
                         f" max {r['max']:.1f} ({r['max_time']})")
    an = db.query("SELECT * FROM anomalies WHERE day = ? ORDER BY sensor", (day,))
    if an:
        lines.append("\n⚠️ Szokatlan:")
        for a in an:
            s = reg.sensors.get(a["sensor"]) if reg else None
            lines.append(f"• {s.name if s else a['sensor']}: {a['kind']}"
                         + (f", {a['time']}" if a["time"] else "")
                         + (f" ({a['value']})" if a["value"] is not None else ""))
    sug = db.query("SELECT * FROM relation_suggestions WHERE day = ?", (day,))
    if sug:
        lines.append("\n🔗 Javasolt új összefüggések (a relations.yaml-be ember veheti fel):")
        for x in sug:
            lines.append(f"• {x['a']} ↔ {x['b']}: r = {x['r']:.2f}, késés {fmt_step(timedelta(seconds=abs(x['lag_s'])))}")
    return "\n".join(lines)


def main() -> int:
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    import llm_chat  # noqa: F401 – a .env betöltése
    day = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else None

    async def run():
        import tools
        try:
            res = await nightly(day)
        finally:
            await tools.aclose()
        print(report(res["day"]))
        for e in res["errors"]:
            print("HIBA:", e)

    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
