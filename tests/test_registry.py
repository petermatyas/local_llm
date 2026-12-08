"""A registry_loader tesztjei. Futtatás:  python -m pytest tests"""
import os
import shutil
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import registry_loader as rl  # noqa: E402

# sokféle mintaszenzor; a valódi registry/ tartalmától független
FIXTURE = Path(__file__).parent / "fixtures" / "registry"


@pytest.fixture
def reg_dir(tmp_path: Path) -> Path:
    """A teszt-registry másolata, amit a tesztek szabadon elronthatnak."""
    shutil.copytree(FIXTURE, tmp_path, dirs_exist_ok=True)
    return tmp_path


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, f"nincs a fájlban: {old!r}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def error_of(directory: Path) -> str:
    with pytest.raises(rl.RegistryError) as e:
        rl.load(directory)
    return str(e.value)


# --- a valódi registry: csak az, hogy hibátlanul betölt --------------------------
def test_real_registry_loads():
    data = rl.load()
    assert data.sensors
    for s in data.sensors.values():
        assert s.location in data.locations


# --- teszt-registry ------------------------------------------------------------
def test_fixture_loads():
    data = rl.load(FIXTURE)
    s = data.sensor("nappali.homerseklet")
    assert s.unit == "°C"
    assert s.query.tags == {"room": "nappali", "sensor_id": "nappali_th"}
    assert s.sampling == timedelta(seconds=60)
    assert data.sources["influx_haz"].retention == timedelta(days=365)


def test_helpers():
    data = rl.load(FIXTURE)
    assert set(data.find_sensors(location="nappali")) == {
        "nappali.homerseklet", "nappali.paratartalom", "nappali.ablak"}
    assert set(data.find_sensors(quantity="temperature")) == {
        "nappali.homerseklet", "haloszoba.homerseklet", "kint.homerseklet"}
    assert data.match_location("Fürdő") == "furdo"
    assert data.match_location("kinn") == "kint"
    assert data.match_location("pince") is None
    with pytest.raises(KeyError):
        data.sensor("nincs.ilyen")


@pytest.mark.parametrize("text,expected", [
    ("10s", timedelta(seconds=10)), ("5m", timedelta(minutes=5)),
    ("1h", timedelta(hours=1)), ("365d", timedelta(days=365)), ("2w", timedelta(weeks=2)),
])
def test_parse_duration(text, expected):
    assert rl.parse_duration(text) == expected


def test_parse_duration_invalid():
    with pytest.raises(ValueError):
        rl.parse_duration("5 perc")


# --- környezeti változók -------------------------------------------------------
def test_env_default_and_override(reg_dir, monkeypatch):
    monkeypatch.delenv("INFLUX_URL", raising=False)
    assert rl.load(reg_dir).sources["influx_haz"].url == "http://localhost:8086"
    monkeypatch.setenv("INFLUX_URL", "http://192.168.1.10:8086")
    assert rl.load(reg_dir).sources["influx_haz"].url == "http://192.168.1.10:8086"


def test_env_missing_without_default(reg_dir, monkeypatch):
    monkeypatch.delenv("NINCS_ILYEN_VALTOZO", raising=False)
    edit(reg_dir / "sources.yaml", "bucket: szenzorok ", "bucket: ${NINCS_ILYEN_VALTOZO} ")
    assert "NINCS_ILYEN_VALTOZO" in error_of(reg_dir)


# --- tipikus szerkesztési hibák ------------------------------------------------
def test_typo_in_key(reg_dir):
    edit(reg_dir / "sensors.yaml", "    location: nappali\n", "    locaton: nappali\n")
    err = error_of(reg_dir)
    assert "sensors.yaml" in err and "locaton" in err


def test_duplicate_key(reg_dir):
    path = reg_dir / "sensors.yaml"
    text = path.read_text(encoding="utf-8")
    block = text[text.index("  kint.homerseklet:"):text.index("  haz.teljesitmeny:")]
    path.write_text(text + block.replace("\n", "\n", 1), encoding="utf-8")
    assert "ismétlődő kulcs" in error_of(reg_dir)


def test_unknown_field_for_measurement(reg_dir):
    edit(reg_dir / "sensors.yaml", "      field: co2\n", "      field: power\n")
    assert "nincs 'power' field" in error_of(reg_dir)


def test_wrong_unit(reg_dir):
    edit(reg_dir / "sensors.yaml", 'unit: "°C"', 'unit: "C"')
    assert "mértékegysége" in error_of(reg_dir)


def test_room_tag_mismatch(reg_dir):
    edit(reg_dir / "sensors.yaml", "tags: { room: furdo,", "tags: { room: nappali,")
    assert "room tag" in error_of(reg_dir)


def test_unknown_location(reg_dir):
    edit(reg_dir / "locations.yaml", "  kint:\n", "  kert:\n")
    assert "ismeretlen hely: 'kint'" in error_of(reg_dir)


def test_accented_tag_value(reg_dir):
    edit(reg_dir / "sensors.yaml", "sensor_id: kint_th", "sensor_id: kinti_hőmérő")
    assert "sensors.yaml" in error_of(reg_dir)


def test_same_data_twice(reg_dir):
    path = reg_dir / "sensors.yaml"
    with path.open("a", encoding="utf-8") as f:
        f.write("\n  kint.homerseklet2:\n    name: Másolat\n    quantity: temperature\n"
                "    unit: \"°C\"\n    location: kint\n    source: influx_haz\n    query:\n"
                "      measurement: environment\n      field: temperature\n"
                "      tags: { room: kint, sensor_id: kint_th }\n")
    assert "ugyanarra az adatra mutat, mint kint.homerseklet" in error_of(reg_dir)


# --- automatikus újratöltés ----------------------------------------------------
def _touch_later(path: Path) -> None:
    """Biztosan új módosítási idő (egyes fájlrendszereken durva a felbontás)."""
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


def test_hot_reload_ok_and_bad(reg_dir):
    reg = rl.Registry(reg_dir, check_interval=0)
    assert reg.data.sensor("kint.homerseklet").name == "Kinti hőmérséklet"

    path = reg_dir / "sensors.yaml"
    edit(path, "name: Kinti hőmérséklet", "name: Kültéri hőmérséklet")
    _touch_later(path)
    assert reg.data.sensor("kint.homerseklet").name == "Kültéri hőmérséklet"
    assert reg.last_error is None

    # hibás módosítás: a régi (jó) állapot marad, a hiba olvasható
    edit(path, 'unit: "°C"', 'unit: "C"')
    _touch_later(path)
    assert reg.data.sensor("kint.homerseklet").name == "Kültéri hőmérséklet"
    assert reg.last_error and "mértékegysége" in reg.last_error

    # javítás után újra rendben
    edit(path, 'unit: "C"', 'unit: "°C"')
    _touch_later(path)
    reg.data
    assert reg.last_error is None


def test_check_interval_throttles(reg_dir):
    reg = rl.Registry(reg_dir, check_interval=3600)
    reg.data  # az első hívás ellenőriz, utána egy óráig nem
    path = reg_dir / "sensors.yaml"
    edit(path, "name: Kinti hőmérséklet", "name: Új név")
    _touch_later(path)
    assert reg.data.sensor("kint.homerseklet").name == "Kinti hőmérséklet"
    assert reg.reload() is None  # kézi újratöltés azonnal
    assert reg.data.sensor("kint.homerseklet").name == "Új név"
