"""Közös SQLite-adatbázis (TERV.md 7.1, 8., 10. pont).

Amit tárol:
    pending        jóváhagyásra váró vezérlési kérések (60 s-ig érvényesek)
    timers         időzített visszaállítások (max_duration) – újraindulás után is megmaradnak
    audit          minden vezérlési esemény: ki, mit, mikor, milyen csatornán, eredmény
    requests       minden kérdés: csatorna, kérdező, hívott eszközök, időtartam
    alerts         a riasztások állapota (hogy egy küszöbátlépésről csak egyszer szóljon)
    daily_summary  éjszakai elemzés: napi átlag / min / max szenzoronként
    anomalies      éjszakai elemzés: szokatlan értékek, kiesések
    relation_suggestions  éjszakai elemzés: erős, még nem ismert összefüggések

Helye: DB_PATH (.env), alapból data/local_llm.db. Több folyamat (Telegram-bot, REST API)
is használhatja egyszerre – az SQLite WAL módban ezt jól kezeli.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending (
    id TEXT PRIMARY KEY, created REAL NOT NULL, expires REAL NOT NULL,
    actuator TEXT NOT NULL, action TEXT NOT NULL, params TEXT NOT NULL,
    channel TEXT NOT NULL, user_id INTEGER, user_name TEXT, client_id TEXT,
    chat_id INTEGER, status TEXT NOT NULL DEFAULT 'pending'
);
CREATE TABLE IF NOT EXISTS timers (
    id INTEGER PRIMARY KEY AUTOINCREMENT, actuator TEXT NOT NULL, action TEXT NOT NULL,
    due REAL NOT NULL, created REAL NOT NULL, reason TEXT
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, channel TEXT, user_id INTEGER,
    user_name TEXT, client_id TEXT, actuator TEXT, action TEXT, params TEXT,
    status TEXT NOT NULL, detail TEXT
);
CREATE INDEX IF NOT EXISTS audit_actuator_ts ON audit (actuator, ts);
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, channel TEXT, who TEXT,
    question TEXT, tools TEXT, duration_ms INTEGER, answer TEXT
);
CREATE TABLE IF NOT EXISTS alerts (
    sensor TEXT NOT NULL, kind TEXT NOT NULL, since REAL NOT NULL, value REAL,
    PRIMARY KEY (sensor, kind)
);
CREATE TABLE IF NOT EXISTS daily_summary (
    day TEXT NOT NULL, sensor TEXT NOT NULL, mean REAL, min REAL, max REAL,
    min_time TEXT, max_time TEXT, count INTEGER,
    PRIMARY KEY (day, sensor)
);
CREATE TABLE IF NOT EXISTS anomalies (
    day TEXT NOT NULL, sensor TEXT NOT NULL, kind TEXT NOT NULL, time TEXT,
    value REAL, detail TEXT
);
CREATE INDEX IF NOT EXISTS anomalies_day ON anomalies (day);
CREATE TABLE IF NOT EXISTS relation_suggestions (
    a TEXT NOT NULL, b TEXT NOT NULL, r REAL NOT NULL, lag_s INTEGER NOT NULL,
    day TEXT NOT NULL, PRIMARY KEY (a, b)
);
"""

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None
_conn_path: str | None = None


def path() -> Path:
    return Path(os.getenv("DB_PATH") or Path(__file__).with_name("data") / "local_llm.db")


def conn() -> sqlite3.Connection:
    """A (folyamatonként egyetlen) kapcsolat; az első híváskor létrehozza a táblákat."""
    global _conn, _conn_path
    p = str(path())
    if _conn is None or _conn_path != p:       # a tesztek DB_PATH-ot cserélhetnek
        Path(p).parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(p, check_same_thread=False, timeout=10)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(_SCHEMA)
        _conn, _conn_path = c, p
    return _conn


def execute(sql: str, args: tuple = ()) -> sqlite3.Cursor:
    with _lock:
        c = conn()
        cur = c.execute(sql, args)
        c.commit()
        return cur


def query(sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    with _lock:
        return conn().execute(sql, args).fetchall()


def close() -> None:
    global _conn, _conn_path
    with _lock:
        if _conn is not None:
            _conn.close()
        _conn, _conn_path = None, None


# --- kényelmi függvények ------------------------------------------------------
def audit(status: str, *, actuator: str | None = None, action: str | None = None,
          params: dict | None = None, channel: str | None = None, user_id: int | None = None,
          user_name: str | None = None, client_id: str | None = None, detail: str = "") -> None:
    execute("INSERT INTO audit (ts, channel, user_id, user_name, client_id, actuator, action,"
            " params, status, detail) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (time.time(), channel, user_id, user_name, client_id, actuator, action,
             json.dumps(params or {}, ensure_ascii=False), status, detail))


def log_request(channel: str, who: str, question: str, tools: list[str],
                duration_ms: int, answer: str) -> None:
    execute("INSERT INTO requests (ts, channel, who, question, tools, duration_ms, answer)"
            " VALUES (?,?,?,?,?,?,?)",
            (time.time(), channel, who, question, ",".join(tools), duration_ms, answer[:2000]))
