"""A gépi csatorna közös magja (TERV.md 5.2 pont) – a REST API és az MQTT-átjáró is ezt használja.

Két kérésfajta:
    query   strukturált lekérdezés: egy eszköz (get_latest, get_range, plot, …) közvetlen
            hívása, LLM nélkül – gyors és determinisztikus
    ask     természetes nyelvű kérdés: az LLM dolgozza fel, eszközökkel

Mindkettő ugyanazt a borítékot adja vissza (ok, request_id, answer_text, data,
tools_called, sources, duration_ms). Az ESP32-nek `compact` formátum: rövid kulcsok,
legfeljebb ~1 KB.

Jogosultság: a kliensnek szerepelnie kell a tools.yaml api_clients listájában, és csak
az ott engedélyezett (allow_tools) eszközöket hívhatja; a csatorna `machine`.
"""
from __future__ import annotations

import base64
import itertools
import json
import secrets
import time

import llm_chat
import tools
from sensor_tools import registry
from tools import CallContext

COMPACT_MAX = 1000
_chat_ids = itertools.count(start=-1, step=-1)   # a gépi kérdések saját (negatív) chat-azonosítója


class MachineError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def client_or_error(client_id: str, transport: str):
    reg = registry()
    if reg is None:
        raise MachineError("a registry nem tölthető be", 503)
    c = reg.api_clients.get(client_id)
    if c is None or c.transport != transport:
        raise MachineError(f"ismeretlen kliens: {client_id}", 403)
    return c


def normalize_args(args: dict) -> dict:
    """A terv példáiban használt rövid nevek (sensor, from, to) elfogadása."""
    a = dict(args or {})
    if "sensor" in a and "sensors" not in a:
        s = a.pop("sensor")
        a["sensors"] = s if isinstance(s, list) else [s]
    if "from" in a and "start" not in a:
        a["start"] = a.pop("from")
    if "to" in a and "end" not in a:
        a["end"] = a.pop("to")
    return a


def _sources(results: list[dict]) -> list[str]:
    reg = registry()
    keys = set()
    for r in results:
        res = r.get("result", {})
        for item in res.get("results", []) if isinstance(res, dict) else []:
            if isinstance(item, dict) and "sensor" in item:
                keys.add(item["sensor"])
        for k in ("sensor", "a", "b"):
            if isinstance(res, dict) and isinstance(res.get(k), str):
                keys.add(res[k])
    if reg is None:
        return []
    return sorted({reg.sensors[k].source for k in keys if k in reg.sensors})


def _files(ctx: CallContext) -> list[dict]:
    return [{"type": a.kind, "filename": a.filename, "caption": a.caption,
             "base64": base64.b64encode(a.data).decode("ascii")}
            for a in ctx.attachments if a.data]


async def query(client_id: str, tool: str, args: dict, fmt: str = "json",
                transport: str = "rest") -> tuple[dict, tuple[bytes, str, str] | None]:
    """Strukturált lekérdezés. Visszaad: (boríték, fájl) – a fájl csv/png formátumnál
    (bájtok, MIME-típus, fájlnév), különben None."""
    client_or_error(client_id, transport)
    start = time.monotonic()
    ctx = CallContext(channel="machine", client_id=client_id)
    tools.use_context(ctx)
    args = normalize_args(args)
    if fmt == "png" and tool in ("get_range", "get_latest"):
        tool = "plot"
        args = {k: v for k, v in args.items() if k in ("sensors", "start", "end")}
    if fmt == "csv" and tool == "get_range":
        tool = "export_data"
        args = {k: v for k, v in args.items() if k in ("sensors", "start", "end", "every")}
    if tool not in tools.TOOLS:
        raise MachineError(f"ismeretlen eszköz: {tool}", 404)
    result = json.loads(await tools.call(tool, args))
    ok = "error" not in result
    env = envelope(ok, None, ctx, int((time.monotonic() - start) * 1000), data=result)
    file = None
    if ok and fmt in ("csv", "png"):
        want = "photo" if fmt == "png" else "document"
        att = next((a for a in ctx.attachments if a.kind == want), None)
        if att is None:
            raise MachineError(f"ehhez az eszközhöz ({tool}) nincs {fmt} kimenet", 400)
        mime = "image/png" if fmt == "png" else "text/csv; charset=utf-8"
        file = (att.data, mime, att.filename)
    return env, file


async def ask(client_id: str, question: str, transport: str = "rest") -> dict:
    """Természetes nyelvű kérdés az LLM-nek; előzmény nélkül (minden kérdés önálló)."""
    client_or_error(client_id, transport)
    start = time.monotonic()
    chat_id = next(_chat_ids)
    ctx = CallContext(channel="machine", client_id=client_id, chat_id=chat_id)
    try:
        answer = await llm_chat.ask_llm(chat_id, question, _NullStreamer(), ctx)
    finally:
        llm_chat.history.pop(chat_id, None)
    return envelope(True, answer, ctx, int((time.monotonic() - start) * 1000))


def envelope(ok: bool, answer: str | None, ctx: CallContext, duration_ms: int,
             data: dict | None = None) -> dict:
    env = {
        "ok": ok,
        "request_id": secrets.token_hex(3),
        "answer_text": answer,
        "data": data if data is not None else [r["result"] for r in ctx.results],
        "tools_called": [r["tool"] for r in ctx.results],
        "sources": _sources(ctx.results),
        "duration_ms": duration_ms,
    }
    if data is not None and not ok:
        env["error"] = data.get("error")
    files = _files(ctx)
    if files and answer is not None:
        env["files"] = files
    return env


def compact(env: dict, request_id: str | None = None) -> dict:
    """ESP32-nek: rövid kulcsok, legfeljebb ~1 KB, kép / fájl nélkül."""
    out: dict = {"id": request_id or env.get("request_id"), "ok": 1 if env.get("ok") else 0}
    if not env.get("ok"):
        out["e"] = str(env.get("error") or "hiba")[:200]
        return out
    if env.get("answer_text") is not None:
        out["a"] = env["answer_text"][:600]
        return _fit(out)
    data = env.get("data") or {}
    results = data.get("results") if isinstance(data, dict) else None
    if isinstance(results, list) and len(results) == 1 and "value" in results[0]:
        r = results[0]
        out.update(v=r["value"], u=r.get("unit", ""), t=r.get("ts"))
        if r.get("status") == "offline":
            out["off"] = 1
        if r.get("state"):
            out["s"] = r["state"]
        return out
    if isinstance(results, list) and results and "stats" in results[0]:
        st = results[0]["stats"]
        out.update({k[:3]: v for k, v in st.items() if not k.endswith("_time")})
        out["u"] = results[0].get("unit", "")
        return _fit(out)
    out["d"] = data
    return _fit(out)


def _fit(out: dict) -> dict:
    raw = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) <= COMPACT_MAX:
        return out
    if "d" in out:
        out["d"] = raw[: COMPACT_MAX // 2]
        out["trunc"] = 1
    if "a" in out:
        out["a"] = out["a"][:300]
    return out


class _NullStreamer:
    async def update(self, text: str, final: bool = False) -> None:
        return None

