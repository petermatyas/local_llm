"""Tesztek a 2–7. fázis részeihez: registry-bővítés, vezérlés, analitika, dokumentáció,
előszűrés, gépi csatorna, riasztások, grafikon. InfluxDB, MQTT-bróker és LLM nem kell
hozzájuk – a külső hívásokat a tesztek helyettesítik.
"""
import asyncio
import json
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import llm_chat  # noqa: E402  (a .env betöltése és az eszközök regisztrálása)
import analytics  # noqa: E402
import alerts  # noqa: E402
import control  # noqa: E402
import db  # noqa: E402
import docs  # noqa: E402
import machine  # noqa: E402
import mqtt_gateway  # noqa: E402
import plot  # noqa: E402
import registry_loader as rl  # noqa: E402
import sensor_tools as st  # noqa: E402
import tools  # noqa: E402
from influx_reader import Point  # noqa: E402
from tools import CallContext  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "registry"
TZ = st.tz_of("Europe/Budapest")


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Teszt-registry (másolat) és üres adatbázis; a registry-singleton alaphelyzetben."""
    reg_dir = tmp_path / "registry"
    shutil.copytree(FIXTURE, reg_dir)
    monkeypatch.setenv("REGISTRY_DIR", str(reg_dir))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("INFLUX_TOKEN", "x")
    monkeypatch.setattr(st, "_registry", None)
    monkeypatch.setattr(st, "_registry_failed", False)
    db.close()
    tools.use_context(CallContext(channel="human", user_id=111, user_name="Admin", role="admin"))
    yield reg_dir
    db.close()


# --- registry ------------------------------------------------------------------------
def test_fixture_extras_load(env):
    reg = st.registry()
    assert set(reg.actuators) == {"bojler", "nappali_futes_cel", "kerti_locsolo"}
    assert set(reg.actuators["bojler"].actions) == {"on", "off"}   # YAML on/off nem bool
    assert reg.relations[0].sensor_keys == ["kint.homerseklet", "nappali.homerseklet",
                                            "haloszoba.homerseklet"]
    assert reg.telegram_user(111).role == "admin"
    assert reg.api_clients["esp32_eloszoba"].format == "compact"
    assert reg.find_actuator("vízmelegítő") == "bojler"
    assert reg.actuators["bojler"].rate() == (6, timedelta(hours=1))
    assert reg.actuators["kerti_locsolo"].quiet() == (22 * 60, 6 * 60)


@pytest.mark.parametrize("old,new,msg", [
    ('payload: \'{"current_heating_setpoint": {value}}\'', 'payload: \'{"x": {ertek}}\'',
     "nincs a params között"),
    ("        max_duration: 30m\n        revert: close\n", "        max_duration: 30m\n",
     "revert"),
    ("state_sensor: haz.teljesitmeny", "state_sensor: haz.nincs_ilyen", "ismeretlen state_sensor"),
    ("machine_clients: [esp32_eloszoba]", "machine_clients: [ismeretlen]", "ismeretlen kliens"),
    ("rate_limit: 6/h\n\n  nappali", "rate_limit: sokszor\n\n  nappali", "rate_limit"),
    ("min: 16, max: 24", "min: 24, max: 16", "nagyobb a max"),
])
def test_actuator_errors(env, old, new, msg):
    f = env / "actuators.yaml"
    text = f.read_text(encoding="utf-8")
    assert old in text
    f.write_text(text.replace(old, new, 1), encoding="utf-8")
    with pytest.raises(rl.RegistryError, match=msg):
        rl.load(env)


def test_relation_unknown_sensor(env):
    f = env / "relations.yaml"
    f.write_text(f.read_text(encoding="utf-8").replace("cause: kint.homerseklet", "cause: kint.x"),
                 encoding="utf-8")
    with pytest.raises(rl.RegistryError, match="ismeretlen szenzor: kint.x"):
        rl.load(env)


def test_optional_files_missing(env):
    for f in ("relations.yaml", "actuators.yaml", "tools.yaml"):
        (env / f).unlink()
    reg = rl.load(env)
    assert reg.actuators == {} and reg.relations == [] and reg.api_clients == {}


# --- vezérlés: ellenőrzés --------------------------------------------------------------
def _act(key, action):
    reg = st.registry()
    return reg.actuators[key].actions[action]


def test_params_range_and_step(env):
    a = _act("nappali_futes_cel", "set_temperature")
    assert control.validate_params(a, None, 21.5) == {"value": 21.5}
    assert control.validate_params(a, {"value": "22,0"}) == {"value": 22.0}
    with pytest.raises(control.ControlError, match="tartományon kívül"):
        control.validate_params(a, None, 35)          # nem kerekít, elutasít
    with pytest.raises(control.ControlError, match="lépésekben"):
        control.validate_params(a, None, 21.3)
    with pytest.raises(control.ControlError, match="hiányzik"):
        control.validate_params(a, None, None)
    with pytest.raises(control.ControlError, match="ismeretlen paraméter"):
        control.validate_params(a, {"value": 20, "x": 1})
    with pytest.raises(control.ControlError, match="szám"):
        control.validate_params(a, None, "meleg")


def test_fill_keeps_json_braces():
    assert control._fill('{"current_heating_setpoint": {value}}', {"value": 21.5}) == \
        '{"current_heating_setpoint": 21.5}'
    assert control._fill("/rpc/Switch.Set?id=0&on=true", {}) == "/rpc/Switch.Set?id=0&on=true"
    assert control._fill("x/{a}/{b}", {"a": 1.0, "b": 2.5}) == "x/1/2.5"


def test_resolve_aliases(env):
    reg = st.registry()
    assert control.resolve(reg, "bojler", "ki")[2] == "off"
    assert control.resolve(reg, "Villanybojler", "bekapcsolás")[2] == "on"
    with pytest.raises(control.ControlError, match="ismeretlen vagy nem vezérelhető"):
        control.resolve(reg, "kazán", "ki")
    with pytest.raises(control.ControlError, match="nincs ilyen művelete"):
        control.resolve(reg, "bojler", "felrobban")


def test_permissions(env):
    machine_ctx = CallContext(channel="machine", client_id="esp32_eloszoba")
    with pytest.raises(control.ControlError, match="csatornán"):
        control.validate("bojler", "off", ctx=machine_ctx)          # bojler: csak human
    v = control.validate("nappali_futes_cel", "set_temperature", value=20, ctx=machine_ctx)
    assert v.params == {"value": 20.0}
    scripts = CallContext(channel="machine", client_id="python_scriptek")
    with pytest.raises(control.ControlError, match="nem vezérelhet"):
        control.validate("nappali_futes_cel", "set_temperature", value=20, ctx=scripts)


def test_quiet_hours(env):
    act = st.registry().actuators["kerti_locsolo"]
    control.check_quiet(act, datetime(2026, 12, 10, 12, 0, tzinfo=TZ))
    for h in (23, 2):
        with pytest.raises(control.ControlError, match="csendes"):
            control.check_quiet(act, datetime(2026, 12, 10, h, 0, tzinfo=TZ))


def test_rate_limit(env):
    act = st.registry().actuators["bojler"]
    for _ in range(6):
        db.audit("executed", actuator="bojler", action="on", channel="human")
    db.audit("executed", actuator="bojler", action="off", channel="system")   # nem számít
    with pytest.raises(control.ControlError, match="túl sokszor"):
        control.check_rate("bojler", act)
    control.check_rate("bojler", act, now=time.time() + 3700)    # egy óra múlva már mehet


# --- vezérlés: kérés, jóváhagyás, időzítő -----------------------------------------------------
@pytest.fixture
def sent(monkeypatch):
    calls = []

    async def fake_send(reg, act, a, params):
        calls.append((act.name, a.payload or a.request.path, params))
        return "ok"

    async def no_verify(reg, act, a):
        return ""

    monkeypatch.setattr(control, "_send", fake_send)
    monkeypatch.setattr(control, "_verify", no_verify)
    return calls


def test_request_confirm_flow(env, sent):
    async def run():
        ctx = CallContext(channel="human", user_id=111, user_name="Admin", role="admin", chat_id=1)
        tools.use_context(ctx)
        res = json.loads(await tools.call("device_control", {"actuator": "bojler", "action": "ki"}))
        assert res["status"] == "megerősítésre vár" and not sent
        att = ctx.attachments[0]
        assert att.kind == "confirmation" and "kikapcsolás" in att.meta["text"]
        pid = att.meta["id"]
        assert "csak az" in await control.confirm(pid, 222, True)      # más nem hagyhatja jóvá
        msg = await control.confirm(pid, 111, True)
        assert msg.startswith("✅") and sent[0][0] == "Villanybojler"
        assert "már jóvá" in await control.confirm(pid, 111, True)    # kétszer nem
        statuses = [r["status"] for r in db.query("SELECT status FROM audit ORDER BY id")]
        assert statuses == ["pending", "executed"]
    asyncio.run(run())


def test_request_denied_and_expired(env, sent):
    async def run():
        ctx = CallContext(channel="human", user_id=111, role="admin")
        res = await control.request("bojler", "on", ctx=ctx)
        assert "❌" in await control.confirm(res["request_id"], 111, False)
        res = await control.request("bojler", "on", ctx=ctx)
        db.execute("UPDATE pending SET expires = 0 WHERE id = ?", (res["request_id"],))
        assert "lejárt" in await control.confirm(res["request_id"], 111, True)
        assert not sent
    asyncio.run(run())


def test_llm_rejection_out_of_range(env, sent):
    async def run():
        tools.use_context(CallContext(channel="human", user_id=111, role="admin"))
        res = json.loads(await tools.call("device_control", {
            "actuator": "nappali termosztát", "action": "set_temperature", "value": 35}))
        assert res["status"] == "elutasítva" and "tartományon kívül" in res["error"]
        assert db.query("SELECT status FROM audit")[0]["status"] == "rejected"
    asyncio.run(run())


def test_machine_client_executes_immediately(env, sent):
    async def run():
        ctx = CallContext(channel="machine", client_id="esp32_eloszoba")
        res = await control.request("nappali_futes_cel", "set_temperature", value=21, ctx=ctx)
        assert res["status"] == "végrehajtva"
        assert sent == [("Nappali fűtés célhőmérséklet", '{"current_heating_setpoint": {value}}',
                         {"value": 21.0})]
    asyncio.run(run())


def test_max_duration_timer_and_stop_all(env, sent, monkeypatch):
    monkeypatch.setattr(control, "check_quiet", lambda act, now=None: None)

    async def run():
        ctx = CallContext(channel="human", user_id=111, role="admin")
        res = await control.request("locsoló", "nyit", ctx=ctx)
        msg = await control.confirm(res["request_id"], 111, True)
        assert "automatikusan visszaállítom" in msg
        assert len(db.query("SELECT * FROM timers")) == 1
        assert await control.run_due_timers() == []          # még nem járt le
        done = await control.stop_all()
        assert len(done) == 1 and [c[1] for c in sent] == ["ON", "OFF"]
        assert db.query("SELECT * FROM timers") == []
    asyncio.run(run())


def test_manual_revert_clears_timer(env, sent, monkeypatch):
    monkeypatch.setattr(control, "check_quiet", lambda act, now=None: None)

    async def run():
        ctx = CallContext(channel="human", user_id=111, role="admin")
        for action in ("open", "close"):
            res = await control.request("kerti_locsolo", action, ctx=ctx)
            await control.confirm(res["request_id"], 111, True)
        assert db.query("SELECT * FROM timers") == []
    asyncio.run(run())


# --- jogosultság (tools.yaml) ---------------------------------------------------------------
def test_tool_policy(env):
    tools.use_context(CallContext(channel="machine", client_id="python_scriptek"))
    assert tools.policy_error("correlate") is not None              # csak human csatorna
    assert tools.policy_error("get_latest") is None
    assert tools.policy_error("device_control") is not None         # nincs az allow_tools-ban
    assert "device_control" not in tools.names()
    tools.use_context(CallContext(channel="human"))
    assert "correlate" in tools.names()


# --- előszűrés, előzmények ---------------------------------------------------------------------
def test_prefilter(env):
    assert st.prefilter("Hány fok van a nappaliban?", limit=3)[0] == "nappali.homerseklet"
    assert st.prefilter("mennyit fogyasztott a ház tegnap", limit=3) == ["haz.teljesitmeny", "haz.energia"]
    assert st.prefilter("nyitva van az ablak?", limit=3) == ["nappali.ablak"]
    assert st.prefilter("bármi", limit=50) is None                 # kevés szenzor: mind mehet
    assert "3 órás késéssel" in st.relations_text(["kint.homerseklet"])


def test_find_sensors(env):
    res = asyncio.run(st.find_sensors(query="pára"))
    assert {x["sensor"] for x in res["sensors"]} == {"nappali.paratartalom", "furdo.paratartalom"}
    res = asyncio.run(st.find_sensors(location="hálóban"))
    assert {x["sensor"] for x in res["sensors"]} == {"haloszoba.homerseklet", "haloszoba.co2"}


def test_history_trimming_and_valid_call(env):
    cid = 987654
    llm_chat.history[cid].extend([
        {"role": "tool", "content": "árva eszközválasz"},
        {"role": "assistant", "content": "árva válasz"},
        {"role": "user", "content": "kérdés"},
        {"role": "assistant", "content": "válasz"},
    ])
    assert [m["role"] for m in llm_chat._history_messages(cid)] == ["user", "assistant"]
    llm_chat.history.pop(cid)
    assert "nincs ilyen eszköz" in llm_chat._valid_call({"function": {"name": "get_lates"}})
    assert "hiányzik" in llm_chat._valid_call({"function": {"name": "get_latest", "arguments": {}}})
    assert llm_chat._valid_call({"function": {"name": "get_latest",
                                              "arguments": {"sensors": ["nappali.homerseklet"]}}}) is None


def test_system_prompt_has_date(env):
    ctx = CallContext(sensor_keys=["kint.homerseklet"])
    p = llm_chat.system_prompt(ctx)
    assert tools._now().strftime("%Y-%m-%d") in p and "késéssel" in p


# --- analitika -----------------------------------------------------------------------------
def _series(values, start=datetime(2026, 12, 1, tzinfo=timezone.utc), step=timedelta(hours=1)):
    return {start + i * step: float(v) for i, v in enumerate(values)}


def test_correlation_finds_lag():
    rng = np.random.default_rng(1)
    x = np.cumsum(rng.normal(size=200))
    a = _series(x)
    b = _series(np.concatenate([np.zeros(3), x[:-3]]) * 2 + 5)     # b 3 órával késve követi a-t
    c = analytics.correlation(a, b, timedelta(hours=1), timedelta(hours=6))
    assert c.best_lag == timedelta(hours=3) and c.r_best > 0.99
    assert "3h késéssel követi" in analytics.lag_text(c.best_lag, "A", "B")
    assert analytics.strength_text(-0.8).startswith("erős negatív")
    assert analytics.strength_text(0.1) == "nincs érdemi összefüggés"


def test_spearman_ties():
    x = np.array([1, 2, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11], dtype=float)
    assert analytics.spearman(x, x ** 3) == pytest.approx(1.0)


@pytest.mark.parametrize("text,start,end", [
    ("tegnap", datetime(2026, 12, 9, tzinfo=TZ), datetime(2026, 12, 10, tzinfo=TZ)),
    ("this_week", datetime(2026, 12, 7, tzinfo=TZ), datetime(2026, 12, 10, 14, 0, tzinfo=TZ)),
    ("múlt hét", datetime(2026, 11, 30, tzinfo=TZ), datetime(2026, 12, 7, tzinfo=TZ)),
    ("last_month", datetime(2026, 11, 1, tzinfo=TZ), datetime(2026, 12, 1, tzinfo=TZ)),
    ("2026-11", datetime(2026, 11, 1, tzinfo=TZ), datetime(2026, 12, 1, tzinfo=TZ)),
    ("2026-12-01..2026-12-03", datetime(2026, 12, 1, tzinfo=TZ), datetime(2026, 12, 4, tzinfo=TZ)),
    ("tavaly", datetime(2025, 1, 1, tzinfo=TZ), datetime(2026, 1, 1, tzinfo=TZ)),
])
def test_parse_period(text, start, end):
    now = datetime(2026, 12, 10, 14, 0, tzinfo=TZ)      # csütörtök
    s, e, _ = analytics.parse_period(text, now)
    assert (s, e) == (start, end)


def test_find_anomalies(env):
    s = st.registry().sensors["haloszoba.co2"]          # warn_above a teszt-registryben
    t0 = datetime(2026, 12, 9, tzinfo=TZ)
    step = timedelta(minutes=10)
    pts = [Point(t0 + i * step, 600.0 + (i % 5)) for i in range(60)]
    pts[30] = Point(pts[30].time, 2500.0)                # kiugró érték + küszöbátlépés
    del pts[40:52]                                        # két órás kiesés
    out = analytics.find_anomalies(s, pts, step, t0 + timedelta(days=1), t0, t0 + 60 * step, limit=10)
    kinds = {a["kind"] for a in out}
    assert "adatkiesés" in kinds and "kiugró érték" in kinds
    assert any("felett" in k for k in kinds)


# --- dokumentáció ------------------------------------------------------------------------------
def test_search_docs(env):
    d = env / "docs"
    d.mkdir()
    (d / "shelly.md").write_text("# Bojler Shelly\nA bojler Shelly Pro 1PM, IP-címe 192.168.1.40.\n"
                                 "A relé kikapcsolása: /rpc/Switch.Set?id=0&on=false\n\n"
                                 "# Router\nA router jelszava a fiókban van.", encoding="utf-8")
    res = asyncio.run(docs.search_docs("Milyen IP-címen érem el a bojler Shellyjét?"))
    assert res["results"][0]["section"] == "Bojler Shelly"
    assert "192.168.1.40" in res["results"][0]["text"]
    assert asyncio.run(docs.search_docs("pizza"))["results"] == []


# --- gépi csatorna -----------------------------------------------------------------------------
LATEST = {"results": [{"sensor": "nappali.homerseklet", "name": "Nappali hőmérséklet", "value": 21.4,
                       "unit": "°C", "time": "ma 10:00", "ts": 1796900000, "status": "online"}]}


@pytest.fixture
def fake_latest(monkeypatch):
    async def fake(sensors=None):
        return LATEST
    monkeypatch.setitem(tools.TOOLS, "get_latest",
                        tools.TOOLS["get_latest"].__class__(**{**tools.TOOLS["get_latest"].__dict__,
                                                              "func": fake, "available": None}))


def test_machine_query_and_compact(env, fake_latest):
    env_, file = asyncio.run(machine.query("python_scriptek", "get_latest",
                                           {"sensor": "nappali.homerseklet"}))
    assert env_["ok"] and file is None and env_["tools_called"] == ["get_latest"]
    assert env_["sources"] == ["influx_haz"]
    c = machine.compact(env_, "a1")
    assert c == {"id": "a1", "ok": 1, "v": 21.4, "u": "°C", "t": 1796900000}
    with pytest.raises(machine.MachineError):
        asyncio.run(machine.query("ismeretlen", "get_latest", {}))
    denied, _ = asyncio.run(machine.query("python_scriptek", "correlate", {"a": "x", "b": "y"}))
    assert not denied["ok"] and "nem" in denied["error"]


def test_rest_api(env, fake_latest, monkeypatch):
    from fastapi.testclient import TestClient
    import api_server
    monkeypatch.setenv("API_KEY_SCRIPTS", "titkos-kulcs")
    c = TestClient(api_server.app)
    assert c.get("/v1/health").json() == {"ok": True}
    assert c.post("/v1/query", json={"tool": "get_latest", "args": {}}).status_code == 401
    assert c.post("/v1/query", json={"tool": "get_latest"},
                  headers={"X-API-Key": "rossz"}).status_code == 401
    r = c.post("/v1/query", json={"tool": "get_latest", "args": {"sensor": "nappali.homerseklet"}},
               headers={"X-API-Key": "titkos-kulcs"})
    assert r.status_code == 200 and r.json()["data"] == LATEST
    r = c.post("/v1/query", json={"tool": "get_latest", "format": "compact"},
               headers={"X-API-Key": "titkos-kulcs"})
    assert r.json()["v"] == 21.4


def test_mqtt_gateway_handle(env, fake_latest):
    out = []

    async def publish(obj):
        out.append(obj)

    async def run():
        await mqtt_gateway.handle("esp32_eloszoba", b'{"id":"x1","tool":"get_latest",'
                                                    b'"args":{"sensor":"nappali.homerseklet"}}', publish)
        await mqtt_gateway.handle("esp32_eloszoba", b"nem json", publish)
        await mqtt_gateway.handle("idegen", b'{"id":"x2","tool":"get_latest"}', publish)
    asyncio.run(run())
    assert out[0] == {"id": "x1", "ok": 1, "v": 21.4, "u": "°C", "t": 1796900000}
    assert out[1]["ok"] == 0 and out[2] == {"id": "x2", "ok": 0, "e": "ismeretlen kliens"}


# --- riasztások ---------------------------------------------------------------------------------
def test_alerts_once_per_state(env, monkeypatch):
    now = datetime.now(TZ)
    values = {"haloszoba.co2": 1800.0}

    class FakeReader:
        def __init__(self, sensor):
            self.sensor = sensor

        async def latest(self, s):
            key = next(k for k, x in st.registry().sensors.items() if x is s)
            v = values.get(key, 20.0)
            return Point(now, v) if v is not None else None

    monkeypatch.setattr(alerts, "reader", lambda reg, s: FakeReader(s))
    first = asyncio.run(alerts.check_once())
    assert any("CO2" in m or "co2" in m.casefold() for m in first)
    assert asyncio.run(alerts.check_once()) == []         # ugyanarról nem szól újra
    values["haloszoba.co2"] = 700.0
    assert any(m.startswith("✅") for m in asyncio.run(alerts.check_once()))


# --- grafikon -----------------------------------------------------------------------------------
def test_plot_render_png():
    t0 = datetime(2026, 12, 9, tzinfo=TZ)
    times = [t0 + timedelta(hours=i) for i in range(24)]
    png = plot.render([plot.Series("Nappali", "°C", times, [20 + i / 10 for i in range(24)]),
                       plot.Series("Pára", "%", times, [50 - i / 5 for i in range(24)])],
                      "teszt", TZ, t0, t0 + timedelta(days=1))
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 5000
    with pytest.raises(ValueError, match="két mértékegység"):
        plot.render([plot.Series(str(u), u, times, [1] * 24) for u in ("a", "b", "c")],
                    "x", TZ, t0, t0 + timedelta(days=1))
