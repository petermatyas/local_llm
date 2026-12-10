"""A szenzor-eszközök és az InfluxDB-adapter tesztjei.

Az egységtesztek mindig futnak. Az integrációs tesztek a helyi teszt-InfluxDB-t
használják (dev/docker-compose.yml + INFLUX_ADMIN_TOKEN a .env-ben); ha az nem
érhető el, kimaradnak.
"""
import asyncio
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")
import influx_reader as ir  # noqa: E402
import registry_loader as rl  # noqa: E402
import sensor_tools as st  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "registry"
TZ = st.tz_of("Europe/Budapest")
NOW = datetime(2026, 12, 8, 14, 17, tzinfo=TZ)


# --- időkezelés ---------------------------------------------------------------
@pytest.mark.parametrize("text,expected", [
    (None, NOW), ("now", NOW), ("most", NOW),
    ("-24h", NOW - timedelta(hours=24)), ("24h", NOW - timedelta(hours=24)),
    ("-30m", NOW - timedelta(minutes=30)), ("-7d", NOW - timedelta(days=7)),
    ("-2w", NOW - timedelta(weeks=2)),
    ("today", datetime(2026, 12, 8, tzinfo=TZ)), ("tegnap", datetime(2026, 12, 7, tzinfo=TZ)),
    ("2026-12-01", datetime(2026, 12, 1, tzinfo=TZ)),
    ("2026-12-01T08:30", datetime(2026, 12, 1, 8, 30, tzinfo=TZ)),
    # szöveges kifejezések, ahogy a kis modellek átadják
    ("az elmúlt héten", NOW - timedelta(weeks=1)),
    ("elmúlt hét napban", NOW - timedelta(days=7)),
    ("utolsó 3 napban", NOW - timedelta(days=3)),
    ("az elmúlt két órában", NOW - timedelta(hours=2)),
    ("múlt hónapban", NOW - timedelta(days=30)),
    ("az elmúlt 30 percben", NOW - timedelta(minutes=30)),
    ("last 24 hours", NOW - timedelta(hours=24)),
    ("past week", NOW - timedelta(weeks=1)),
])
def test_parse_when(text, expected):
    assert st.parse_when(text, NOW)[0] == expected


def test_parse_when_invalid():
    with pytest.raises(ValueError, match="érthetetlen időpont"):
        st.parse_when("múlt kedden", NOW)


def test_resolve_range_whole_day():
    start, end = st.resolve_range("yesterday", "yesterday", NOW)
    assert (start, end) == (datetime(2026, 12, 7, tzinfo=TZ), datetime(2026, 12, 8, tzinfo=TZ))
    assert st.resolve_range("yesterday", "today", NOW) == (start, end)


def test_resolve_range_limits():
    assert st.resolve_range(None, None, NOW) == (NOW - timedelta(hours=24), NOW)
    assert st.resolve_range("-1h", "2030-01-01", NOW)[1] == NOW        # jövő → most
    with pytest.raises(ValueError):
        st.resolve_range("today", "-2d", NOW)                          # fordított
    with pytest.raises(ValueError):
        st.resolve_range("-500d", None, NOW)                           # túl hosszú


@pytest.mark.parametrize("span,sampling,expected", [
    (timedelta(hours=3), timedelta(seconds=30), timedelta(minutes=5)),
    (timedelta(hours=24), timedelta(seconds=30), timedelta(hours=1)),
    (timedelta(days=7), None, timedelta(hours=6)),
    (timedelta(days=30), None, timedelta(days=1)),
    (timedelta(minutes=20), timedelta(minutes=5), timedelta(minutes=5)),  # nem sűrűbb a mintavételnél
])
def test_choose_every(span, sampling, expected):
    assert st.choose_every(span, sampling) == expected


def test_align_start():
    t = datetime(2026, 12, 1, 14, 17, tzinfo=TZ)
    assert st.align_start(t, timedelta(hours=6)) == datetime(2026, 12, 1, 12, 0, tzinfo=TZ)
    assert st.align_start(t, timedelta(minutes=5)) == datetime(2026, 12, 1, 14, 15, tzinfo=TZ)
    assert st.align_start(t, timedelta(days=1)) == datetime(2026, 12, 1, tzinfo=TZ)
    assert st.align_start(t, timedelta(days=7)) == t


