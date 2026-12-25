"""Request guards the broker and the agent share: which ``Host`` they answer, how large a body they read, and what a
refused body says.

**Host** (ADR-0023). Reads need no token, so a web page that rebinds its own DNS name to vramstoker's address could read
them: the browser then sends the page's name as ``Host``. Only names nobody outside the network can point anywhere are
answered without being listed: IP addresses, ``localhost``, single-label names (``rtx3090``, a compose service) and the
private-use suffixes below. ``VRAMSTOKER_ALLOWED_HOSTS`` adds more (comma-separated; ``*.example.ts.net`` for a suffix,
``*`` to answer any name).

**Body.** At most :data:`MAX_BODY_BYTES` is read, whoever asks: FastAPI reads and parses a body before the route checks
the token. A validation error names the field and the problem, never the value sent.
"""

from __future__ import annotations

import ipaddress
import os
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

ALLOWED_HOSTS_ENV = "VRAMSTOKER_ALLOWED_HOSTS"
PRIVATE_SUFFIXES = (".local", ".lan", ".internal", ".home.arpa", ".localhost")
MAX_BODY_BYTES = 1024 * 1024  # a large tenant manifest is a few KiB
MAX_ERRORS = 20


def allowed_hosts() -> frozenset[str]:
    raw = os.environ.get(ALLOWED_HOSTS_ENV, "")
    return frozenset(h.strip().lower().rstrip(".") for h in raw.split(",") if h.strip())


def host_allowed(header: str | None, extra: frozenset[str]) -> bool:
    """Whether a ``Host`` header (``name``, ``name:port``, ``[::1]:port``) is one vramstoker answers. No header passes: a
    browser always sends one."""
    if header is None or "*" in extra:
        return True
    try:
        name = urlsplit("//" + header).hostname
    except ValueError:
        return False
    if not name:
        return False
    name = name.rstrip(".")
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    if "." not in name or name.endswith(PRIVATE_SUFFIXES) or name in extra:
        return True
    return any(e.startswith("*.") and name.endswith(e[1:]) for e in extra)


class _TooLarge(Exception):
    pass


class RequestGuard:
    """Pure ASGI, so ``/events`` still streams."""

    def __init__(self, app: ASGIApp, *, check_host: bool = True) -> None:
        self.app = app
        self.check_host = check_host

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if self.check_host and not host_allowed(headers.get("host"), allowed_hosts()):
            detail = f"vramstoker does not answer to this Host name: add it to {ALLOWED_HOSTS_ENV}"
            await JSONResponse({"detail": detail}, status_code=421)(scope, receive, send)
            return
        length = headers.get("content-length", "")
        too_large = JSONResponse({"detail": f"the body is over {MAX_BODY_BYTES} bytes"}, status_code=413)
        if length.isdigit() and int(length) > MAX_BODY_BYTES:
            await too_large(scope, receive, send)
            return
        # A chunked body declares no length: read it here, up to the cap, and replay it to the app.
        if "chunked" in headers.get("transfer-encoding", "").lower():
            body = bytearray()
            more = True
            while more:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                body += message.get("body", b"")
                more = message.get("more_body", False)
                if len(body) > MAX_BODY_BYTES:
                    await too_large(scope, receive, send)
                    return
            receive = _replay(bytes(body), receive)
        await self.app(scope, receive, send)


def _replay(body: bytes, receive: Receive) -> Receive:
    sent = False

    async def replay() -> Message:
        nonlocal sent
        if sent:
            return await receive()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return replay


async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's 422 without ``input`` and ``ctx``, which echo what was sent."""
    errors = [{"type": e["type"], "loc": list(e["loc"])[:10], "msg": e["msg"][:300]} for e in exc.errors()[:MAX_ERRORS]]
    return JSONResponse({"detail": errors}, status_code=422)


def install(app: FastAPI, *, check_host: bool = True) -> None:
    """Add the guards. Call it last, so it is the outermost middleware."""
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_middleware(RequestGuard, check_host=check_host)
