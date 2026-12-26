"""The service directory (#48): containers labelled argus.peer, their URLs, health, lookup and Prometheus SD."""

from __future__ import annotations

import httpx
import pytest
import structlog
from argus_cortex.service import DirectoryEntry, PeerLookup
from fastapi.testclient import TestClient

from vramstoker.broker.config import BrokerConfig
from vramstoker.broker.directory import Directory, own_container_id, read_health
from vramstoker.broker.state import Broker
from vramstoker.models import ContainerEntry, PortMap
from vramstoker.server.app import create_app

CALLER = "caller-token"
CONFIG = {
    "nodes": {
        "rtx3090": {"agent_url": "http://192.0.2.10:9110"},
        "rtx4060": {"agent_url": "http://192.0.2.11:9110"},
    },
}


def c(name: str, *ports: tuple[int, int | None], labels: dict | None = None, running: bool = True, ips=None):
    return ContainerEntry(
        id=name.encode().hex().ljust(64, "0")[:64],
        name=name,
        running=running,
        ports=[PortMap(private=p, public=q, ips=ips or []) for p, q in ports],
        labels=labels or {},
    )


INVENTORIES = {
    "rtx3090": [
        c("argus-retina-nudenet-1", (8080, 8130), labels={"argus.peer": "nudenet", "argus.service": "argus-retina"}),
        c("argus-retina-singguard-1", (8080, 8134), labels={"argus.peer": "singguard"}),
        c("unlabelled", (5432, 5432)),
        c("argus-mask-a2f-1", (8110, 8110), labels={"argus.peer": "a2f"}, ips=["127.0.0.1"]),
        c(
            "lens",
            (8100, 8100),
            (9000, 9000),
            labels={"argus.peer": "lens", "argus.port": "8100", "argus.health": "healthz"},
        ),
    ],
    "rtx4060": [
        c("argus-retina-nudenet-1", (8080, 8130), labels={"argus.peer": "nudenet"}),
        c("stopped", (8080, 8150), labels={"argus.peer": "ocr"}, running=False),
    ],
}


def directory(**overrides) -> Directory:
    config = BrokerConfig.model_validate({**CONFIG, **overrides})
    d = Directory(config, httpx.AsyncClient())
    d.rebuild(INVENTORIES)
    return d


def test_labelled_containers_become_entries_with_agent_host_urls() -> None:
    d = directory()
    rows = {(e.node, e.peer): e for e in d.entries}
    assert set(rows) == {
        ("rtx3090", "nudenet"),
        ("rtx3090", "singguard"),
        ("rtx3090", "a2f"),
        ("rtx3090", "lens"),
        ("rtx4060", "nudenet"),
        ("rtx4060", "ocr"),
    }  # the unlabelled container is not in the directory
    assert rows["rtx3090", "nudenet"].url == "http://192.0.2.10:8130"  # the published port, the agent's host
    assert rows["rtx3090", "nudenet"].service == "argus-retina"
    a2f = rows["rtx3090", "a2f"]
    assert a2f.url is None and "127.0.0.1 only" in a2f.reason  # reported, never served
    lens = rows["rtx3090", "lens"]
    assert lens.url == "http://192.0.2.10:8100" and lens.health_path == "/healthz"  # argus.port picks; path fixed up
    assert not rows["rtx4060", "ocr"].running


def test_config_peers_win_and_are_validated() -> None:
    d = directory(peers={"nudenet": "http://10.0.0.5:8130/"})
    assert [e.url for e in d.lookup("nudenet", local=True).urls][0] == "http://10.0.0.5:8130"
    with pytest.raises(ValueError, match="http"):
        BrokerConfig.model_validate({**CONFIG, "peers": {"x": "ftp://h"}})
    with pytest.raises(ValueError, match="credentials"):
        BrokerConfig.model_validate({**CONFIG, "peers": {"x": "http://u:p@h"}})


