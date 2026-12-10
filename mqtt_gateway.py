"""MQTT-átjáró ESP32-höz és scriptekhez (TERV.md 5.2 pont, gépi csatorna).

Kérés:   llm/req/<kliens>   JSON
    {"id": "a1", "tool": "get_latest", "args": {"sensor": "nappali.homerseklet"}}   strukturált
    {"id": "a2", "question": "Hány fok van a nappaliban?"}                         LLM-es
    opcionális: "format": "compact" | "json" (alapból a kliens tools.yaml-beli formátuma)
Válasz:  llm/resp/<kliens>  JSON – LLM-es kérdésre előbb azonnal {"id", "status": "pending"},
         a végleges válasz később jön ugyanide.

A <kliens> a tools.yaml api_clients kulcsa (transport: mqtt). Hogy egy kliens csak a saját
topicjait érje el, azt a Mosquitto ACL-je biztosítja (deploy/mosquitto/acl).

Indítás:
    önállóan:          python mqtt_gateway.py
    a bottal együtt:   MQTT_GATEWAY_ENABLED=true a .env-ben
Az MQTT-kapcsolat a registry mqtt forrásából jön (sources.yaml); több forrásnál a
GATEWAY_MQTT_SOURCE választja ki.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys

import aiomqtt

import llm_chat  # noqa: F401 – a .env betöltése
import machine
import mqtt_util
from registry_loader import MqttSource
from sensor_tools import registry

log = logging.getLogger("bot")

REQ_PREFIX = "llm/req/"
RESP_PREFIX = "llm/resp/"
MAX_PAYLOAD = 4096
RECONNECT_S = 10


def source() -> MqttSource:
    reg = registry()
    if reg is None:
        raise RuntimeError("a registry nem tölthető be")
    name = os.getenv("GATEWAY_MQTT_SOURCE")
    srcs = {k: s for k, s in reg.sources.items() if isinstance(s, MqttSource)}
    if name:
        if name not in srcs:
            raise RuntimeError(f"nincs ilyen mqtt forrás: {name}")
        return srcs[name]
    if len(srcs) != 1:
        raise RuntimeError("pontosan egy mqtt forrás kell a sources.yaml-ben (vagy GATEWAY_MQTT_SOURCE)")
    return next(iter(srcs.values()))


async def handle(client_id: str, payload: bytes, publish) -> None:
    """Egy kérés feldolgozása; a válasz(ok) a `publish(dict)`-tel mennek ki."""
    try:
        req = json.loads(payload.decode("utf-8"))
        if not isinstance(req, dict):
            raise ValueError
    except ValueError:
        await publish({"ok": 0, "e": "érvénytelen JSON"})
        return
    rid = str(req.get("id", ""))[:32] or None
    reg = registry()
    client = reg.api_clients.get(client_id) if reg else None
    if client is None or client.transport != "mqtt":
        log.warning("MQTT: ismeretlen kliens: %s", client_id)
        await publish({"id": rid, "ok": 0, "e": "ismeretlen kliens"})
        return
    fmt = req.get("format") or client.format
    try:
        if "question" in req:
            await publish({"id": rid, "status": "pending"})
            env = await machine.ask(client_id, str(req["question"])[:2000], transport="mqtt")
        elif "tool" in req:
            env, _ = await machine.query(client_id, str(req["tool"]), req.get("args") or {},
                                         "json", transport="mqtt")
        else:
            await publish({"id": rid, "ok": 0, "e": "tool vagy question kell"})
            return
    except machine.MachineError as e:
        await publish({"id": rid, "ok": 0, "e": str(e)})
        return
    except Exception as e:  # noqa: BLE001
        log.exception("MQTT-kérés hiba (%s)", client_id)
        await publish({"id": rid, "ok": 0, "e": f"{type(e).__name__}"})
        return
    if fmt == "compact":
        await publish(machine.compact(env, rid))
    else:
        env.pop("files", None)              # képet / fájlt MQTT-n nem küldünk
        env["id"] = rid
        await publish(env)


async def serve() -> None:
    """Futtatás újracsatlakozással; a kérdéseket sorban dolgozza fel."""
    while True:
        try:
            src = source()
            async with mqtt_util.client(src, identifier="local_llm_gateway") as c:
                await c.subscribe(REQ_PREFIX + "+", qos=1)
                log.info("MQTT-átjáró: feliratkozva: %s+", REQ_PREFIX)
                async for msg in c.messages:
                    topic = str(msg.topic)
                    client_id = topic[len(REQ_PREFIX):]
                    if not client_id or "/" in client_id or len(msg.payload) > MAX_PAYLOAD:
                        continue

                    async def publish(obj, _cid=client_id):
                        await c.publish(RESP_PREFIX + _cid, json.dumps(
                            obj, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"),
                            qos=1)

                    # külön feladat, hogy egy hosszú LLM-válasz alatt is fogadjon kérést
                    asyncio.create_task(handle(client_id, bytes(msg.payload), publish))
        except (aiomqtt.MqttError, OSError) as e:
            log.warning("MQTT-átjáró: kapcsolat megszakadt (%s), újra %d s múlva", e, RECONNECT_S)
        except RuntimeError as e:
            log.error("MQTT-átjáró: %s – újrapróbálás %d s múlva", e, RECONNECT_S * 6)
            await asyncio.sleep(RECONNECT_S * 5)
        await asyncio.sleep(RECONNECT_S)


def main() -> int:
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # aiomqtt Windowson

    async def run():
        try:
            await serve()
        finally:
            await llm_chat.aclose()

    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
