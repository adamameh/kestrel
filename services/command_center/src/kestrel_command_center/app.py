"""Command Center UI prototype. LOCAL ONLY, DEMO DATA ONLY, display only.

No broker access, no keys, no outbound network calls, no action endpoints.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import RequestResponseEndpoint

from kestrel_command_center.demo_data import demo_agents, demo_overview, sample_candles

STATIC_DIR = Path(__file__).parent / "static"
BOOT_ID = uuid.uuid4().hex  # changes on every (re)start; drives browser live reload

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
        "form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}

app = FastAPI(title="Kestrel Command Center (prototype)", docs_url=None, redoc_url=None)


@app.middleware("http")
async def security_headers(request: Request, call_next: RequestResponseEndpoint) -> Response:
    response = await call_next(request)
    response.headers.update(SECURITY_HEADERS)
    return response


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/demo/overview")
def overview() -> dict[str, Any]:
    return demo_overview()


@app.get("/api/demo/candles")
def candles(
    symbol: Literal["QQQ", "SPY", "IWM", "NVDA"] = Query("QQQ"),
    timeframe: Literal["5m", "15m", "1h", "1D"] = Query("1D"),
) -> dict[str, Any]:
    return sample_candles(symbol, timeframe)


@app.get("/api/demo/agents")
def agents() -> dict[str, Any]:
    return demo_agents()


@app.get("/api/dev/boot-id")
def boot_id() -> dict[str, str]:
    return {"boot_id": BOOT_ID}


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