@pytest.mark.parametrize("said", ["ok", "degraded", "starting"])
@pytest.mark.parametrize("contract", [True, False], ids=["contract", "tolerant"])
def test_a_503_is_starting_whatever_its_body_says(said, contract) -> None:
    """cortex answers 503 for "starting" only, so a 503 claiming "ok" is refusing requests and is never read as up."""
    body = {"status": said}
    if contract:
        body |= {"service_version": "1.0", "service": "s", "version": "1", "started_at": "2026-11-23T00:00:00Z"}
    health = read_health(503, body)
    assert (health.status, health.contract, health.error) == ("starting", contract, None)


def test_down_comes_only_from_the_http_status_so_its_error_names_it() -> None:
    """No body makes a 2xx answer down (neither ServiceHealth nor the tolerant read has a "down" status), so the error
    "HTTP n" is always the code that caused it."""
    assert read_health(200, {"status": "down"}).model_dump(include={"status", "error"}) == {
        "status": "ok",
        "error": None,
    }
    assert read_health(502, {"status": "ok"}).model_dump(include={"status", "error"}) == {
        "status": "down",
        "error": "HTTP 502",
    }


def test_read_health_takes_the_contract_and_tolerates_anything_else() -> None:
    # A body that is argus-cortex's ServiceHealth is read through that model.
    full = read_health(
        200,
        {
            "service_version": "1.0",
            "service": "argus-retina",
            "version": "0.3.0",
            "status": "degraded",
            "started_at": "2026-11-23T00:00:00Z",
            "wire": {"infer_version": "1.0"},
            "capabilities": ["nudity"],
            "checks": {"model": {"ok": False, "detail": "loading http://u:p@h/x", "latency_ms": 3.5}},
            "token": "never kept",
        },
    )
    assert full.contract and full.status == "degraded" and full.version == "0.3.0"
    assert full.wire == {"infer_version": "1.0"} and full.capabilities == ("nudity",)
    assert full.checks["model"].latency_ms == 3.5 and "u:p" not in full.checks["model"].detail
    assert "never kept" not in full.model_dump_json()
    # Nearly one (no started_at, a wire value that is not a string): read field by field, and not called a contract.
    near = read_health(
        200,
        {
            "service": "argus-retina",
            "version": "0.3.0",
            "status": "degraded",
            "wire": {"infer_version": "1.0", "bad": 3},
            "capabilities": ["nudity", 7],
            "checks": {"model": {"ok": False, "detail": "loading"}, "junk": "x"},
            "token": "never kept",
        },
    )
    assert not near.contract and near.status == "degraded" and near.version == "0.3.0"
    assert near.wire == {"infer_version": "1.0"} and list(near.checks) == ["model"] and near.capabilities == ("nudity",)
    assert "never kept" not in near.model_dump_json()
    # Another major of the contract is not this contract.
    assert not read_health(200, {**full.model_dump(mode="json"), "service_version": "2.0"}).contract
    assert read_health(200, {"ok": True}).model_dump(include={"status", "contract"}) == {
        "status": "ok",
        "contract": False,
    }
    assert read_health(503, None).status == "starting"
    assert read_health(500, "boom").status == "down"
    assert read_health(None, None, error="ConnectError").status == "down"
    # What is kept from one body is bounded.
    many = read_health(200, {"capabilities": [f"c{i}" for i in range(100)], "wire": {f"k{i}": "1" for i in range(100)}})
    assert len(many.capabilities) == 32 and len(many.wire) == 32


