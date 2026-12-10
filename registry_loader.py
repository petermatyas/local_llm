"""A registry (registry/*.yaml) betöltése, ellenőrzése és automatikus újratöltése.

A registry írja le, milyen adatforrások, helyek és szenzorok vannak (TERV.md 6.
pont), és hogy az egyes szenzorok adata hol található az InfluxDB-ben (9.1 pont).
Opcionális fájlok (ha hiányoznak, üresnek számítanak):
    relations.yaml   ismert összefüggések, szenzorcsoportok (6.4)
    actuators.yaml   vezérelhető eszközök, műveletek, korlátok (6.5)
    tools.yaml       eszközök engedélyezése, felhasználók, gépi kliensek (6.6)
A registry helye a REGISTRY_DIR környezeti változóval felülírható.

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
OPTIONAL_FILES = ("relations.yaml", "actuators.yaml", "tools.yaml")


def default_dir() -> Path:
    """A registry mappája: REGISTRY_DIR, ha meg van adva, különben a registry/."""
    env = os.getenv("REGISTRY_DIR")
    return Path(env) if env else DEFAULT_DIR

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


# --- relations.yaml -----------------------------------------------------------
class Relation(_Model):
    id: str
    description: str
    cause: str | None = None
    effect: str | list[str] | None = None
    signals: list[str] = []
    expected: Literal["positive", "negative"] | None = None
    lag: Duration | None = None

    @property
    def sensor_keys(self) -> list[str]:
        effect = [self.effect] if isinstance(self.effect, str) else (self.effect or [])
        return [k for k in [self.cause, *effect, *self.signals] if k]


class RelationsFile(_Model):
    relations: list[Relation] = []
    groups: dict[str, list[str]] = {}


# --- actuators.yaml -----------------------------------------------------------
_PLACEHOLDER_RE = re.compile(r"\{([a-z_][a-z0-9_]*)\}")
_RATE_RE = re.compile(r"^\s*(\d+)\s*/\s*(\d*)\s*(m|h|d)\s*$")
_HHMM_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


class ParamSpec(_Model):
    type: Literal["number", "integer"] = "number"
    min: float
    max: float
    step: float | None = None
    unit: str = ""

    @model_validator(mode="after")
    def _check(self) -> "ParamSpec":
        if self.min > self.max:
            raise ValueError(f"a min ({self.min}) nagyobb a max-nál ({self.max})")
        if self.step is not None and self.step <= 0:
            raise ValueError("a step pozitív szám legyen")
        return self


class HttpRequest(_Model):
    verb: Literal["GET", "POST"] = "GET"
    path: str
    body: str | None = None


class Expect(_Model):
    """A végrehajtás ellenőrzése a state_sensor alapján (pl. kikapcsolás után < 5 W)."""
    above: float | None = None
    below: float | None = None


class Action(_Model):
    name: str | None = None                 # magyar megnevezés (gombokhoz, üzenetekhez)
    aliases: list[str] = []
    method: Literal["http", "mqtt"]
    request: HttpRequest | None = None      # http
    topic: str | None = None                # mqtt
    payload: str | None = None              # mqtt
    params: dict[Annotated[str, Field(pattern=r"^[a-z_][a-z0-9_]*$")], ParamSpec] = {}
    max_duration: Duration | None = None    # ennyi idő után automatikus visszaállítás
    revert: str | None = None               # a visszaállító művelet neve
    expect: Expect | None = None

    @model_validator(mode="after")
    def _check(self) -> "Action":
        if self.method == "http":
            if self.request is None:
                raise ValueError("http műveletnél a request (verb, path) kötelező")
            templates = [self.request.path, self.request.body or ""]
        else:
            if not self.topic or self.payload is None:
                raise ValueError("mqtt műveletnél a topic és a payload kötelező")
            templates = [self.topic, self.payload]
        used = {m for t in templates for m in _PLACEHOLDER_RE.findall(t)}
        if used - set(self.params):
            raise ValueError(f"a sablonban szereplő paraméter nincs a params között: "
                             f"{', '.join(sorted(used - set(self.params)))}")
        if set(self.params) - used:
            raise ValueError(f"a params között olyan paraméter is van, amit a sablon nem használ: "
                             f"{', '.join(sorted(set(self.params) - used))}")
        if self.max_duration and not self.revert:
            raise ValueError("max_duration mellé a revert (visszaállító művelet) is kell")
        return self


class Actuator(_Model):
    name: str
    aliases: list[str] = []
    location: str | None = None
    device: Device | None = None
    mqtt_source: str | None = None          # alapból az egyetlen mqtt forrás
    state_sensor: str | None = None
    verify_delay: Duration = timedelta(seconds=8)
    actions: dict[Annotated[str, Field(pattern=r"^[a-z_][a-z0-9_]*$")], Action]
    confirm: Literal["always", "never"] = "always"
    channels: list[Literal["human", "machine"]] = ["human"]
    machine_clients: list[str] = []
    roles: list[Literal["admin", "user"]] = ["admin", "user"]
    rate_limit: str | None = None           # pl. 6/h, 20/d, 3/10m
    quiet_hours: str | None = None          # pl. 22:00-06:00 – ekkor nem kapcsolható

    @field_validator("rate_limit")
    @classmethod
    def _rate(cls, v):
        if v is not None and not _RATE_RE.match(v):
            raise ValueError(f"érvénytelen rate_limit: {v!r} (pl. 6/h, 20/d, 3/10m)")
        return v

    @field_validator("quiet_hours")
    @classmethod
    def _quiet(cls, v):
        if v is not None and not _HHMM_RE.match(v):
            raise ValueError(f"érvénytelen quiet_hours: {v!r} (pl. 22:00-06:00)")
        return v

    @model_validator(mode="after")
    def _check(self) -> "Actuator":
        for key, a in self.actions.items():
            if a.revert and a.revert not in self.actions:
                raise ValueError(f"{key}: a revert művelet ({a.revert}) nem létezik")
            if a.revert and self.actions[a.revert].params:
                raise ValueError(f"{key}: a revert művelet ({a.revert}) nem kérhet paramétert")
            if a.method == "http" and not (self.device and self.device.url):
                raise ValueError(f"{key}: http művelethez a device.url kötelező")
        return self

    def rate(self) -> tuple[int, timedelta] | None:
        if not self.rate_limit:
            return None
        m = _RATE_RE.match(self.rate_limit)
        n, mult, unit = int(m.group(1)), int(m.group(2) or 1), m.group(3)
        return n, timedelta(**{_UNITS[unit]: mult})

    def quiet(self) -> tuple[int, int] | None:
        """A csendes időszak kezdete és vége percben (éjfél óta)."""
        if not self.quiet_hours:
            return None
        h1, m1, h2, m2 = map(int, _HHMM_RE.match(self.quiet_hours).groups())
        return h1 * 60 + m1, h2 * 60 + m2


class ActuatorsFile(_Model):
    actuators: dict[Annotated[str, Field(pattern=NAME_RE)], Actuator] = {}


# --- tools.yaml ---------------------------------------------------------------
Channel = Literal["human", "machine"]


class ToolPolicy(_Model):
    enabled: bool = True
    channels: list[Channel] = ["human", "machine"]
    max_range: Duration | None = None
    max_points: int | None = None
    max_rows: int | None = None
    note: str | None = None


class TelegramUser(_Model):
    id: int
    name: str = ""
    role: Literal["admin", "user"] = "user"


class Users(_Model):
    telegram: list[TelegramUser] = []


class ApiClient(_Model):
    transport: Literal["rest", "mqtt"]
    key_env: str | None = None              # rest: az API-kulcs környezeti változója
    mqtt_user: str | None = None
    allow_tools: list[str] = []
    format: Literal["json", "compact"] = "json"

    @model_validator(mode="after")
    def _check(self) -> "ApiClient":
        if self.transport == "rest" and not self.key_env:
            raise ValueError("rest kliensnél a key_env kötelező")
        return self

    @property
    def key(self) -> str | None:
        return os.getenv(self.key_env) if self.key_env else None


class ToolsFile(_Model):
    tools: dict[str, ToolPolicy] = {}
    users: Users = Users()
    api_clients: dict[Annotated[str, Field(pattern=NAME_RE)], ApiClient] = {}


# --- a teljes registry --------------------------------------------------------
class RegistryData(_Model):
    sources: dict[str, Source]
    locations: dict[str, Location]
    sensors: dict[str, Sensor]
    relations: list[Relation] = []
    groups: dict[str, list[str]] = {}
    actuators: dict[str, Actuator] = {}
    tools: dict[str, ToolPolicy] = {}
    users: Users = Users()
    api_clients: dict[str, ApiClient] = {}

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
        for rel in self.relations:
            for k in rel.sensor_keys:
                if k not in self.sensors:
                    errors.append(f"relations → {rel.id}: ismeretlen szenzor: {k}")
        for name, keys in self.groups.items():
            for k in keys:
                if k not in self.sensors:
                    errors.append(f"groups → {name}: ismeretlen szenzor: {k}")
        for name, c in self.api_clients.items():
            if c.transport == "mqtt" and c.mqtt_user and c.mqtt_user != name:
                errors.append(f"api_clients → {name}: az MQTT-felhasználónév ({c.mqtt_user}) "
                              "egyezzen a kliens nevével (a Mosquitto ACL a llm/req/<felhasználó> "
                              "topicot engedi)")
        mqtt_sources = [k for k, s in self.sources.items() if s.type == "mqtt"]
        for key, a in self.actuators.items():
            if a.location and a.location not in self.locations:
                errors.append(f"actuators → {key}: ismeretlen hely: {a.location!r}")
            if a.state_sensor and a.state_sensor not in self.sensors:
                errors.append(f"actuators → {key}: ismeretlen state_sensor: {a.state_sensor}")
            for c in a.machine_clients:
                if c not in self.api_clients:
                    errors.append(f"actuators → {key}: a machine_clients-ben ismeretlen kliens: {c}")
            if a.machine_clients and "machine" not in a.channels:
                errors.append(f"actuators → {key}: machine_clients csak a machine csatornával együtt adható meg")
            if any(x.method == "mqtt" for x in a.actions.values()):
                src = a.mqtt_source or (mqtt_sources[0] if len(mqtt_sources) == 1 else None)
                if src is None or src not in mqtt_sources:
                    errors.append(f"actuators → {key}: mqtt művelethez kell egy mqtt forrás "
                                  "(sources.yaml), több esetén mqtt_source-szal megadva")
        if errors:
            raise ValueError("\n".join(errors))
        return self

    def mqtt_source_of(self, actuator: Actuator) -> "MqttSource | None":
        names = [k for k, s in self.sources.items() if s.type == "mqtt"]
        name = actuator.mqtt_source or (names[0] if len(names) == 1 else None)
        src = self.sources.get(name) if name else None
        return src if isinstance(src, MqttSource) else None

    def find_actuator(self, text: str) -> str | None:
        """Vezérelhető eszköz kulcsa kulcs, név vagy alias alapján."""
        t = str(text).strip().casefold()
        for key, a in self.actuators.items():
            if t in (key, a.name.casefold(), *(x.casefold() for x in a.aliases)):
                return key
        return None

    def relations_for(self, keys) -> list[Relation]:
        ks = set(keys)
        return [r for r in self.relations if ks & set(r.sensor_keys)]

    def telegram_user(self, user_id: int) -> TelegramUser | None:
        return next((u for u in self.users.telegram if u.id == user_id), None)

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

# YAML 1.2 szerinti logikai értékek: csak true / false. A PyYAML (YAML 1.1) az on / off /
# yes / no szavakat is bool-nak olvasná – így az `on:` / `off:` művelet kulcsa True / False lenne.
_UniqueKeyLoader.yaml_implicit_resolvers = {
    ch: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:bool"]
    for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
for _ch in "tTfF":
    _UniqueKeyLoader.yaml_implicit_resolvers.setdefault(_ch, []).append(
        ("tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")))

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


def _read_yaml(path: Path, optional: bool = False) -> dict:
    try:
        with path.open(encoding="utf-8") as f:
            data = yaml.load(f, Loader=_UniqueKeyLoader)
    except FileNotFoundError:
        raise RegistryError(f"hiányzó fájl: {path}") from None
    except yaml.YAMLError as e:
        raise RegistryError(f"{path.name}: YAML-hiba: {e}") from None
    if data is None and optional:
        return {}                     # csak megjegyzéseket tartalmazó opcionális fájl
    if not isinstance(data, dict):
        raise RegistryError(f"{path.name}: a fájl tartalma nem kulcs–érték lista")
    return _expand_env(data, path.name)


def load(directory: Path | None = None) -> RegistryData:
    """A registry egyszeri betöltése; hiba esetén RegistryError."""
    directory = Path(directory) if directory else default_dir()
    parts: dict[str, Any] = {}
    models = {"sources.yaml": SourcesFile, "locations.yaml": LocationsFile,
              "sensors.yaml": SensorsFile, "relations.yaml": RelationsFile,
              "actuators.yaml": ActuatorsFile, "tools.yaml": ToolsFile}
    for file, model in models.items():
        path = directory / file
        if file in OPTIONAL_FILES and not path.exists():
            continue
        raw = _read_yaml(path, optional=file in OPTIONAL_FILES)
        try:
            parsed = model.model_validate(raw)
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

    def __init__(self, directory: Path | None = None, check_interval: float = 2.0) -> None:
        self.directory = Path(directory) if directory else default_dir()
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
                     if (self.directory / f).exists() else None for f in FILES + OPTIONAL_FILES)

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
             f"szenzorok: {len(data.sensors)}, összefüggések: {len(data.relations)}, "
             f"vezérelhető eszközök: {len(data.actuators)}, gépi kliensek: {len(data.api_clients)}", ""]
    width = max(len(k) for k in data.sensors) if data.sensors else 0
    for key, s in data.sensors.items():
        q = s.query
        lines.append(f"  {key.ljust(width)}  {s.unit or '-':>4}  "
                     f"{q.measurement}.{q.field} @ {q.tags['sensor_id']}  ({s.name})")
    for key, a in data.actuators.items():
        lines.append(f"  {key}: {a.name} – {', '.join(a.actions)} "
                     f"(megerősítés: {a.confirm}, csatorna: {', '.join(a.channels)})")
    return "\n".join(lines)


def main() -> int:
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    from dotenv import load_dotenv  # a ${VALTOZO} hivatkozásokhoz
    load_dotenv(Path(__file__).with_name(".env"))
    directory = Path(sys.argv[1]) if len(sys.argv) > 1 else default_dir()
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
