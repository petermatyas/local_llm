"""MQTT-segéd: kapcsolódás a registry mqtt forrása alapján (sources.yaml, type: mqtt).

Az URL alakja: mqtt://host:1883 vagy mqtts://host:8883 (TLS). A felhasználónév és a
jelszó a forrás username_env / password_env környezeti változóiból jön.
"""
from __future__ import annotations

import os
import ssl
from urllib.parse import urlparse

import aiomqtt

from registry_loader import MqttSource


def connection(source: MqttSource) -> dict:
    u = urlparse(source.url)
    if u.scheme not in ("mqtt", "mqtts", "tcp"):
        raise ValueError(f"az MQTT URL mqtt:// vagy mqtts:// legyen: {source.url}")
    tls = u.scheme == "mqtts"
    return {
        "hostname": u.hostname or "localhost",
        "port": u.port or (8883 if tls else 1883),
        "username": os.getenv(source.username_env) if source.username_env else None,
        "password": os.getenv(source.password_env) if source.password_env else None,
        "tls_context": ssl.create_default_context() if tls else None,
    }


def client(source: MqttSource, identifier: str | None = None, **kw) -> aiomqtt.Client:
    return aiomqtt.Client(**connection(source), identifier=identifier, timeout=10, **kw)


async def publish(source: MqttSource, topic: str, payload: str, qos: int = 1,
                  retain: bool = False) -> None:
    async with client(source) as c:
        await c.publish(topic, payload.encode("utf-8"), qos=qos, retain=retain)