def test_capabilities_as_a_map_list_only_the_names_that_are_on() -> None:
    """#52: argus-cortex 0.16.1 (service_version 1.1) lets capabilities be a map of name to boolean (argus-mint,
    argus-lens). Such a body is still the contract, and the entry keeps a list: the names that are on, sorted."""
    body = {
        "service_version": "1.1",
        "service": "argus-mint",
        "version": "0.3.0",
        "status": "ok",
        "started_at": "2026-11-23T00:00:00Z",
        "capabilities": {"teasers": True, "identity_check": False, "cards": True},
    }
    mapped = read_health(200, body)
    assert mapped.contract and mapped.status == "ok"
    assert mapped.capabilities == ("cards", "teasers")
    assert mapped.model_dump(mode="json")["capabilities"] == ["cards", "teasers"]  # a JSON array on the wire
    assert read_health(200, {**body, "capabilities": {"a": False}}).capabilities == ()
    # The list form, on 1.0 or 1.1, is kept as given.
    for version in ("1.0", "1.1"):
        listed = read_health(200, {**body, "service_version": version, "capabilities": ["tts", "clone"]})
        assert listed.contract and listed.capabilities == ("tts", "clone")
    # A map whose values are not booleans is not the contract; read field by field, only a real true counts.
    loose = read_health(200, {**body, "capabilities": {"b": True, "a": True, "maybe": "yes", "one": 1, "off": False}})
    assert not loose.contract and loose.capabilities == ("a", "b")
    # Bounded in either path, after sorting.
    many = {f"c{i:03}": True for i in range(100)}
    for extra in ({}, {"started_at": None}):
        kept = read_health(200, {**body, **extra, "capabilities": many}).capabilities
        assert kept == tuple(f"c{i:03}" for i in range(32))


def test_a_container_with_a_refused_label_is_skipped_and_logged_once() -> None:
    bad = {
        "rtx3090": [
            *INVENTORIES["rtx3090"],
            c("shouty", (8080, 8200), labels={"argus.peer": "NudeNet"}),
            c("spaced", (8080, 8201), labels={"argus.peer": "ok-name", "argus.health": "/health check"}),
            c("slashed", (8080, 8202), labels={"argus.peer": "../etc"}),
        ],
        "rtx4060": INVENTORIES["rtx4060"],
    }
    d = directory()
    with structlog.testing.capture_logs() as logs:
        d.rebuild(bad)
        d.rebuild(bad)  # the next poll: said once, not on every rebuild
    assert len(d.entries) == 6 and {e.container for e in d.entries}.isdisjoint({"shouty", "spaced", "slashed"})
    refused = [entry for entry in logs if entry["event"] == "directory_label_refused"]
    assert {(entry["container"], tuple(entry["fields"])) for entry in refused} == {
        ("shouty", ("peer",)),
        ("spaced", ("health_path",)),
        ("slashed", ("peer",)),
    }
    assert len(refused) == 3
    # A name no peer can have finds nothing, and does not raise.
    assert d.lookup("NudeNet", local=True) is None and d.lookup("../etc", local=True) is None


def test_a_configured_peer_needs_a_peer_name() -> None:
    with pytest.raises(ValueError, match="not a peer name"):
        BrokerConfig.model_validate({**CONFIG, "peers": {"Nude_Net": "http://10.0.0.5:8130"}})


async def test_probe_and_lookup_order() -> None:
    def svc(request: httpx.Request) -> httpx.Response:
        if request.url.host == "192.0.2.10":
            return httpx.Response(503, json={"status": "starting"})
        return httpx.Response(200, json={"service": "argus-retina", "version": "0.3.0", "status": "ok"})

    d = directory()
    d._client = httpx.AsyncClient(transport=httpx.MockTransport(svc))
    await d.probe()
    found = d.lookup("nudenet", local=True)
    # rtx4060's is healthy, rtx3090's still starting: healthiest first, whatever the node order.
    assert [e.node for e in found.urls] == ["rtx4060", "rtx3090"]
    assert found.urls[0].health.version == "0.3.0"
    assert d.lookup("ocr", local=True).urls == ()  # stopped
    assert d.lookup("a2f", local=True).urls == ()  # loopback only
    # Health survives a rebuild (the next poll's inventories) as long as the entry does.
    d.rebuild(INVENTORIES)
    assert next(e for e in d.entries if e.node == "rtx4060" and e.peer == "nudenet").health.status == "ok"


