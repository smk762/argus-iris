"""Can the broker reach this address? Name, TCP and HTTP, each step with what to try when it fails (ADR-0015).

``POST /operator/probe`` runs it for the dashboard's Manage tab before an operator saves a service or node. It answers
for the broker's own vantage point, which is what matters: a service the operator's laptop reaches may still be behind
a firewall, a loopback bind or a container network from where the broker runs.

It never follows a redirect and never returns a body: the status, the content type and whether the reply looked like
the suite's health contract. Only the operator token reaches it, since it makes the broker connect where it is told.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import ipaddress
import json
import socket
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import AliasChoices, BaseModel, Field

DOCS = [
    "https://github.com/smk762/vramstoker/blob/dev/docs/operating.md#troubleshooting",
    "https://github.com/smk762/vramstoker/blob/dev/docs/compatibility.md",
]
MAX_TIMEOUT_S = 10.0
MAX_BODY_BYTES = 64 * 1024  # bytes on the wire, never decompressed: enough for a health JSON document


class Step(BaseModel):
    step: str  # parse | resolve | connect | http
    ok: bool
    detail: str


class Hint(BaseModel):
    problem: str
    try_: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("try", "try_"),
        serialization_alias="try",
    )


class ProbeResult(BaseModel):
    url: str
    ok: bool
    steps: list[Step]
    status: int | None = None
    content_type: str | None = None
    health_contract: bool | None = None  # a JSON body with a "status" field, as argus-cortex's ServiceHealth has
    broker_address: str | None = None  # the broker's own address toward the target, for a firewall rule
    in_container: bool = False
    hints: list[Hint] = Field(default_factory=list)
    docs: list[str] = Field(default_factory=lambda: list(DOCS))


def in_container() -> bool:
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def _is_loopback(addr: str) -> bool:
    with contextlib.suppress(ValueError):
        return ipaddress.ip_address(addr).is_loopback
    return False


def _source_address(family: int, addr: str, port: int) -> str | None:
    """The broker's own address on the route to *addr*: a UDP connect picks the route and sends nothing."""
    with contextlib.suppress(OSError), socket.socket(family, socket.SOCK_DGRAM) as s:
        s.connect((addr, port))
        return s.getsockname()[0]
    return None


def _command_source(source: str | None) -> str:
    """An address safe to paste into a shell hint, or a placeholder.

    ``source`` is interpolated into commands an operator runs as root. Only an IP or CIDR is rendered, and the
    rendered text is ``ipaddress``'s, never the original string.
    """
    if source:
        try:
            net = ipaddress.ip_network(source, strict=False)
        except ValueError:
            net = None
        if net is not None:
            # An IPv6 scope id ("fe80::1%...") is free text that ipaddress keeps: rebuild from the number to drop it.
            address = type(net.network_address)(int(net.network_address))
            if net.prefixlen == net.max_prefixlen:
                return str(address)
            return f"{address}/{net.prefixlen}"
    return "<the broker's address>"


def _firewall(port: int, source: str | None) -> Hint:
    src = _command_source(source)
    return Hint(
        problem=(
            f"Nothing answered on port {port} within the timeout: a firewall is dropping the connection, or the host "
            "is down or not at that address."
        ),
        try_=[
            f"Linux (ufw): sudo ufw allow from {src} to any port {port} proto tcp",
            f"Linux (firewalld): sudo firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address={src} "
            f"port port={port} protocol=tcp accept' && sudo firewall-cmd --reload",
            f'Windows (PowerShell as administrator): New-NetFirewallRule -DisplayName "vramstoker {port}" '
            f"-Direction Inbound -Protocol TCP -LocalPort {port} -RemoteAddress {src} -Action Allow",
            "macOS: System Settings > Network > Firewall > Options: allow incoming connections for the service's app",
            "Check the address: ping the host from where the broker runs, and that the service is up on it",
        ],
    )


