"""REST API Python-scriptekhez (TERV.md 5.2 pont, gépi csatorna).

Végpontok (mindegyikhez `X-API-Key` fejléc kell; a kulcsot a tools.yaml api_clients
bejegyzésének key_env változója adja meg a .env-ben):
    GET  /v1/health    állapot (kulcs nélkül is)
    POST /v1/query     strukturált lekérdezés LLM nélkül: {"tool", "args", "format": json|csv|png}
    POST /v1/ask       természetes nyelvű kérdés: {"question"}

Indítás:
    önállóan:          python api_server.py
    a bottal együtt:   API_ENABLED=true a .env-ben (ajánlott: így közös a modell sora)
Beállítások: API_HOST (alapból 127.0.0.1 – a helyi hálózatról: 0.0.0.0), API_PORT (8080).
A végpontokat csak helyi hálózaton vagy VPN-en tedd elérhetővé, a routeren ne nyisd ki.
"""
from __future__ import annotations

import logging
import os
import secrets
import sys
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

import llm_chat  # noqa: F401 – a .env betöltése
import machine
from sensor_tools import registry

log = logging.getLogger("bot")

app = FastAPI(title="local_llm – gépi csatorna", version="1",
              docs_url=None, redoc_url=None, openapi_url=None)


class QueryRequest(BaseModel):
    tool: str
    args: dict = Field(default_factory=dict)
    format: Literal["json", "csv", "png", "compact"] = "json"


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    response_schema: str = "default"
    format: Literal["json", "compact"] = "json"


def client_id(x_api_key: str | None = Header(default=None)) -> str:
    """Az API-kulcshoz tartozó kliens neve (időzítéses támadás ellen konstans idejű összevetés)."""
    reg = registry()
    if reg is None:
        raise HTTPException(503, "a registry nem tölthető be")
    if not x_api_key:
        raise HTTPException(401, "hiányzik az X-API-Key fejléc")
    found = None
    for name, c in reg.api_clients.items():
        key = c.key if c.transport == "rest" else None
        if key and secrets.compare_digest(key.encode(), x_api_key.encode()):
            found = name
    if found is None:
        log.warning("REST: érvénytelen API-kulcs")
        raise HTTPException(401, "érvénytelen API-kulcs")
    return found


@app.get("/v1/health")
async def health() -> dict:
    return {"ok": registry() is not None}


@app.post("/v1/query")
async def v1_query(req: QueryRequest, client: str = Depends(client_id)):
    fmt = "json" if req.format == "compact" else req.format
    try:
        env, file = await machine.query(client, req.tool, req.args, fmt)
    except machine.MachineError as e:
        raise HTTPException(e.status, str(e)) from None
    if file is not None:
        data, mime, name = file
        return Response(data, media_type=mime,
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})
    if req.format == "compact":
        return machine.compact(env)
    return JSONResponse(env, status_code=200 if env["ok"] else 422)


@app.post("/v1/ask")
async def v1_ask(req: AskRequest, client: str = Depends(client_id)):
    try:
        env = await machine.ask(client, req.question)
    except machine.MachineError as e:
        raise HTTPException(e.status, str(e)) from None
    return machine.compact(env) if req.format == "compact" else env


async def serve() -> None:
    """Az API futtatása a hívó eseményhurkában (pl. a Telegram-bot mellett)."""
    import uvicorn
    config = uvicorn.Config(app, host=os.getenv("API_HOST", "127.0.0.1"),
                            port=int(os.getenv("API_PORT", "8080")), log_level="warning")
    server = uvicorn.Server(config)
    log.info("REST API: http://%s:%s", config.host, config.port)
    await server.serve()


def main() -> int:
    import asyncio
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")

    async def run():
        try:
            await serve()
        finally:
            await llm_chat.aclose()

    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