async def test_health_derived_service_does_not_stick_across_probes() -> None:
    """An entry without an argus.service label (or a config peer) takes service from its latest health, not a stale one."""
    stage = 0

    def svc(request: httpx.Request) -> httpx.Response:
        if stage == 0:
            return httpx.Response(200, json={"service": "svc-v1", "status": "ok"})
        if stage == 1:
            return httpx.Response(200, json={"service": "svc-v2", "status": "ok"})
        return httpx.Response(502, json={"status": "down"})

    d = directory(peers={"cfg-peer": "http://10.0.0.5:8130"})
    d._client = httpx.AsyncClient(transport=httpx.MockTransport(svc))

    def service_of(peer: str, node: str | None) -> str | None:
        return next(e for e in d.entries if e.peer == peer and e.node == node).service

    await d.probe(all_=True)
    assert service_of("nudenet", "rtx4060") == "svc-v1"
    assert service_of("cfg-peer", None) == "svc-v1"
    assert service_of("nudenet", "rtx3090") == "argus-retina"  # label wins over health

    stage = 1
    await d.probe(all_=True)
    assert service_of("nudenet", "rtx4060") == "svc-v2"
    assert service_of("cfg-peer", None) == "svc-v2"
    assert service_of("nudenet", "rtx3090") == "argus-retina"

    stage = 2
    await d.probe(all_=True)
    assert service_of("nudenet", "rtx4060") is None
    assert service_of("cfg-peer", None) is None
    assert service_of("nudenet", "rtx3090") == "argus-retina"


def test_service_discovery_targets() -> None:
    # Keying by peer@node would overwrite a second group for the same peer on one node, and set(groups) would still match.
    found = directory().service_discovery(local=True)
    assert len(found) == 4
    keys = [g["labels"]["argus_peer"] + "@" + g["labels"].get("node", "") for g in found]
    groups = dict(zip(keys, found, strict=True))
    assert set(groups) == {"nudenet@rtx3090", "singguard@rtx3090", "lens@rtx3090", "nudenet@rtx4060"}
    g = groups["lens@rtx3090"]
    assert g["targets"] == ["192.0.2.10:8100"] and g["labels"]["argus_health_path"] == "/healthz"


def test_no_peer_is_called_sd_which_is_the_directorys_own_route() -> None:
    """``GET /directory/sd`` is the Prometheus document, so a peer of that name could never be looked up."""
    d = directory()
    labelled = {
        **INVENTORIES,
        "rtx3090": [*INVENTORIES["rtx3090"], c("diffusion", (8080, 8300), labels={"argus.peer": "sd"})],
    }
    with structlog.testing.capture_logs() as logs:
        d.rebuild(labelled)
        d.rebuild(labelled)
    assert len(d.entries) == 6 and "diffusion" not in {e.container for e in d.entries}
    assert [(e["container"], e["fields"]) for e in logs if e["event"] == "directory_label_refused"] == [
        ("diffusion", ["peer"])
    ]
    with pytest.raises(ValueError, match="peers.sd"):
        BrokerConfig.model_validate(CONFIG | {"peers": {"sd": "http://192.0.2.9:7860"}})


def test_routes(monkeypatch) -> None:
    monkeypatch.delenv("ARGUS_GPU_BROKER_TOKEN", raising=False)
    broker = Broker(BrokerConfig.model_validate(CONFIG))
    broker.directory.rebuild(INVENTORIES)
    with TestClient(create_app(broker=broker, poll=False)) as client:
        assert len(client.get("/directory").json()) == 6
        assert len(client.get("/directory/sd").json()) == 4
        # Lookup decides where work goes: refused while the broker has no caller token, then token-gated.
        assert client.get("/directory/nudenet").status_code == 403
        monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", CALLER)
        assert client.get("/directory/nudenet").status_code == 401
        auth = {"Authorization": f"Bearer {CALLER}"}
        r = client.get("/directory/nudenet", headers=auth)
        assert r.status_code == 200 and [u["node"] for u in r.json()["urls"]] == ["rtx3090", "rtx4060"]
        assert client.get("/directory/nobody", headers=auth).status_code == 404
        assert client.get("/directory/Not_A_Name", headers=auth).status_code == 404  # not found, never a 500


