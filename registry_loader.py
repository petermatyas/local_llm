"""A registry (registry/*.yaml) betöltése, ellenőrzése és automatikus újratöltése.

A registry írja le, milyen adatforrások, helyek és szenzorok vannak (TERV.md 6.
pont), és hogy az egyes szenzorok adata hol található az InfluxDB-ben (9.1 pont).

Ellenőrzés betöltéskor:
    - minden fájl a sémának megfelelő (elírt vagy ismeretlen kulcs is hiba)
    - egy YAML-fájlban nincs kétszer ugyanaz a kulcs (pl. bemásolt szenzor)
    - a szenzor helye, forrása létezik; a kulcs <hely>.<név> alakú
    - a measurement/field páros és a mértékegység a 9.1-es sémában szerepel
    - a `room` tag megegyezik a szenzor helyével
Ha a módosított fájl hibás, a korábbi (jó) állapot marad érvényben, a hiba a
`last_error`-ban olvasható.

Kézi ellenőrzés a YAML szerkesztése után:
    python registry_loader.py            # a registry/ mappa
    python registry_loader.py masik_mappa
"""
from __future__ import annotations

import logging
import os
import re
import sys
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, Union

import yaml
from pydantic import (BaseModel, BeforeValidator, ConfigDict, Field, ValidationError,
                      field_validator, model_validator)

log = logging.getLogger("bot")

DEFAULT_DIR = Path(__file__).with_name("registry")
FILES = ("sources.yaml", "locations.yaml", "sensors.yaml")

# InfluxDB-séma (TERV.md 9.1): measurement → field → mértékegység
SCHEMA: dict[str, dict[str, str]] = {
    "environment": {"temperature": "°C", "humidity": "%", "pressure": "hPa",
                    "co2": "ppm", "illuminance": "lx", "pm25": "µg/m³"},
    "energy": {"power": "W", "energy": "kWh", "voltage": "V", "current": "A"},
    "state": {"contact": "", "occupancy": "", "water_leak": "", "relay": "", "heating": ""},
    "device": {"battery": "%", "linkquality": "", "rssi": "dBm", "cpu_temperature": "°C"},
}
Measurement = Literal["environment", "energy", "state", "device"]
NAME_RE = r"^[a-z0-9_]+$"            # ASCII, kisbetű: a `room` / `sensor_id` tag értékek
SENSOR_KEY_RE = r"^[a-z0-9_]+\.[a-z0-9_]+$"


class RegistryError(Exception):
    """Hibás vagy hiányzó registry-fájl; az üzenet emberi olvasásra szánt."""


# --- segédtípusok -------------------------------------------------------------
_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(s|m|h|d|w)\s*$")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


def parse_duration(value: Any) -> timedelta:
    """'10s', '5m', '1h', '365d', '2w' → timedelta."""
    if isinstance(value, timedelta):
        return value
    m = _DURATION_RE.match(str(value))
    if not m:
        raise ValueError(f"érvénytelen időtartam: {value!r} (pl. 10s, 5m, 1h, 365d)")
    return timedelta(**{_UNITS[m.group(2)]: float(m.group(1))})


Duration = Annotated[timedelta, BeforeValidator(parse_duration)]


class _Model(BaseModel):
    # extra="forbid": az elírt kulcs (pl. `locaton`) hiba legyen, ne csendben elvesszen
    model_config = ConfigDict(extra="forbid", frozen=True)


# --- sources.yaml -------------------------------------------------------------
class InfluxSource(_Model):
    type: Literal["influxdb2"]
    description: str = ""
    url: str
    org: str
    bucket: str
    bucket_hourly: str | None = None
    token_env: str
    read_only: bool = True
    retention: Duration | None = None
    timezone: str = "Europe/Budapest"

    @property
    def token(self) -> str | None:
        return os.getenv(self.token_env)


class MqttSource(_Model):
    type: Literal["mqtt"]
    description: str = ""
    url: str
    username_env: str | None = None
    password_env: str | None = None


class HttpSource(_Model):
    type: Literal["http"]
    description: str = ""
    url: str
    docs: str | None = None


Source = Annotated[Union[InfluxSource, MqttSource, HttpSource], Field(discriminator="type")]