def _refused(host: str, port: int, loopback: bool, container: bool) -> Hint:
    if loopback and container:
        return Hint(
            problem=(
                f"{host} is the broker's own container, not the machine it runs on: nothing listens on port {port} "
                "there."
            ),
            try_=[
                "Use the machine's LAN address (or host.docker.internal, where Docker provides it) instead of "
                f"{host}, and make the service listen on it",
                "Or run the broker on the host network (network_mode: host), as deploy/standalone/compose.yaml does",
            ],
        )
    return Hint(
        problem=f"{host} answered, but nothing accepts connections on port {port} from the broker.",
        try_=[
            "Check the port, and that the service is running",
            "The service may listen on 127.0.0.1 only. Make it listen on all interfaces, e.g. Ollama: "
            "OLLAMA_HOST=0.0.0.0, ComfyUI: --listen 0.0.0.0",
            f'In Docker, publish the port on an address the broker reaches (ports: "<LAN IP>:{port}:{port}"), not '
            "127.0.0.1",
        ],
    )


def _json_media(content_type: str | None) -> bool:
    if not content_type:
        return False
    media = content_type.split(";", 1)[0].strip().lower()
    return media == "application/json" or media.endswith("+json")


async def _read_capped(resp: httpx.Response, limit: int) -> bytes:
    """At most *limit* bytes as they came off the wire. Never ``aiter_bytes``: httpx inflates each network read whole,
    synchronously, so a few KB of nested gzip would become gigabytes before any cap could count them."""
    buf = bytearray()
    async for chunk in resp.aiter_raw():
        take = limit - len(buf)
        if take <= 0:
            break
        buf += chunk[:take]
        if len(buf) >= limit:
            break
    return bytes(buf)


async def _fetch_limited(
    client: httpx.AsyncClient, url: str, timeout_s: float
) -> tuple[int, str | None, str | None, bytes]:
    """GET *url*, keeping at most ``MAX_BODY_BYTES`` of the raw body. The caller bounds the whole call with ``wait_for``.

    It asks for no compression; a body that comes back compressed anyway is returned empty, never inflated.
    """
    headers = {"Accept-Encoding": "identity"}
    async with client.stream("GET", url, headers=headers, timeout=timeout_s, follow_redirects=False) as resp:
        compressed = resp.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity")
        body = b"" if compressed else await _read_capped(resp, MAX_BODY_BYTES)
        return resp.status_code, resp.headers.get("content-type"), resp.headers.get("location"), body


def _same_host_redirect(url: str, location: str | None) -> str:
    """Where a redirect from *url* goes, as far as the reply may say. ``Location`` is the target's own text and may
    name an internal address, so only one on the host already probed is repeated, without userinfo or query."""
    if location:
        with contextlib.suppress(ValueError):
            to = urlsplit(urljoin(url, location))
            if to.scheme in ("http", "https") and to.hostname == urlsplit(url).hostname:
                return f"{to.scheme}://{to.netloc.rpartition('@')[2]}{to.path}"
    return "another address"