ENTRY_FIELDS = {
    "peer",
    "origin",
    "service",
    "node",
    "container",
    "running",
    "url",
    "reason",
    "health_path",
    "health",
}
HEALTH_FIELDS = {
    "checked_at",
    "status",
    "http_status",
    "contract",
    "service",
    "version",
    "wire",
    "capabilities",
    "checks",
    "error",
}


async def test_the_wire_is_cortexs_models_with_the_fields_vramstoker_served_before(monkeypatch) -> None:
    """#50: /directory and /directory/{peer} serve argus-cortex's models. The JSON keeps every field of vramstoker's own
    models (which these replaced), and the lookup reply gains directory_version."""
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", CALLER)

    def svc(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "service_version": "1.0",
                "service": "argus-retina",
                "version": "0.3.0",
                "status": "ok",
                "started_at": "2026-11-23T00:00:00Z",
                "capabilities": ["nudity"],
                "checks": {"model": {"ok": True}},
            },
        )

    broker = Broker(BrokerConfig.model_validate(CONFIG))
    broker.directory.rebuild(INVENTORIES)
    broker.directory._client = httpx.AsyncClient(transport=httpx.MockTransport(svc))
    await broker.directory.probe()
    with TestClient(create_app(broker=broker, poll=False)) as client:
        reply = client.get("/directory/nudenet", headers={"Authorization": f"Bearer {CALLER}"}).json()
        listing = client.get("/directory").json()
    assert set(reply) == {"directory_version", "peer", "urls"} and reply["directory_version"] == "1.0"
    for entry in (*reply["urls"], *listing):
        assert set(entry) == ENTRY_FIELDS
        DirectoryEntry.model_validate(entry)
    first = reply["urls"][0]
    assert first["origin"] == "label" and first["url"] == "http://192.0.2.10:8130" and first["health_path"] == "/health"
    assert set(first["health"]) == HEALTH_FIELDS
    assert first["health"]["capabilities"] == ["nudity"] and first["health"]["contract"] is True  # a JSON array still
    assert first["health"]["checks"]["model"]["ok"] is True
    # What cortex's client does with it: the first entry for the peer with an absolute http(s) URL.
    parsed = PeerLookup.model_validate(reply)
    assert parsed.peer == "nudenet" and parsed.urls[0].url == "http://192.0.2.10:8130"
    # A stopped entry has no health; an unlabelled service still gets its name from what its health says.
    rows = {(e["node"], e["peer"]): e for e in listing}
    assert rows["rtx4060", "ocr"]["health"] is None
    assert rows["rtx3090", "singguard"]["service"] == "argus-retina"


async def test_only_due_entries_are_probed() -> None:
    from datetime import timedelta

    calls: list[str] = []

    def svc(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"status": "ok"})

    d = directory()
    now = [d._clock()]
    d._clock = lambda: now[0]
    d._client = httpx.AsyncClient(transport=httpx.MockTransport(svc))
    await d.probe()
    first = len(calls)
    assert first == 4  # every reachable, running entry, at once
    await d.probe()
    assert len(calls) == first  # none due yet
    now[0] += timedelta(seconds=d.config.directory_health_s)
    await d.probe()
    assert len(calls) == 2 * first


def test_the_brokers_own_health_reads_as_the_contract() -> None:
    """vramstoker labels itself argus.peer: vramstoker, so its directory reads its own /health."""
    with TestClient(create_app(broker=Broker(BrokerConfig.model_validate(CONFIG)), poll=False)) as client:
        r = client.get("/health")
    own = read_health(r.status_code, r.json())
    assert own.contract and own.service == "argus-iris" and own.wire["directory_version"] == "1.0"
    assert own.status == "degraded" and not own.checks["agents"].ok  # no agent has been polled yet