class SourcesFile(_Model):
    sources: dict[str, Source]


# --- locations.yaml -----------------------------------------------------------
class Location(_Model):
    name: str
    aliases: list[str] = []
    floor: str | None = None
    area_m2: float | None = None
    orientation: str | None = None
    description: str | None = None


class LocationsFile(_Model):
    locations: dict[Annotated[str, Field(pattern=NAME_RE)], Location]


# --- sensors.yaml -------------------------------------------------------------
class Query(_Model):
    measurement: Measurement
    field: str
    tags: dict[str, Annotated[str, Field(pattern=NAME_RE)]]

    @model_validator(mode="after")
    def _check(self) -> "Query":
        fields = SCHEMA[self.measurement]
        if self.field not in fields:
            raise ValueError(f"a '{self.measurement}' measurementben nincs '{self.field}' field "
                             f"(lehetséges: {', '.join(fields)})")
        missing = {"room", "sensor_id"} - set(self.tags)
        if missing:
            raise ValueError(f"hiányzó tag(ek): {', '.join(sorted(missing))}")
        extra = set(self.tags) - {"room", "sensor_id"}
        if extra:
            raise ValueError(f"ismeretlen tag(ek): {', '.join(sorted(extra))} "
                             "(a séma csak room és sensor_id taget használ)")
        return self


class Device(_Model):
    model: str | None = None
    protocol: str | None = None
    gateway: str | None = None
    battery: bool | None = None
    placement: str | None = None
    url: str | None = None
    api_docs: str | None = None


class Availability(_Model):
    expected_interval: Duration
    since: date | None = None


class Thresholds(_Model):
    warn_above: float | None = None
    warn_below: float | None = None
    note: str | None = None


class Live(_Model):
    source: str
    topic: str
    json_path: str | None = None


class Sensor(_Model):
    name: str
    aliases: list[str] = []
    quantity: str
    unit: str
    location: str
    source: str
    query: Query
    device: Device | None = None
    sampling: Duration | None = None
    valid_range: tuple[float, float] | None = None
    accuracy: str | None = None
    availability: Availability | None = None
    thresholds: Thresholds | None = None
    states: dict[int, str] | None = None          # pl. {0: zárva, 1: nyitva}
    live: Live | None = None
    notes: str | None = None
    access: list[Literal["human", "machine"]] = ["human", "machine"]

    @field_validator("valid_range")
    @classmethod
    def _range(cls, v):
        if v is not None and v[0] >= v[1]:
            raise ValueError(f"a valid_range alsó határa ({v[0]}) nem kisebb a felsőnél ({v[1]})")
        return v

    @model_validator(mode="after")
    def _check(self) -> "Sensor":
        if self.quantity != self.query.field:
            raise ValueError(f"a quantity ({self.quantity}) és a query.field "
                             f"({self.query.field}) nem egyezik")
        expected = SCHEMA[self.query.measurement][self.query.field]
        if self.unit != expected:
            raise ValueError(f"a '{self.query.field}' mértékegysége a sémában "
                             f"{expected!r}, itt {self.unit!r} szerepel")
        return self

    @property
    def is_state(self) -> bool:
        return self.query.measurement == "state"


class SensorsFile(_Model):
    sensors: dict[Annotated[str, Field(pattern=SENSOR_KEY_RE)], Sensor]