def test_fmt_when():
    tz = ZoneInfo("Europe/Budapest")
    now = datetime(2026, 12, 10, 0, 30, tzinfo=tz)
    assert st.fmt_when(datetime(2026, 12, 10, 0, 5, tzinfo=tz), now) == "ma 00:05"
    # UTC-ben még előző nap, helyi időben már ma
    assert st.fmt_when(datetime(2026, 12, 9, 23, 10, tzinfo=timezone.utc), now) == "ma 00:10"
    assert st.fmt_when(datetime(2026, 12, 9, 8, 0, tzinfo=tz), now) == "tegnap 08:00"
    assert st.fmt_when(datetime(2026, 12, 3, 8, 0, tzinfo=tz), now) == "2026-12-03 08:00"


def test_fmt_age():
    assert st.fmt_age(timedelta(seconds=30)) == "most"
    assert st.fmt_age(timedelta(minutes=24)) == "24 perce"
    assert st.fmt_age(timedelta(hours=5)) == "5 órája"
    assert st.fmt_age(timedelta(days=3)) == "3 napja"


# --- szenzornevek -------------------------------------------------------------
def test_resolve_sensors():
    reg = rl.load(FIXTURE)
    keys, unknown = st.resolve_sensors(reg, ["nappali.homerseklet", "Kinti hőmérséklet",
                                             "fürdő páratartalom", "pince.homerseklet"])
    assert keys == ["nappali.homerseklet", "kint.homerseklet", "furdo.paratartalom"]
    assert unknown == ["pince.homerseklet"]
    # egyes modellek listája helyett szöveget küldenek
    assert st.resolve_sensors(reg, "nappali.homerseklet, kint.homerseklet")[0] == [
        "nappali.homerseklet", "kint.homerseklet"]
    assert st.resolve_sensors(reg, None) == ([], [])


# --- Flux-építés --------------------------------------------------------------
def test_flux_str_escapes():
    assert ir.flux_str('a"b') == '"a\\"b"'
    assert ir.flux_str("x\\y") == '"x\\\\y"'
    assert ir.flux_str("${danger}") == '"\\${danger}"'


def test_range_flux_raw_and_hourly():
    reg = rl.load(FIXTURE)
    reader = ir.InfluxReader(reg.sources["influx_haz"], http=None)
    s = reg.sensor("nappali.homerseklet")
    t1 = NOW
    flux, hourly = reader.range_flux(s, t1 - timedelta(hours=24), t1, timedelta(hours=1), "mean")
    assert not hourly and 'from(bucket: "szenzorok")' in flux and "r.agg" not in flux
    assert 'r.sensor_id == "nappali_th"' in flux and "r._value >= 5.0" in flux  # valid_range
    flux, hourly = reader.range_flux(s, t1 - timedelta(days=30), t1, timedelta(days=1), "max")
    assert hourly and 'from(bucket: "szenzorok_1h")' in flux and 'r.agg == "max"' in flux
    with pytest.raises(ValueError):
        reader.range_flux(s, t1 - timedelta(hours=1), t1, timedelta(minutes=5), "sum")


def test_parse_csv_multiple_tables():
    text = (",result,table,_time,_value\r\n,series,0,2026-12-08T10:00:00Z,1.5\r\n"
            ",series,0,2026-12-08T11:00:00Z,2.5\r\n\r\n"
            ",result,table,_value\r\n,mean,0,2\r\n\r\n")
    rows = ir.parse_csv(text)
    assert [r["result"] for r in rows] == ["series", "series", "mean"]
    assert rows[2]["_value"] == "2"


# --- integráció a helyi teszt-InfluxDB-vel -----------------------------------------
INFLUX_URL = os.getenv("INFLUX_URL", "http://localhost:8086")
ADMIN = os.getenv("INFLUX_ADMIN_TOKEN")


