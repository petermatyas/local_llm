"""Olvasó adapter az InfluxDB 2.x-hez (Flux, HTTP API) – TERV.md 7. és 9.1 pont.

A lekérdezések minden paramétere (bucket, measurement, field, tagek, határok) a
registryből jön, az LLM által adott szöveg sosem kerül a Flux-kódba. A szöveges
értékeket ráadásul escape-eljük is.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from registry_loader import InfluxSource, Sensor

# ennél hosszabb időszakra (és legalább 1 órás felbontásnál) az óránkénti bucketből olvasunk
HOURLY_FROM_SPAN = timedelta(days=3)
LATEST_LOOKBACK = timedelta(days=30)


class InfluxError(Exception):
    """Az InfluxDB hibát adott vagy nem érhető el; az üzenet emberi olvasásra szánt."""


# --- Flux-építőkockák ---------------------------------------------------------
def flux_str(s: str) -> str:
    """Flux szövegliterál; a \\, " és $ (interpoláció) escape-elve."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$") + '"'


def flux_time(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def flux_duration(td: timedelta) -> str:
    return f"{max(1, int(td.total_seconds()))}s"


def sensor_filter(s: Sensor) -> str:
    q = s.query
    return (f"r._measurement == {flux_str(q.measurement)} and r._field == {flux_str(q.field)}"
            f" and r.room == {flux_str(q.tags['room'])}"
            f" and r.sensor_id == {flux_str(q.tags['sensor_id'])}")


def valid_filter(s: Sensor) -> str:
    """Az érvényes tartományon kívüli (hibás) mérések kiszűrése."""
    if not s.valid_range:
        return ""
    lo, hi = s.valid_range
    return f"\n  |> filter(fn: (r) => r._value >= {float(lo)} and r._value <= {float(hi)})"


def parse_csv(text: str) -> list[dict[str, str]]:
    """Az /api/v2/query CSV-válasza sorokra bontva (több tábla / yield is lehet benne)."""
    rows: list[dict[str, str]] = []
    header: list[str] | None = None
    for rec in csv.reader(io.StringIO(text)):
        if not rec or all(c == "" for c in rec):
            header = None                       # üres sor: új táblacsoport jön
            continue
        if len(rec) > 2 and rec[1] == "result" and rec[2] == "table":
            header = rec
            continue
        if header is not None:
            rows.append(dict(zip(header, rec)))
    return rows


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# --- eredmények ---------------------------------------------------------------
@dataclass
class Point:
    time: datetime
    value: float


@dataclass
class RangeResult:
    series: list[Point] = field(default_factory=list)
    mean: float | None = None
    min: Point | None = None
    max: Point | None = None
    count: int = 0
    hourly: bool = False          # az óránkénti bucketből jött-e


# --- az adapter ---------------------------------------------------------------
class InfluxReader:
    def __init__(self, source: InfluxSource, http: httpx.AsyncClient) -> None:
        self.source = source
        self.http = http

    async def query(self, flux: str) -> list[dict[str, str]]:
        token = self.source.token
        if not token:
            raise InfluxError(f"nincs beállítva a {self.source.token_env} (InfluxDB token) a .env-ben")
        try:
            r = await self.http.post(
                f"{self.source.url.rstrip('/')}/api/v2/query",
                params={"org": self.source.org},
                content=flux.encode("utf-8"),
                headers={"Authorization": f"Token {token}",
                         "Content-Type": "application/vnd.flux",
                         "Accept": "application/csv"},
            )
        except httpx.HTTPError as e:
            raise InfluxError(f"az InfluxDB nem érhető el ({self.source.url}): "
                              f"{type(e).__name__}") from None
        if r.status_code >= 400:
            try:
                msg = r.json().get("message", r.text)
            except ValueError:
                msg = r.text
            raise InfluxError(f"InfluxDB-hiba (HTTP {r.status_code}): {msg[:300]}")
        return parse_csv(r.text)

    async def latest(self, sensor: Sensor) -> Point | None:
        """A szenzor utolsó értéke az elmúlt 30 napból (None, ha nincs adat)."""
        flux = (f"from(bucket: {flux_str(self.source.bucket)})\n"
                f"  |> range(start: -{flux_duration(LATEST_LOOKBACK)})\n"
                f"  |> filter(fn: (r) => {sensor_filter(sensor)})\n"
                f"  |> last()")
        rows = await self.query(flux)
        if not rows:
            return None
        row = max(rows, key=lambda r: r["_time"])  # több tábla esetén a legfrissebb
        return Point(parse_time(row["_time"]), float(row["_value"]))

    def use_hourly(self, start: datetime, stop: datetime, every: timedelta) -> bool:
        return bool(self.source.bucket_hourly) and stop - start > HOURLY_FROM_SPAN \
            and every >= timedelta(hours=1)

    def range_flux(self, sensor: Sensor, start: datetime, stop: datetime,
                   every: timedelta, fn: str) -> tuple[str, bool]:
        if fn not in ("mean", "min", "max"):
            raise ValueError(f"ismeretlen összesítés: {fn}")
        hourly = self.use_hourly(start, stop, every)
        bucket = self.source.bucket_hourly if hourly else self.source.bucket

        def src(agg: str) -> str:
            agg_filter = f"\n  |> filter(fn: (r) => r.agg == {flux_str(agg)})" if hourly else ""
            return (f"from(bucket: {flux_str(bucket)})\n"
                    f"  |> range(start: {flux_time(start)}, stop: {flux_time(stop)})\n"
                    f"  |> filter(fn: (r) => {sensor_filter(sensor)})"
                    f"{agg_filter}{valid_filter(sensor)}")

        # az óránkénti bucketben a min / max külön (agg taggel) van tárolva
        # az ablakok helyi idő szerint igazodnak (pl. a napi ablak helyi éjféltől)
        flux = (f'import "timezone"\n'
                f"s_mean = {src('mean')}\n"
                f"s_min = {src('min')}\n"
                f"s_max = {src('max')}\n"
                f"s_{fn} |> aggregateWindow(every: {flux_duration(every)}, fn: {fn},"
                f" createEmpty: false, timeSrc: \"_start\","
                f" location: timezone.location(name: {flux_str(self.source.timezone)}))"
                f" |> yield(name: \"series\")\n"
                f"s_mean |> mean() |> yield(name: \"mean\")\n"
                f"s_min |> min() |> yield(name: \"min\")\n"
                f"s_max |> max() |> yield(name: \"max\")\n"
                f"s_mean |> count() |> yield(name: \"count\")")
        return flux, hourly

    def points_flux(self, sensor: Sensor, start: datetime, stop: datetime,
                    every: timedelta | None, limit: int) -> str:
        hourly = every is not None and self.use_hourly(start, stop, every)
        bucket = self.source.bucket_hourly if hourly else self.source.bucket
        agg_filter = '\n  |> filter(fn: (r) => r.agg == "mean")' if hourly else ""
        window = ""
        if every is not None:
            window = (f"\n  |> aggregateWindow(every: {flux_duration(every)}, fn: mean,"
                      f" createEmpty: false, timeSrc: \"_start\","
                      f" location: timezone.location(name: {flux_str(self.source.timezone)}))")
        return (f'import "timezone"\n'
                f"from(bucket: {flux_str(bucket)})\n"
                f"  |> range(start: {flux_time(start)}, stop: {flux_time(stop)})\n"
                f"  |> filter(fn: (r) => {sensor_filter(sensor)})"
                f"{agg_filter}{valid_filter(sensor)}{window}\n"
                f"  |> keep(columns: [\"_time\", \"_value\"])\n"
                f"  |> limit(n: {int(limit)})")

    async def points(self, sensor: Sensor, start: datetime, stop: datetime,
                     every: timedelta | None = None, limit: int = 100_000) -> list[Point]:
        """Nyers pontok (every=None), vagy `every` lépésű átlagok; legfeljebb `limit` darab."""
        rows = await self.query(self.points_flux(sensor, start, stop, every, limit))
        pts = [Point(parse_time(r["_time"]), float(r["_value"]))
               for r in rows if r.get("_value", "") != ""]
        pts.sort(key=lambda p: p.time)
        return pts

    async def range(self, sensor: Sensor, start: datetime, stop: datetime,
                    every: timedelta, fn: str = "mean") -> RangeResult:
        flux, hourly = self.range_flux(sensor, start, stop, every, fn)
        res = RangeResult(hourly=hourly)
        for row in await self.query(flux):
            name, value = row.get("result"), row.get("_value", "")
            if value == "":
                continue
            if name == "series":
                res.series.append(Point(parse_time(row["_time"]), float(value)))
            elif name == "mean":
                res.mean = float(value)
            elif name in ("min", "max"):
                setattr(res, name, Point(parse_time(row["_time"]), float(value)))
            elif name == "count":
                res.count += int(value)
        res.series.sort(key=lambda p: p.time)
        return res