# --- a teljes registry --------------------------------------------------------
class RegistryData(_Model):
    sources: dict[str, Source]
    locations: dict[str, Location]
    sensors: dict[str, Sensor]

    @model_validator(mode="after")
    def _cross_check(self) -> "RegistryData":
        errors = []
        for key, s in self.sensors.items():
            prefix = key.split(".", 1)[0]
            if s.location not in self.locations:
                errors.append(f"{key}: ismeretlen hely: {s.location!r}")
            if prefix != s.location:
                errors.append(f"{key}: a kulcs eleje ({prefix}) nem egyezik a hellyel ({s.location})")
            if s.query.tags["room"] != s.location:
                errors.append(f"{key}: a room tag ({s.query.tags['room']}) nem egyezik "
                              f"a hellyel ({s.location})")
            src = self.sources.get(s.source)
            if src is None:
                errors.append(f"{key}: ismeretlen forrás: {s.source!r}")
            elif src.type != "influxdb2":
                errors.append(f"{key}: a '{s.source}' forrás nem InfluxDB ({src.type})")
            if s.live:
                live = self.sources.get(s.live.source)
                if live is None or live.type != "mqtt":
                    errors.append(f"{key}: a live.source ({s.live.source}) nem létező MQTT-forrás")
        seen: dict[tuple, str] = {}
        for key, s in self.sensors.items():
            q = s.query
            ident = (s.source, q.measurement, q.field, q.tags["room"], q.tags["sensor_id"])
            if ident in seen:
                errors.append(f"{key}: ugyanarra az adatra mutat, mint {seen[ident]}")
            seen[ident] = key
        if errors:
            raise ValueError("\n".join(errors))
        return self

    # --- lekérdező segédek ---
    def sensor(self, key: str) -> Sensor:
        try:
            return self.sensors[key]
        except KeyError:
            raise KeyError(f"ismeretlen szenzor: {key!r}") from None

    def find_sensors(self, location: str | None = None, quantity: str | None = None) -> dict[str, Sensor]:
        return {k: s for k, s in self.sensors.items()
                if (location is None or s.location == location)
                and (quantity is None or s.quantity == quantity)}

    def match_location(self, text: str) -> str | None:
        """Hely kulcsa név, kulcs vagy alias alapján (kis-nagybetű mindegy)."""
        t = text.strip().casefold()
        for key, loc in self.locations.items():
            if t in (key, loc.name.casefold(), *(a.casefold() for a in loc.aliases)):
                return key
        return None