async def probe(url: str, client: httpx.AsyncClient, *, timeout_s: float = 3.0) -> ProbeResult:
    timeout_s = min(max(timeout_s, 0.1), MAX_TIMEOUT_S)
    container = in_container()
    out = ProbeResult(url=url, ok=False, steps=[], in_container=container)
    try:
        parts = urlsplit(url)
        host = parts.hostname
        host_ok = bool(host) and host.isprintable() and not any(c.isspace() for c in host)
        httpx.URL(url)  # what the HTTP step will send: it refuses some URLs urlsplit and getaddrinfo accept
    except (ValueError, httpx.InvalidURL):  # e.g. an unclosed IPv6 bracket, a zero-padded IPv4, a DEL in the path
        parts, host, host_ok = None, None, False
    if parts is None or parts.scheme not in ("http", "https") or not host_ok or parts.username or parts.password:
        out.steps.append(Step(step="parse", ok=False, detail="an http(s) URL with a host and no credentials"))
        out.hints.append(Hint(problem="Not a URL vramstoker can use.", try_=["Write it as http://<address>:<port>"]))
        return out
    try:
        if parts.port is not None and not 1 <= parts.port <= 65535:
            raise ValueError
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        out.steps.append(Step(step="parse", ok=False, detail="the port is not a number from 1 to 65535"))
        return out
    out.steps.append(Step(step="parse", ok=True, detail=f"{parts.scheme} to {host}, port {port}"))

    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout_s)
    except (TimeoutError, OSError, ValueError) as exc:  # ValueError, UnicodeError: a host no resolver accepts
        out.steps.append(Step(step="resolve", ok=False, detail=f"{host} does not resolve: {exc}"))
        tries = ["Use the machine's IP address instead of its name"]
        if container:
            tries.append(
                "The broker runs in a container, which does not read the host's /etc/hosts: add the name under "
                "extra_hosts in its compose file, or use the IP"
            )
        tries.append("Check the name with `getent hosts <name>` (Linux) or `nslookup <name>` where the broker runs")
        out.hints.append(Hint(problem=f"The broker cannot find {host}.", try_=tries))
        return out
    family, _, _, _, sockaddr = infos[0]
    addr = sockaddr[0]
    addrs = sorted({i[4][0] for i in infos})
    out.steps.append(Step(step="resolve", ok=True, detail=f"{host} is {', '.join(addrs)}"))
    loopback = _is_loopback(addr)
    out.broker_address = None if loopback else _source_address(family, addr, port)

    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(addr, port), timeout_s)
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
    except TimeoutError:
        out.steps.append(Step(step="connect", ok=False, detail=f"no answer from {addr}:{port} in {timeout_s:g}s"))
        out.hints.append(_firewall(port, out.broker_address))
        return out
    except ConnectionRefusedError:
        out.steps.append(Step(step="connect", ok=False, detail=f"{addr}:{port} refused the connection"))
        out.hints.append(_refused(host, port, loopback, container))
        return out
    except OSError as exc:
        out.steps.append(Step(step="connect", ok=False, detail=f"{addr}:{port}: {exc.strerror or exc}"))
        if exc.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH):
            out.hints.append(
                Hint(
                    problem=f"The broker has no route to {addr}.",
                    try_=[
                        "Check the address is on a network the broker's host can reach (not another LAN, or a VPN "
                        "only your own machine is on)",
                        "If the broker runs in a container on a bridge network, the host's VPN routes may not apply",
                    ],
                )
            )
        else:
            out.hints.append(_firewall(port, out.broker_address))
        return out
    out.steps.append(Step(step="connect", ok=True, detail=f"{addr}:{port} accepts connections"))

    try:
        # timeout_s on the request resets per read, so a drip that keeps coming never trips it. wait_for bounds the
        # whole step (lookup, connect, TLS, headers and body: twice timeout_s, as each phase gets timeout_s on its
        # own), and the read stops at MAX_BODY_BYTES so a large body is not buffered.
        budget = 2 * timeout_s
        status, content_type, location, raw = await asyncio.wait_for(_fetch_limited(client, url, timeout_s), budget)
    except (httpx.HTTPError, TimeoutError) as exc:
        detail = (
            f"no complete reply within {budget:g}s"
            if isinstance(exc, TimeoutError)
            else f"{type(exc).__name__}: {exc}"[:300]
        )
        out.steps.append(Step(step="http", ok=False, detail=detail))
        problem = "The port is open, but it did not answer HTTP."
        tries = [f"Check that port {port} is the service's HTTP port"]
        if parts.scheme == "https":
            tries.append(
                "If the service speaks plain HTTP, use http://; if it has a self-signed certificate, vramstoker "
                "will not trust it"
            )
        else:
            tries.append("If the service only speaks HTTPS, use https://")
        out.hints.append(Hint(problem=problem, try_=tries))
        return out
    out.status = status
    out.content_type = content_type
    if _json_media(content_type):
        with contextlib.suppress(ValueError, RecursionError):  # UnicodeError is a ValueError; deep nesting recurses
            body = json.loads(raw)
            out.health_contract = isinstance(body, dict) and "status" in body
    ok = 200 <= status < 300  # vramstoker's adapters follow no redirect and raise on 3xx
    out.steps.append(Step(step="http", ok=ok, detail=f"HTTP {status}"))
    if status in (401, 403):
        out.hints.append(
            Hint(
                problem="Reachable, but the service wants a token.",
                try_=["Enter the service's token in the form: vramstoker sends it as a bearer token"],
            )
        )
    elif status == 404:
        out.hints.append(
            Hint(
                problem=f"Reachable, but {parts.path or '/'} is not a route there.",
                try_=[
                    "Check the health path: /health for suite services, / or /api/tags for Ollama, /system_stats "
                    "for ComfyUI"
                ],
            )
        )
    elif 300 <= status < 400:
        where = _same_host_redirect(url, location)
        out.hints.append(Hint(problem=f"The service redirects to {where}.", try_=["Use the address it redirects to"]))
    elif status >= 500:
        out.hints.append(Hint(problem="Reachable, but the service reports an error.", try_=["Check its logs"]))
    out.ok = ok
    return out