async def test_the_broker_probes_itself_on_loopback(tmp_path) -> None:
    # A container can't reach itself through its host's published port (Docker hairpin): the broker's own entry is
    # read at 127.0.0.1 and its container port, while the directory still lists the LAN URL for callers.
    me = c("vramstoker-broker", (8120, 8121), labels={"argus.peer": "vramstoker"})
    seen: list[str] = []

    def svc(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.url.host}:{request.url.port}")
        return httpx.Response(200, json={"status": "ok"})

    d = Directory(
        BrokerConfig.model_validate(CONFIG),
        httpx.AsyncClient(transport=httpx.MockTransport(svc)),
        self_id=me.id[:12],  # the hostname fallback: a short id
    )
    d.rebuild({"rtx3090": [me, INVENTORIES["rtx3090"][0]]})
    await d.probe()
    assert sorted(seen) == ["127.0.0.1:8120", "192.0.2.10:8130"]
    vramstoker = next(e for e in d.entries if e.peer == "vramstoker")
    assert vramstoker.url == "http://192.0.2.10:8121" and vramstoker.health.status == "ok"

    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(f"1 2 0:1 /var/lib/docker/containers/{me.id}/hostname /etc/hostname rw - ext4 x rw\n")
    assert own_container_id(str(mountinfo)) == me.id


async def test_one_malformed_health_path_does_not_stop_the_round() -> None:
    d = Directory(
        BrokerConfig.model_validate(CONFIG),
        httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"status": "ok"}))),
    )
    bad = c("bad", (80, 8200), labels={"argus.peer": "bad", "argus.health": "/a\x01b"})
    d.rebuild({"rtx3090": [bad, *INVENTORIES["rtx3090"]]})
    await d.probe()
    health = {e.peer: e.health for e in d.entries}
    assert health["bad"].status == "down" and "InvalidURL" in health["bad"].error
    assert health["nudenet"].status == "ok"


