"""Recording mock of the WhatsApp Cloud (Meta Graph) API, for acceptance tests.

Point the API at this server instead of https://graph.facebook.com. Every request
under /{version}/... is recorded and answered with a realistic success response,
so scenarios can assert on what the API sent to WhatsApp.

Control endpoints (used by the test steps, never by the API):

  GET    /__mock/health          liveness check
  GET    /__mock/calls           recorded calls, oldest first; ?path=<substring> filters
  DELETE /__mock/calls           forget recorded calls and stubs (run before each scenario)
  POST   /__mock/stubs           {"method": "POST", "path": "/v21.0/123/messages",
                                  "status": 400, "body": {...}} overrides the next matching
                                  response; add "times": N to apply it N times (default 1)
"""

from __future__ import annotations

import itertools
import json
import threading
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI(title="WhatsApp Graph API mock")

_lock = threading.Lock()
_calls: list[dict[str, Any]] = []
_stubs: list[dict[str, Any]] = []
_ids = itertools.count(1)


@app.get("/__mock/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/__mock/calls")
def list_calls(path: str | None = None) -> list[dict[str, Any]]:
    with _lock:
        return [c for c in _calls if path is None or path in c["path"]]


@app.delete("/__mock/calls")
def reset() -> dict[str, str]:
    with _lock:
        _calls.clear()
        _stubs.clear()
    return {"status": "reset"}


@app.post("/__mock/stubs")
async def add_stub(request: Request) -> dict[str, Any]:
    stub = await request.json()
    stub.setdefault("method", "POST")
    stub.setdefault("status", 200)
    stub.setdefault("body", {})
    stub.setdefault("times", 1)
    with _lock:
        _stubs.append(stub)
    return stub


def _take_stub(method: str, path: str) -> dict[str, Any] | None:
    with _lock:
        for stub in _stubs:
            if stub["method"].upper() == method and stub["path"] == path:
                stub["times"] -= 1
                if stub["times"] <= 0:
                    _stubs.remove(stub)
                return stub
    return None


def _default_response(method: str, path: str, body: Any) -> dict[str, Any]:
    if method == "POST" and path.endswith("/messages"):
        if isinstance(body, dict) and body.get("status") == "read":
            return {"success": True}
        to = body.get("to", "") if isinstance(body, dict) else ""
        return {
            "messaging_product": "whatsapp",
            "contacts": [{"input": to, "wa_id": to}],
            "messages": [{"id": f"wamid.mock-{next(_ids)}"}],
        }
    return {"success": True}


@app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def record(full_path: str, request: Request) -> JSONResponse:
    raw = await request.body()
    try:
        body: Any = json.loads(raw) if raw else None
    except ValueError:
        body = raw.decode(errors="replace")
    method = request.method
    path = "/" + full_path
    call = {
        "method": method,
        "path": path,
        "query": dict(request.query_params),
        "headers": {k.lower(): v for k, v in request.headers.items()},
        "body": body,
        "received_at": datetime.now(timezone.utc).isoformat(),
    }
    with _lock:
        _calls.append(call)
    stub = _take_stub(method, path)
    if stub is not None:
        return JSONResponse(stub["body"], status_code=stub["status"])
    return JSONResponse(_default_response(method, path, body))
