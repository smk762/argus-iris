"""Run the dashboard on a seeded broker for Bombadil to explore (#110).

    python tests/bombadil/serve.py [--mode full|locked|report-only] [--ready-file PATH]

The broker is the real app (create_app) over a fake world: every agent, Ollama, ComfyUI and argus-http service is an
httpx.MockTransport in this process, and the Manage tab's probe is faked too, so nothing leaves the machine whatever
Bombadil clicks or types. Two GPUs report, a third node announced itself and is unreachable, a tenant has registered,
labelled peers fill the Suite tab, an operator has added a service, and leases are granted and queued.

Modes, for the specs that need a broker in that state:
  full         caller and operator tokens set (CALLER_TOKEN, OPERATOR_TOKEN below; the spec signs in with them)
  locked       neither token set: every write is closed (ADR-0013)
  report-only  tokens set and VRAMSTOKER_REPORT_ONLY=1: warm and evict refused

The port is picked by the OS and bound before the URL is announced, as in argus-herald's fixture.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import socket
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))

import httpx  # noqa: E402

# Fixture values, known to the spec (lib.ts) so it can sign in and check they never reach the page text.
CALLER_TOKEN = "bombadil-caller-7f3a9c"  # noqa: S105
OPERATOR_TOKEN = "bombadil-operator-2d8e41"  # noqa: S105
AGENT_TOKEN = "bombadil-agent-5b0c6e"  # noqa: S105

MIB = 1024**2
NOW = datetime.now(UTC)

CONFIG = {
    "admission": "enforce",
    "nodes": {
        "rtx3090": {"agent_url": "http://rtx3090:9110", "reserve_mb": 600},
        "rtx4060": {"agent_url": "http://rtx4060:9110"},
    },
    "services": [
        {
            "id": "ollama",
            "node": "rtx3090",
            "adapter": "ollama",
            "base_url": "http://rtx3090:11434",
            "container": "ollama",
        },
        {
            "id": "comfyui",
            "node": "rtx3090",
            "adapter": "comfyui",
            "base_url": "http://rtx3090:8188",
            "container": "comfyui",
            "warm_path": "/system_stats",
        },
        {
            "id": "whisper",
            "node": "rtx4060",
            "adapter": "argus-http",
            "base_url": "http://rtx4060:9150/r/whisper",
            "container": "whisper",
            "evict_path": "/admin/evict",
            "warm_path": "/admin/wake",
        },
        {
            "id": "immich-ml",
            "node": "rtx4060",
            "adapter": "external",
            "base_url": "http://rtx4060:3003",
            "container": "immich-ml",
            "health_path": "/ping",
            "evict_by": "stop",
        },
    ],
}

TENANT = {
    "tenant": "argus-echo",
    "repo": "smk762/argus-echo",
    "kinds": [{"kind": "tts", "vram_mb": 2400}],
    "residents": [
        {
            "name": "xtts",
            "adapter": "argus-http",
            "container": "argus-echo-xtts",
            "vram_mb": 2400,
            "evict_path": "/admin/evict",
            "warm_path": "/admin/wake",
        },
        {"name": "piper", "adapter": "argus-http", "container": "argus-echo-piper", "vram_mb": 300},
    ],
}


class World:
    """What the agents and services report. Evict, warm and the agent's container actions change it, as the real
    ones do, so a click shows its effect on the next poll."""

    def __init__(self) -> None:
        self.vram = {"ollama": 9200, "comfyui": 7400, "whisper": 1500, "argus-echo-xtts": 2400, "immich-ml": 900}
        self.state = {"whisper": "gpu", "argus-echo-xtts": "gpu"}
        self.models = ["llama3.1:8b", "qwen2.5-coder:7b", "nomic-embed-text:latest"]
        self.comfy_running = 1  # busy: its Evict button is disabled
        self.running = {"ollama", "comfyui", "whisper", "argus-echo-xtts", "immich-ml", "grafana"}

    def snapshot(self, node: str) -> dict:
        from vramstoker.models import (
            ContainerEntry,
            ContainerMemory,
            GpuInfo,
            GpuProcess,
            HostMemory,
            NodeSnapshot,
            PortMap,
        )

        names = ["ollama", "comfyui"] if node == "rtx3090" else ["whisper", "argus-echo-xtts", "immich-ml"]
        procs = [
            GpuProcess(
                pid=100 + i,
                gpu=0,
                vram_mb=self.vram[n],
                container=n,
                service=n,
                first_seen=NOW - timedelta(hours=3),
                idle_s=40.0 + 300 * i,
            )
            for i, n in enumerate(names)
            if self.vram[n] and n in self.running
        ]
        if node == "rtx4060":  # a host process: no container, nothing vramstoker can evict
            procs.append(GpuProcess(pid=4242, gpu=0, vram_mb=310, first_seen=NOW - timedelta(days=2), idle_s=9000))
        total = 24576 if node == "rtx3090" else 8188
        used = sum(p.vram_mb for p in procs) + 420  # CUDA contexts nobody accounts for
        ports = {
            "ollama": 11434,
            "comfyui": 8188,
            "whisper": 9150,
            "argus-echo-xtts": 8141,
            "immich-ml": 3003,
            "grafana": 3000,
        }
        mine = names + (["grafana"] if node == "rtx3090" else [])
        inventory = [
            ContainerEntry(
                id=n.encode().hex().ljust(64, "0")[:64],
                name=n,
                service=n,
                project="lab",
                running=n in self.running,
                ports=[PortMap(private=ports[n], public=ports[n], ips=["0.0.0.0"])],
                managed=n != "grafana",
                labels={"argus.peer": n, "argus.health": "/health"} if n in ("argus-echo-xtts", "grafana") else {},
            )
            for n in mine
        ]
        return NodeSnapshot(
            node=node,
            taken_at=datetime.now(UTC),
            agent_version="0.3.0",
            gpus=[
                GpuInfo(
                    index=0,
                    name="NVIDIA GeForce RTX 3090" if node == "rtx3090" else "NVIDIA GeForce RTX 4060",
                    uuid=f"GPU-{node}",
                    total_mb=total,
                    free_mb=max(0, total - used),
                    used_mb=min(total, used),
                    util_pct=37 if node == "rtx3090" else 4,
                    compute_capability="8.6",
                    bf16=True,
                )
            ],
            processes=procs,
            host=HostMemory(total_mb=64000, available_mb=41000),
            containers=[ContainerMemory(container=n, anon_mb=1200) for n in names if n in self.running],
            inventory=inventory,
        ).model_dump(mode="json")

    def handler(self, request: httpx.Request) -> httpx.Response:
        url, method, host = str(request.url), request.method, request.url.host
        path = request.url.path
        if request.url.port == 9110:
            if host not in ("rtx3090", "rtx4060"):
                raise httpx.ConnectError(f"refused {url}")
            if path == "/snapshot":
                return httpx.Response(200, json=self.snapshot(host))
            if method == "POST" and path.startswith("/containers/"):
                name, action = path.split("/")[-2:]
                if action == "stop":
                    self.running.discard(name)
                else:
                    self.running.add(name)
                return httpx.Response(200, json={"container": name, "action": action, "ok": True})
        if url.startswith("http://rtx3090:11434/"):
            if path == "/api/ps":
                models = [
                    {
                        "name": m,
                        "size": 3000 * MIB,
                        "size_vram": 3000 * MIB,
                        "expires_at": (NOW + timedelta(minutes=4)).isoformat(),
                    }
                    for m in self.models
                ]
                return httpx.Response(200, json={"models": models})
            if path in ("/api/generate", "/api/embed"):
                body = request.read()
                req = json.loads(body or b"{}")
                if req.get("keep_alive") == 0 and req.get("model") in self.models:
                    self.models.remove(req["model"])
                    self.vram["ollama"] = max(300, self.vram["ollama"] - 3000)
                elif req.get("model") and req["model"] not in self.models:
                    self.models.append(req["model"])
                    self.vram["ollama"] += 3000
                if req.get("stream"):  # the Benchmark tab's workload: one token, then the timings
                    done = {"response": "", "done": True, "eval_count": 256, "eval_duration": 4_000_000_000}
                    lines = [{"response": "A", "done": False}, done]
                    return httpx.Response(200, content="\n".join(json.dumps(x) for x in lines) + "\n")
                return httpx.Response(200, json={"done": True})
            if path == "/api/tags":  # what is pulled: the loaded models and one that is not
                pulled = [*self.models, "gemma3:4b"]
                details = {"parameter_size": "8.0B", "quantization_level": "Q4_K_M"}
                return httpx.Response(
                    200, json={"models": [{"name": m, "size": 3000 * MIB, "details": details} for m in pulled]}
                )
            if path == "/api/version":
                return httpx.Response(200, json={"version": "0.9.1"})
            return httpx.Response(200, json={})
        if url.startswith("http://rtx3090:8188/"):
            if path == "/queue":
                return httpx.Response(200, json={"queue_running": [1] * self.comfy_running, "queue_pending": [2]})
            if path == "/free":
                self.vram["comfyui"] = 500
            return httpx.Response(200, json={"devices": []})
        for name, base in (("whisper", "http://rtx4060:9150/r/whisper"), ("argus-echo-xtts", "http://rtx4060:8141")):
            if url.startswith(base):
                if path.endswith("/health"):
                    return httpx.Response(
                        200, json={"status": "ok", "model_state": self.state[name], "busy": False, "idle_s": 600.0}
                    )
                if method == "POST":
                    if path.endswith("/admin/wake"):
                        self.state[name], self.vram[name] = "gpu", 2400 if "xtts" in name else 1500
                    else:
                        self.state[name] = "cpu" if path.endswith("/admin/evict") else "unloaded"
                        self.vram[name] = 0
                    return httpx.Response(200, json={"status": "ok", "model_state": self.state[name]})
        if host in ("rtx4060", "rtx3090"):  # immich-ml, grafana and the operator's service: up
            return httpx.Response(200, json={"status": "ok"})
        raise httpx.ConnectError(f"refused {url}")


async def fake_probe(url: str, client: httpx.AsyncClient, *, timeout_s: float = 3.0):
    """The Manage tab's probe, without DNS or sockets: the world's hosts answer, anything else does not resolve."""
    from urllib.parse import urlsplit

    from vramstoker.broker.probe import ProbeResult, Step

    out = ProbeResult(url=url, ok=False, steps=[], in_container=False)
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        host = None
    if not host or parts.scheme not in ("http", "https") or parts.username or parts.password:
        out.steps.append(Step(step="parse", ok=False, detail="an http(s) URL with a host and no credentials"))
        return out
    out.steps.append(Step(step="parse", ok=True, detail=f"{parts.scheme} to {host}"))
    if host not in ("rtx3090", "rtx4060"):
        out.steps.append(Step(step="resolve", ok=False, detail=f"{host} does not resolve (fixture)"))
        return out
    out.steps.append(Step(step="resolve", ok=True, detail=f"{host} is 192.0.2.10 (fixture)"))
    out.steps.append(Step(step="connect", ok=True, detail="accepts connections (fixture)"))
    out.steps.append(Step(step="http", ok=True, detail="HTTP 200 (fixture)"))
    out.ok = True
    return out


async def seed(app) -> None:  # noqa: ANN001
    """Register the tenant, announce the unreachable node, add the operator's entries and the leases, through the
    routes a real client would call."""
    caller = {"Authorization": f"Bearer {CALLER_TOKEN}"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://vramstoker") as c:
        token = os.environ.pop("ARGUS_GPU_BROKER_TOKEN", None)
        op = os.environ.pop("VRAMSTOKER_OPERATOR_TOKEN", None)
        os.environ["ARGUS_GPU_BROKER_TOKEN"], os.environ["VRAMSTOKER_OPERATOR_TOKEN"] = CALLER_TOKEN, OPERATOR_TOKEN
        try:
            ok = [
                await c.post("/tenants", json=TENANT, headers=caller),
                await c.post(
                    "/nodes",
                    json={"name": "spare", "agent_url": "http://spare:9110"},
                    headers={"Authorization": f"Bearer {AGENT_TOKEN}"},
                ),
                await c.put(
                    "/operator/nodes/lab-a4000",
                    json={"agent_url": "http://lab-a4000:9110"},
                    headers={"Authorization": f"Bearer {OPERATOR_TOKEN}"},
                ),
                await c.put(
                    "/operator/services/grafana",
                    json={
                        "node": "rtx3090",
                        "adapter": "external",
                        "base_url": "http://rtx3090:3000",
                        "health_path": "/api/health",
                        "token": "fixture",
                    },
                    headers={"Authorization": f"Bearer {OPERATOR_TOKEN}"},
                ),
            ]
            await app.state.broker.poll_once()
            leases = [
                {
                    "tenant": "argus-studio",
                    "caller": "render",
                    "vram_mb": 5200,
                    "priority": "interactive",
                    "target": "comfyui",
                    "constraints": {"node": "rtx3090"},
                },
                {
                    "tenant": "argus-echo",
                    "caller": "narrate",
                    "vram_mb": 2000,
                    "priority": "batch",
                    "constraints": {"node": "rtx4060"},
                },
                {
                    "tenant": "argus-lens",
                    "caller": "caption",
                    "vram_mb": 6000,
                    "priority": "batch",
                    "constraints": {"node": "rtx4060"},
                    "wait_s": 0,
                },
                {
                    "tenant": "argus-studio",
                    "caller": "upscale",
                    "vram_mb": 5600,
                    "priority": "background",
                    "constraints": {"node": "rtx4060"},
                },
            ]
            for body in leases:
                ok.append(await c.post("/leases", json={"ttl_s": 3600, **body}, headers=caller))
            for r in ok:
                if r.status_code >= 400:
                    raise RuntimeError(f"seed: {r.request.method} {r.request.url.path} -> {r.status_code} {r.text}")
            # Another host asking for the announced node's name: refused, and shown on its row.
            refused = await c.post(
                "/nodes",
                json={"name": "spare", "agent_url": "http://spare-2:9110"},
                headers={"Authorization": f"Bearer {AGENT_TOKEN}"},
            )
            if refused.status_code != 409:
                raise RuntimeError(f"seed: a second address for a held node -> {refused.status_code} {refused.text}")
        finally:
            del os.environ["ARGUS_GPU_BROKER_TOKEN"], os.environ["VRAMSTOKER_OPERATOR_TOKEN"]
            if token is not None:
                os.environ["ARGUS_GPU_BROKER_TOKEN"] = token
            if op is not None:
                os.environ["VRAMSTOKER_OPERATOR_TOKEN"] = op


async def heartbeat(app) -> None:  # noqa: ANN001
    """Keep the seeded leases alive for as long as Bombadil explores."""
    caller = {"Authorization": f"Bearer {CALLER_TOKEN}"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://vramstoker") as c:
        while True:
            await asyncio.sleep(20)
            for rec in app.state.broker.leases.active():
                if rec.tenant.startswith("argus-"):
                    with contextlib.suppress(httpx.HTTPError):
                        await c.post(f"/leases/{rec.lease_id}/heartbeat", json={}, headers=caller)


def bind_and_announce(sock: socket.socket, ready_file: str | None) -> str:
    """Bind and listen, then say so: a client that connects on the signal waits in the backlog until uvicorn
    accepts."""
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    url = f"http://127.0.0.1:{sock.getsockname()[1]}/ui/"
    if ready_file:
        partial = Path(f"{ready_file}.tmp")
        partial.write_text(url, encoding="utf-8")
        os.replace(partial, ready_file)
    return url


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["full", "locked", "report-only"], default="full")
    parser.add_argument("--ready-file", help="Write the dashboard's URL here once listening")
    args = parser.parse_args()

    root = Path(tempfile.mkdtemp(prefix="vramstoker-bombadil-"))
    try:
        # Only this process's environment: never a suite file, never a real token.
        for name in list(os.environ):
            if name.startswith(("ARGUS_", "VRAMSTOKER_")):
                del os.environ[name]
        os.environ["ARGUS_ENV_FILE"] = "off"
        os.environ["VRAMSTOKER_AGENT_TOKEN"] = AGENT_TOKEN
        if args.mode != "locked":
            os.environ["ARGUS_GPU_BROKER_TOKEN"] = CALLER_TOKEN
            os.environ["VRAMSTOKER_OPERATOR_TOKEN"] = OPERATOR_TOKEN
        if args.mode == "report-only":
            os.environ["VRAMSTOKER_REPORT_ONLY"] = "1"

        import uvicorn

        import vramstoker.server.app as server
        from vramstoker.broker.config import BrokerConfig
        from vramstoker.broker.policy import Policy
        from vramstoker.broker.state import Broker

        server.probe = fake_probe
        world = World()
        config = BrokerConfig.model_validate({**CONFIG, "state_dir": str(root), "poll_s": 2})
        broker = Broker(config, policy=Policy(), client=httpx.AsyncClient(transport=httpx.MockTransport(world.handler)))
        app = server.create_app(broker=broker)
        await seed(app)

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        url = bind_and_announce(sock, args.ready_file)
        print(f"READY {url} mode={args.mode} (state in {root})", flush=True)
        beat = asyncio.create_task(heartbeat(app))
        try:
            await uvicorn.Server(uvicorn.Config(app, log_level="warning")).serve(sockets=[sock])
        finally:
            beat.cancel()
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