def _influx_up() -> bool:
    try:
        return bool(ADMIN) and httpx.get(f"{INFLUX_URL}/health", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


integration = pytest.mark.skipif(not _influx_up(), reason="nem fut a helyi teszt-InfluxDB")

TEST_SENSOR = """sensors:
  haz.teszt_homerseklet:
    name: Teszt hőmérséklet
    quantity: temperature
    unit: "°C"
    location: haz
    source: influx_haz
    query:
      measurement: environment
      field: temperature
      tags: { room: haz, sensor_id: pytest_th }
    sampling: 60s
    valid_range: [0, 100]
    availability: { expected_interval: 5m }
"""


@pytest.fixture
def influx_sensor(tmp_path, monkeypatch):
    """Egy teszt-szenzor ismert adatokkal: 30 perc, percenként 20.0, 20.1, … 22.9;
    plusz egy hibás (999) mérés, amit a valid_range kiszűr. A végén törli."""
    shutil.copy(FIXTURE / "sources.yaml", tmp_path)
    shutil.copy(FIXTURE / "locations.yaml", tmp_path)
    (tmp_path / "sensors.yaml").write_text(TEST_SENSOR, encoding="utf-8")
    monkeypatch.setenv("INFLUX_TOKEN", ADMIN)

    http = httpx.Client(base_url=INFLUX_URL, headers={"Authorization": f"Token {ADMIN}"})
    # kerek 10 percre igazítva, mint az eszközben az align_start
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    now -= timedelta(minutes=now.minute % 10)
    start = now - timedelta(minutes=30)
    lines = [f"environment,room=haz,sensor_id=pytest_th temperature={20 + i / 10:.1f} "
             f"{int((start + timedelta(minutes=i)).timestamp())}" for i in range(30)]
    lines.append(f"environment,room=haz,sensor_id=pytest_th temperature=999.0 "
                 f"{int((start + timedelta(minutes=10, seconds=30)).timestamp())}")
    params = {"org": "otthon", "bucket": "szenzorok", "precision": "s"}
    http.post("/api/v2/write", params=params, content="\n".join(lines)).raise_for_status()

    reg = rl.load(tmp_path)
    yield reg, start, now

    http.post("/api/v2/delete", params={"org": "otthon", "bucket": "szenzorok"}, json={
        "start": (start - timedelta(hours=1)).isoformat(), "stop": (now + timedelta(hours=1)).isoformat(),
        "predicate": 'sensor_id="pytest_th"'}).raise_for_status()
    http.close()


@integration
def test_reader_latest_and_range(influx_sensor):
    reg, start, now = influx_sensor
    s = reg.sensor("haz.teszt_homerseklet")

    async def run():
        async with httpx.AsyncClient() as http:
            reader = ir.InfluxReader(reg.sources["influx_haz"], http)
            latest = await reader.latest(s)
            r = await reader.range(s, start, now, timedelta(minutes=10), "mean")
            return latest, r

    latest, r = asyncio.run(run())
    assert latest.value == pytest.approx(22.9)
    assert r.count == 30                                   # a 999-es hibás mérés kiszűrve
    assert r.min.value == pytest.approx(20.0) and r.min.time == start
    assert r.max.value == pytest.approx(22.9)
    assert r.mean == pytest.approx(21.45)
    assert [round(p.value, 2) for p in r.series] == [20.45, 21.45, 22.45]


@integration
def test_tools_end_to_end(influx_sensor, monkeypatch):
    reg, _, _ = influx_sensor
    monkeypatch.setattr(st, "registry", lambda: reg)

    async def run():
        async with httpx.AsyncClient() as http:
            monkeypatch.setattr(st, "_http", http)
            return (await st.get_latest(sensors=["Teszt hőmérséklet"]),
                    await st.get_range(sensors=["haz.teszt_homerseklet"], start="-1h"),
                    await st.get_latest(sensors=["nincs.ilyen"]))

    latest, rng, err = asyncio.run(run())
    latest, rng = latest["results"][0], rng["results"][0]
    assert latest["value"] == 22.9 and latest["unit"] == "°C"
    assert latest["status"] == ("online" if datetime.now(timezone.utc) - influx_sensor[2]
                                < timedelta(minutes=4) else "offline")
    assert rng["stats"]["max"] == 22.9 and rng["every"] == "2m"
    assert "warning" not in rng
    assert "ismeretlen szenzor" in err["error"] and err["available_sensors"] == ["haz.teszt_homerseklet"]