# --- YAML beolvasás -----------------------------------------------------------
class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader, ami hibát dob ismétlődő kulcsra (alapból a PyYAML csendben felülírja)."""


def _construct_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False):
    keys = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in keys:
            raise yaml.constructor.ConstructorError(
                None, None, f"ismétlődő kulcs: {key!r}", key_node.start_mark)
        keys.add(key)
    return loader.construct_mapping(node, deep)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _expand_env(value: Any, where: str) -> Any:
    """${VALTOZO} és ${VALTOZO:-alapérték} feloldása minden szöveges értékben."""
    if isinstance(value, dict):
        return {k: _expand_env(v, where) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v, where) for v in value]
    if isinstance(value, str):
        def repl(m: re.Match) -> str:
            env = os.getenv(m.group(1))
            if env is not None:
                return env
            if m.group(2) is not None:
                return m.group(2)
            raise RegistryError(f"{where}: a {m.group(1)} környezeti változó nincs beállítva "
                                "(add meg a .env-ben, vagy adj alapértéket: ${VALTOZO:-érték})")
        return _ENV_RE.sub(repl, value)
    return value


_MESSAGES = {  # a leggyakoribb pydantic-hibák magyarul
    "missing": "kötelező mező, de hiányzik",
    "extra_forbidden": "ismeretlen kulcs (elírás?)",
    "string_pattern_mismatch": "csak ékezet nélküli kisbetű, szám és _ lehet "
                               "(szenzorkulcsnál: hely.nev)",
    "string_type": "szöveget vár",
    "float_parsing": "számot vár",
    "int_parsing": "egész számot vár",
    "bool_parsing": "true vagy false értéket vár",
    "dict_type": "kulcs–érték listát vár",
    "list_type": "listát vár, pl. [a, b]",
    "union_tag_invalid": "ismeretlen forrástípus (influxdb2, mqtt vagy http lehet)",
    "union_tag_not_found": "hiányzik a type mező (influxdb2, mqtt vagy http)",
}


def _format_validation(file: str, e: ValidationError) -> str:
    lines = [f"{file}: {len(e.errors())} hiba"]
    for err in e.errors():
        # a discriminated union a típust is beteszi az útvonalba – az nem kulcs, kihagyjuk
        loc = " → ".join(str(p) for p in err["loc"] if p not in ("influxdb2", "mqtt", "http"))
        if err["type"] == "literal_error":
            msg = f"nem megengedett érték: {err['input']!r} ({err['ctx']['expected']})"
        else:
            msg = _MESSAGES.get(err["type"], err["msg"].removeprefix("Value error, "))
        lines.append(f"  {loc or '(gyökér)'}: {msg}")
    return "\n".join(lines)


def _read_yaml(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as f:
            data = yaml.load(f, Loader=_UniqueKeyLoader)
    except FileNotFoundError:
        raise RegistryError(f"hiányzó fájl: {path}") from None
    except yaml.YAMLError as e:
        raise RegistryError(f"{path.name}: YAML-hiba: {e}") from None
    if not isinstance(data, dict):
        raise RegistryError(f"{path.name}: a fájl tartalma nem kulcs–érték lista")
    return _expand_env(data, path.name)


def load(directory: Path = DEFAULT_DIR) -> RegistryData:
    """A registry egyszeri betöltése; hiba esetén RegistryError."""
    directory = Path(directory)
    parts: dict[str, Any] = {}
    for file, model in zip(FILES, (SourcesFile, LocationsFile, SensorsFile)):
        try:
            parsed = model.model_validate(_read_yaml(directory / file))
        except ValidationError as e:
            raise RegistryError(_format_validation(file, e)) from None
        parts.update(dict(parsed))
    try:
        return RegistryData(**parts)
    except ValidationError as e:
        msgs = [err["msg"].removeprefix("Value error, ") for err in e.errors()]
        raise RegistryError("összefüggés-hiba a fájlok között:\n  "
                            + "\n  ".join("\n".join(msgs).splitlines())) from None


# --- automatikus újratöltés ----------------------------------------------------
class Registry:
    """A registry aktuális állapota, a fájlok módosításakor automatikusan újratöltve.

    A `data` tulajdonság legfeljebb `check_interval` másodpercenként megnézi a
    fájlok módosítási idejét; ha változott, újratölt. Hibás új tartalom esetén a
    régi marad érvényben, a hibaüzenet a `last_error`-ban van.
    """

    def __init__(self, directory: Path = DEFAULT_DIR, check_interval: float = 2.0) -> None:
        self.directory = Path(directory)
        self.check_interval = check_interval
        self.last_error: str | None = None
        self.loaded_at: float = 0.0
        self._lock = threading.Lock()
        self._checked_at = 0.0
        self._mtimes = self._read_mtimes()
        self._data = load(self.directory)  # az első betöltés hibája kivételt dob
        self.loaded_at = time.time()

    def _read_mtimes(self) -> tuple:
        return tuple((self.directory / f).stat().st_mtime_ns
                     if (self.directory / f).exists() else None for f in FILES)

    @property
    def data(self) -> RegistryData:
        now = time.monotonic()
        if now - self._checked_at >= self.check_interval:
            self._checked_at = now
            if self._read_mtimes() != self._mtimes:
                self.reload()
        return self._data

    def reload(self) -> str | None:
        """Kézi újratöltés (pl. /reload parancs). Visszaadja a hibát, vagy None-t."""
        with self._lock:
            self._mtimes = self._read_mtimes()
            try:
                self._data = load(self.directory)
            except RegistryError as e:
                self.last_error = str(e)
                log.error("registry újratöltése sikertelen, a régi marad érvényben:\n%s", e)
                return self.last_error
            self.last_error = None
            self.loaded_at = time.time()
            log.info("registry újratöltve: %d szenzor", len(self._data.sensors))
            return None


# --- kézi ellenőrzés ----------------------------------------------------------
def _summary(data: RegistryData) -> str:
    lines = [f"Források: {len(data.sources)}, helyek: {len(data.locations)}, "
             f"szenzorok: {len(data.sensors)}", ""]
    width = max(len(k) for k in data.sensors) if data.sensors else 0
    for key, s in data.sensors.items():
        q = s.query
        lines.append(f"  {key.ljust(width)}  {s.unit or '-':>4}  "
                     f"{q.measurement}.{q.field} @ {q.tags['sensor_id']}  ({s.name})")
    return "\n".join(lines)


def main() -> int:
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    from dotenv import load_dotenv  # a ${VALTOZO} hivatkozásokhoz
    load_dotenv(Path(__file__).with_name(".env"))
    directory = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_DIR
    try:
        data = load(directory)
    except RegistryError as e:
        print(f"HIBA a registryben ({directory}):\n{e}")
        return 1
    print(f"A registry rendben ({directory}).\n")
    print(_summary(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())
