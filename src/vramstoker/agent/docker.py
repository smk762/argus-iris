"""A minimal Docker Engine API client over the Unix socket: list, inspect, start, stop, restart.

Only what the agent needs, so it does not pull in the Docker SDK.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import httpx

from vramstoker.legacy import OLD_MANAGE_LABEL
from vramstoker.models import ContainerAction, ContainerEntry, PortMap

DEFAULT_SOCKET = "/var/run/docker.sock"
# Docker's container name grammar (an ID matches it too). It has no "/", "?" or "#", so a ref cannot step out of
# /containers/{ref}/ to another Engine endpoint on the root-equivalent socket.
# How long Docker may take to answer a stop or restart: it replies only once the container has stopped, which is up to the
# container's own stop timeout (compose's stop_grace_period, 10 s when unset) and then the kill. The wait has a cap, for
# the broker waits on this call too (its AGENT_ACTION_TIMEOUT_S must stay above cap plus margin).
DEFAULT_STOP_TIMEOUT_S = 10
MAX_STOP_TIMEOUT_S = 120
STOP_MARGIN_S = 30
_REF = re.compile(r"/?[a-zA-Z0-9][a-zA-Z0-9_.-]*")


class DockerError(RuntimeError):
    pass


def _checked(ref: str) -> str:
    if not _REF.fullmatch(ref):
        raise DockerError(f"not a container name or ID: {ref!r}")
    return ref.lstrip("/")


MANAGE_LABEL = "vramstoker.manage"


@dataclass(frozen=True)
class ContainerInfo:
    id: str
    name: str
    service: str  # compose service label, else the container name
    running: bool
    pid: int | None  # main process, host PID namespace
    labels: dict[str, str] = field(default_factory=dict)
    stop_timeout_s: int = DEFAULT_STOP_TIMEOUT_S  # negative: Docker waits for as long as the container takes


def label_true(labels: dict[str, str], key: str = MANAGE_LABEL) -> bool:
    """Whether *labels* sets *key* to true. The default key is also read under its argus-iris name (ADR-0033)."""
    keys = (key, OLD_MANAGE_LABEL) if key == MANAGE_LABEL else (key,)
    return any((labels.get(k) or "").strip().lower() in ("1", "true", "yes", "on") for k in keys)


def parse_inspect(data: dict) -> ContainerInfo:
    name = (data.get("Name") or "").lstrip("/") or data.get("Id", "")[:12]
    labels = (data.get("Config") or {}).get("Labels") or {}
    state = data.get("State") or {}
    pid = state.get("Pid") or None
    stop_timeout = (data.get("Config") or {}).get("StopTimeout")
    return ContainerInfo(
        id=data.get("Id", ""),
        name=name,
        service=labels.get("com.docker.compose.service") or name,
        running=bool(state.get("Running")),
        pid=pid,
        labels=dict(labels),
        stop_timeout_s=DEFAULT_STOP_TIMEOUT_S if stop_timeout is None else int(stop_timeout),
    )


def stop_wait_s(info: ContainerInfo | None) -> float:
    """How long to wait for Docker's answer to a stop or restart of *info*."""
    grace = DEFAULT_STOP_TIMEOUT_S if info is None else info.stop_timeout_s
    if grace < 0:
        grace = MAX_STOP_TIMEOUT_S
    return min(max(grace, DEFAULT_STOP_TIMEOUT_S), MAX_STOP_TIMEOUT_S) + STOP_MARGIN_S


def parse_list(items: list[dict]) -> list[tuple[ContainerEntry, dict[str, str]]]:
    """``GET /containers/json?all=1`` as inventory entries (``managed`` unset) with each container's labels."""
    out = []
    for data in items:
        names = [n.lstrip("/") for n in data.get("Names") or [] if n]
        labels = data.get("Labels") or {}
        ports: dict[tuple[int, str], int | None] = {}
        ips: dict[tuple[int, str], list[str]] = {}
        for p in data.get("Ports") or []:
            try:
                key = (int(p["PrivatePort"]), str(p.get("Type") or "tcp"))
            except (KeyError, TypeError, ValueError):
                continue
            public = p.get("PublicPort")
            # One entry per port: IPv4 and IPv6 bindings repeat it, and an unpublished port has no PublicPort.
            if ports.get(key) is None:
                ports[key] = int(public) if public else None
            if public and p.get("IP") and p["IP"] not in ips.setdefault(key, []):
                ips[key].append(str(p["IP"]))
        mode = ((data.get("HostConfig") or {}).get("NetworkMode") or "").lower()
        out.append(
            (
                ContainerEntry(
                    id=data.get("Id", ""),
                    name=names[0] if names else data.get("Id", "")[:12],
                    service=labels.get("com.docker.compose.service"),
                    project=labels.get("com.docker.compose.project"),
                    running=data.get("State") == "running",
                    labels={k: str(v)[:200] for k, v in labels.items() if k.startswith("argus.")},
                    host_network=mode == "host",
                    ports=[
                        PortMap(private=k[0], public=v, proto=k[1], ips=ips.get(k, []))
                        for k, v in sorted(ports.items())
                    ],
                ),
                dict(labels),
            )
        )
    return out


class DockerClient:
    def __init__(self, socket_path: str = DEFAULT_SOCKET, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = httpx.AsyncClient(
            transport=transport or httpx.AsyncHTTPTransport(uds=socket_path),
            base_url="http://docker",
            timeout=httpx.Timeout(10.0, read=40.0),  # a stop or restart sets its own: stop_wait_s
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def inspect(self, ref: str) -> ContainerInfo | None:
        """A container by ID or name; ``None`` when it does not exist."""
        try:
            resp = await self._client.get(f"/containers/{_checked(ref)}/json")
        except httpx.HTTPError as exc:
            raise DockerError(f"docker unreachable: {exc}") from exc
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise DockerError(f"inspect {ref}: HTTP {resp.status_code}")
        return parse_inspect(resp.json())

    async def list(self) -> list[tuple[ContainerEntry, dict[str, str]]]:
        """Every container on the host, running or not, with its labels."""
        try:
            resp = await self._client.get("/containers/json", params={"all": "1"})
        except httpx.HTTPError as exc:
            raise DockerError(f"docker unreachable: {exc}") from exc
        if resp.status_code != 200:
            raise DockerError(f"list containers: HTTP {resp.status_code}")
        return parse_list(resp.json())

    async def act(self, name: str, action: ContainerAction) -> str:
        """Run *action*; returns ``"done"`` or ``"unchanged"`` (already in that state)."""
        path = f"/containers/{_checked(name)}/{action.value}"
        wait_s = 40.0 if action == ContainerAction.START else stop_wait_s(await self.inspect(name))
        try:
            resp = await self._client.post(path, timeout=httpx.Timeout(10.0, read=wait_s))
        except httpx.ReadTimeout as exc:  # Docker has the request, and usually finishes it
            raise DockerError(
                f"{action.value} {name}: docker took the request but had not finished after {wait_s:g}s; "
                "it may still complete"
            ) from exc
        except httpx.HTTPError as exc:
            raise DockerError(f"docker unreachable: {exc}") from exc
        if resp.status_code == 204:
            return "done"
        if resp.status_code == 304:
            return "unchanged"
        detail = resp.text[:200]
        raise DockerError(f"{action.value} {name}: HTTP {resp.status_code} {detail}")
