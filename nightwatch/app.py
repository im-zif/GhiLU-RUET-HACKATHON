"""HTTP layer: GET /health and POST /decide."""
from __future__ import annotations

import json
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .engine import Bank
from .validate import Bad, validate

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
app = FastAPI(title="Night Watch")
bank = Bank()


def err(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


@app.on_event("startup")
async def _startup():
    import asyncio
    from . import compiler
    asyncio.create_task(compiler.discover_models())


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return err(400, "MALFORMED_JSON")
    try:
        validate(ev)
    except Bad as b:
        return err(400, b.code)
    code = bank.check_session(ev)
    if code:
        return err(400, code)
    night = bank.nights[ev["session_id"]]
    status, body = await night.submit(ev)
    return JSONResponse(body, status_code=status)
