"""Riasztások (TERV.md 5.1 és 12. pont, 6. fázis): a kód figyeli, nem az LLM.

ALERT_INTERVAL másodpercenként (alapból 300) minden olyan szenzort megnéz, amelynek a
registryben küszöbe (thresholds) vagy várható adatgyakorisága (availability) van:
    above    az érték a warn_above felett
    below    az érték a warn_below alatt
    offline  régebbi az utolsó adat, mint az expected_interval háromszorosa
Egy állapotváltozásról egyszer szól (kezdetkor és megszűnéskor); az állapot az
SQLite-ban van, így újraindulás után sem ismétli meg a régi riasztásokat.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime
from typing import Awaitable, Callable

import db
from influx_reader import InfluxError
from sensor_tools import _influx_source, _round, fmt_age, reader, registry, tz_of

log = logging.getLogger("bot")

INTERVAL = float(os.getenv("ALERT_INTERVAL", "300"))
OFFLINE_FACTOR = 3


async def check_once() -> list[str]:
    """Egy ellenőrzési kör; a kiküldendő üzenetek listája."""
    reg = registry()
    if reg is None:
        return []
    messages: list[str] = []
    for key, s in reg.sensors.items():
        th, av = s.thresholds, s.availability
        if not (th and (th.warn_above is not None or th.warn_below is not None)) and not av:
            continue
        tz = tz_of(_influx_source(reg, s).timezone)
        now = datetime.now(tz)
        try:
            p = await reader(reg, s).latest(s)
        except InfluxError as e:
            log.warning("riasztás-ellenőrzés: %s: %s", key, e)
            continue
        active: dict[str, tuple[float | None, str]] = {}
        if av and (p is None or now - p.time > av.expected_interval * OFFLINE_FACTOR):
            age = fmt_age(now - p.time) if p else "30 napja nincs adat"
            active["offline"] = (None, f"📴 {s.name}: nem érkezik adat (utoljára {age})")
        fresh = p is not None and "offline" not in active
        if fresh and th and th.warn_above is not None and p.value > th.warn_above:
            active["above"] = (p.value, f"⚠️ {s.name}: {_round(p.value)} {s.unit} – "
                                        f"{th.warn_above} {s.unit} felett" + (f" ({th.note})" if th.note else ""))
        if fresh and th and th.warn_below is not None and p.value < th.warn_below:
            active["below"] = (p.value, f"⚠️ {s.name}: {_round(p.value)} {s.unit} – "
                                        f"{th.warn_below} {s.unit} alatt" + (f" ({th.note})" if th.note else ""))
        known = {r["kind"] for r in db.query("SELECT kind FROM alerts WHERE sensor = ?", (key,))}
        for kind, (value, msg) in active.items():
            if kind not in known:
                db.execute("INSERT OR REPLACE INTO alerts (sensor, kind, since, value) VALUES (?,?,?,?)",
                           (key, kind, time.time(), value))
                messages.append(msg)
        for kind in known - set(active):
            db.execute("DELETE FROM alerts WHERE sensor = ? AND kind = ?", (key, kind))
            if kind == "offline":
                messages.append(f"✅ {s.name}: újra érkezik adat")
            elif p is not None:
                messages.append(f"✅ {s.name}: ismét rendben ({_round(p.value)} {s.unit})")
    return messages


async def alert_loop(send: Callable[[str], Awaitable[None]]) -> None:
    while True:
        try:
            for msg in await check_once():
                log.info("riasztás: %s", msg)
                await send(msg)
        except Exception:  # noqa: BLE001 – a ciklus ne álljon le
            log.exception("riasztás-ellenőrzési hiba")
        await asyncio.sleep(INTERVAL)