async def test_one_deeply_nested_health_body_does_not_stop_the_round() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.port == 8200:
            return httpx.Response(200, text="[" * 200_000)
        return httpx.Response(200, json={"status": "ok"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    d = Directory(BrokerConfig.model_validate(CONFIG), client)
    d.rebuild({"rtx3090": [c("bad", (80, 8200), labels={"argus.peer": "bad"}), *INVENTORIES["rtx3090"]]})
    await d.probe()
    health = {e.peer: e.health for e in d.entries}
    assert health["bad"].contract is False and health["nudenet"].status == "ok"


async def test_a_rebuild_during_a_probe_drops_results_that_no_longer_apply() -> None:
    d = directory()
    here = {"rtx3090": [c("argus-retina-nudenet-1", (8080, 8130), labels={"argus.peer": "nudenet"})]}
    moved = {"rtx3090": [c("argus-retina-nudenet-1", (8080, 8999), labels={"argus.peer": "nudenet"})]}

    async def probe_then(after: dict) -> None:
        def svc(request: httpx.Request) -> httpx.Response:
            d.rebuild(after)
            return httpx.Response(200, json={"status": "ok"})

        d._health.clear()
        d.rebuild(here)
        d._client = httpx.AsyncClient(transport=httpx.MockTransport(svc))
        await d.probe()

    await probe_then({})  # gone: its health does not come back
    assert d.entries == [] and d._health == {}
    await probe_then(moved)  # same container, another port: the old address's answer says nothing about it
    assert d.entries[0].url.endswith(":8999") and d.entries[0].health is None
    await probe_then(here)  # rebuilt, unchanged: the live entry gets the result
    assert d.entries[0].health.status == "ok"


@pytest.mark.parametrize(
    "labels",
    [{"argus.peer": "nudenet"}, {"argus.peer": "nudenet", "argus.health": "/healthz"}],
    ids=["port", "health-path"],
)
async def test_a_re_addressed_entry_drops_its_old_health_and_is_probed_next(labels) -> None:
    # A container recreated under the same name at another port or health path: the old address's answer says nothing
    # about the new one, so it is unread (not ranked by it) and due on the next probe.
    seen: list[str] = []

    def svc(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.url.port}{request.url.path}")
        return httpx.Response(200, json={"status": "ok"})

    d = Directory(BrokerConfig.model_validate(CONFIG), httpx.AsyncClient(transport=httpx.MockTransport(svc)))
    d.rebuild({"rtx3090": [c("argus-retina-nudenet-1", (8080, 8130), labels={"argus.peer": "nudenet"})]})
    await d.probe()
    assert d.entries[0].health.status == "ok"
    d.rebuild(
        {
            "rtx3090": [
                c("argus-retina-nudenet-1", (8080, 8999 if "argus.health" not in labels else 8130), labels=labels)
            ]
        }
    )
    assert d.entries[0].health is None
    await d.probe()
    assert len(seen) == 2 and d.entries[0].health.status == "ok"
    d.rebuild(
        {
            "rtx3090": [
                c("argus-retina-nudenet-1", (8080, 8999 if "argus.health" not in labels else 8130), labels=labels)
            ]
        }
    )
    assert d.entries[0].health.status == "ok"  # unchanged: kept


async def test_a_loopback_only_publish_is_served_to_callers_on_loopback_only(monkeypatch) -> None:
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", CALLER)
    node = {"agent_url": "http://127.0.0.1:9110", "same_machine": True}
    config = BrokerConfig.model_validate({"nodes": {"local": node}})
    broker = Broker(config)
    lens = c("lens", (8100, 8100), labels={"argus.peer": "lens"}, ips=["127.0.0.1"])
    broker.directory.rebuild({"local": [lens]})
    app = create_app(config, broker=broker)
    auth = {"Authorization": f"Bearer {CALLER}"}
    here = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    assert here.get("/directory/lens", headers=auth).json()["urls"][0]["url"] == "http://127.0.0.1:8100"
    assert [g["targets"] for g in here.get("/directory/sd", headers=auth).json()] == [["127.0.0.1:8100"]]
    away = TestClient(app, base_url="http://192.0.2.1", client=("192.0.2.50", 50000))
    assert away.get("/directory/lens", headers=auth).status_code == 404
    assert away.get("/directory/sd", headers=auth).json() == []


async def test_one_unreadable_reply_does_not_stop_the_round_for_the_others(monkeypatch) -> None:
    from vramstoker.broker import directory as module

    real = module.read_health

    def read(status: int, body: object):
        if isinstance(body, dict) and body.get("service") == "broken":
            raise RuntimeError("a body nobody thought of")
        return real(status, body)

    def svc(request: httpx.Request) -> httpx.Response:
        name = "broken" if request.url.host == "192.0.2.10" else "argus-retina"
        return httpx.Response(200, json={"service": name, "version": "1", "status": "ok"})

    monkeypatch.setattr(module, "read_health", read)
    d = directory()
    d._client = httpx.AsyncClient(transport=httpx.MockTransport(svc))
    await d.probe()
    health = {e.node: e.health for e in d.entries if e.peer == "nudenet"}
    assert health["rtx4060"].version == "1"
    assert health["rtx3090"].status == "ok" and health["rtx3090"].version is None  # its HTTP status still counts


def test_a_lone_surrogate_in_a_reply_can_still_be_served() -> None:
    """JSON allows it, UTF-8 does not: kept as it came, no answer that lists the service could be sent."""
    bad = "x\ud800"
    body = {"service": bad, "version": bad, "status": "ok", "capabilities": [bad], "wire": {bad: bad}}
    body["checks"] = {bad: {"ok": True, "detail": bad}}
    read_health(200, body).model_dump_json()
