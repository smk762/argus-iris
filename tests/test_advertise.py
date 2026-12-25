"""Zeroconf advertising (#157, ADR-0018): opt-in, never on loopback, and never a token on the network."""

from __future__ import annotations

import asyncio
import sys

import pytest
from fastapi.testclient import TestClient
from test_broker import CONFIG, network
from typer.testing import CliRunner

import vramstoker
from vramstoker.broker import advertise
from vramstoker.broker.advertise import Advertisement, Advertiser, plan, txt_records
from vramstoker.broker.config import BrokerConfig
from vramstoker.broker.state import Broker
from vramstoker.cli import app as cli
from vramstoker.read_surface import READ_SURFACE_VERSION
from vramstoker.server.app import create_app

SECRETS = {
    "ARGUS_GPU_BROKER_TOKEN": "caller-secret-value",
    "VRAMSTOKER_OPERATOR_TOKEN": "operator-secret-value",
    "VRAMSTOKER_AGENT_TOKEN": "agent-secret-value",
}


class FakeZeroconf:
    """Stands in for AsyncZeroconf: records what would have gone to the network."""

    made: list[FakeZeroconf] = []

    def __init__(self, **kwargs) -> None:  # noqa: ANN003
        self.kwargs = kwargs
        self.registered: list = []
        self.unregistered: list = []
        self.closed = False
        FakeZeroconf.made.append(self)

    async def async_register_service(self, info, **_kwargs) -> None:  # noqa: ANN001, ANN003
        self.registered.append(info)

    async def async_unregister_service(self, info):  # noqa: ANN001, ANN201
        async def goodbye() -> None:
            self.unregistered.append(info)  # only once the returned task has been awaited

        return asyncio.ensure_future(goodbye())

    async def async_close(self) -> None:
        self.closed = True


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> type[FakeZeroconf]:
    FakeZeroconf.made = []
    monkeypatch.setattr("zeroconf.asyncio.AsyncZeroconf", FakeZeroconf)
    monkeypatch.setattr(advertise, "primary_address", lambda: "192.0.2.7")
    return FakeZeroconf


def test_off_unless_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VRAMSTOKER_ZEROCONF", raising=False)
    assert plan("0.0.0.0", 8120) is None  # noqa: S104
    monkeypatch.setenv("VRAMSTOKER_ZEROCONF", "0")
    assert plan("0.0.0.0", 8120) is None  # noqa: S104


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.53", "localhost", "::1"])
def test_never_on_a_loopback_address(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    monkeypatch.setenv("VRAMSTOKER_ZEROCONF", "1")
    assert plan(host, 8120) is None


def test_the_name_is_the_host_name_unless_one_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VRAMSTOKER_ZEROCONF", "1")
    monkeypatch.setattr("socket.gethostname", lambda: "gpubox.lan")
    assert plan("192.0.2.7", 8121) == Advertisement(name="gpubox", port=8121, host="192.0.2.7")
    monkeypatch.setenv("VRAMSTOKER_ZEROCONF_NAME", "garage")
    assert plan("0.0.0.0", 8120).name == "garage"  # noqa: S104


def test_the_txt_records_are_three_and_carry_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    records = txt_records("garage")
    assert records == {
        "version": vramstoker.__version__,
        "read_surface_version": READ_SURFACE_VERSION,
        "name": "garage",
    }


async def test_what_reaches_the_network_is_the_port_and_those_records(
    monkeypatch: pytest.MonkeyPatch, fake: type[FakeZeroconf]
) -> None:
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    advertiser = Advertiser(Advertisement(name="garage", port=8120, host="0.0.0.0"))  # noqa: S104
    await advertiser.start()
    (zc,) = fake.made
    # Under its own type, and under the one it had as argus-iris for clients that still browse for that (ADR-0033).
    assert [info.name for info in zc.registered] == ["garage._vramstoker._tcp.local.", "garage._argus-iris._tcp.local."]
    assert zc.kwargs == {"interfaces": ["192.0.2.7"]}
    for info in zc.registered:
        assert info.name == f"garage.{info.type}"
        assert info.port == 8120
        assert info.parsed_addresses() == ["192.0.2.7"]  # the default route's, not every Docker bridge
        assert info.decoded_properties == txt_records("garage")
        sent = repr((info.name, info.server, info.text, info.properties))
        assert not any(value in sent for value in SECRETS.values())

    await advertiser.stop()
    assert zc.unregistered == zc.registered and zc.closed


async def test_one_address_is_advertised_on_that_interface_only(fake: type[FakeZeroconf]) -> None:
    advertiser = Advertiser(Advertisement(name="garage", port=8120, host="192.0.2.9"))
    await advertiser.start()
    (zc,) = fake.made
    assert zc.kwargs == {"interfaces": ["192.0.2.9"]}
    assert zc.registered[0].parsed_addresses() == ["192.0.2.9"]


async def test_a_machine_with_no_route_advertises_nothing(
    monkeypatch: pytest.MonkeyPatch, fake: type[FakeZeroconf]
) -> None:
    monkeypatch.setattr(advertise, "primary_address", lambda: None)
    await Advertiser(Advertisement(name="garage", port=8120, host="0.0.0.0")).start()  # noqa: S104
    assert fake.made == []


async def test_a_failure_to_advertise_does_not_stop_the_broker(
    monkeypatch: pytest.MonkeyPatch, fake: type[FakeZeroconf]
) -> None:
    async def refuse(self, info, **_kwargs) -> None:  # noqa: ANN001, ANN003
        raise OSError("no multicast here")

    monkeypatch.setattr(fake, "async_register_service", refuse)
    advertiser = Advertiser(Advertisement(name="garage", port=8120, host="0.0.0.0"))  # noqa: S104
    await advertiser.start()
    assert fake.made[0].closed
    await advertiser.stop()


async def test_a_cancelled_start_releases_the_zeroconf_it_made(
    monkeypatch: pytest.MonkeyPatch, fake: type[FakeZeroconf]
) -> None:
    registering = asyncio.Event()

    async def hang(self, info, **_kwargs) -> None:  # noqa: ANN001, ANN003
        registering.set()
        await asyncio.Event().wait()  # the network never answers: the broker's shutdown cancels start()

    monkeypatch.setattr(fake, "async_register_service", hang)
    advertiser = Advertiser(Advertisement(name="garage", port=8120, host="0.0.0.0"))  # noqa: S104
    task = asyncio.ensure_future(advertiser.start())
    await registering.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake.made[0].closed  # the sockets and background tasks are released, not left for a stop() that never comes


async def test_without_the_extra_the_broker_runs_unadvertised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "zeroconf", None)  # import zeroconf now raises ImportError
    advertiser = Advertiser(Advertisement(name="garage", port=8120, host="0.0.0.0"))  # noqa: S104
    await advertiser.start()
    await advertiser.stop()


def test_the_broker_advertises_while_it_runs(fake: type[FakeZeroconf]) -> None:
    broker = Broker(BrokerConfig.model_validate(CONFIG), client=network())
    ad = Advertisement(name="garage", port=8120, host="0.0.0.0")  # noqa: S104
    with TestClient(create_app(broker=broker, poll=False, advertise=ad)) as client:
        assert client.get("/health").status_code == 200
        (zc,) = fake.made
        assert len(zc.registered) == 2 and not zc.closed
    assert zc.unregistered == zc.registered and zc.closed


def test_a_broker_not_asked_to_advertises_nothing(fake: type[FakeZeroconf]) -> None:
    broker = Broker(BrokerConfig.model_validate(CONFIG), client=network())
    with TestClient(create_app(broker=broker, poll=False)) as client:
        assert client.get("/health").status_code == 200
    assert fake.made == []


@pytest.mark.parametrize(
    ("env", "host", "advertised"),
    [
        ({}, "0.0.0.0", False),
        ({"VRAMSTOKER_ZEROCONF": "1"}, "127.0.0.1", False),
        ({"VRAMSTOKER_ZEROCONF": "1"}, "0.0.0.0", True),
    ],  # noqa: S104
)
def test_serve_advertises_only_when_asked_and_reachable(
    tmp_path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str], host: str, advertised: bool
) -> None:
    config = tmp_path / "vramstoker.yaml"
    config.write_text("nodes: {}\n")
    monkeypatch.delenv("VRAMSTOKER_ZEROCONF", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    seen: list = []
    monkeypatch.setattr("vramstoker.server.app.create_app", lambda *_a, **kwargs: seen.append(kwargs.get("advertise")))
    monkeypatch.setattr("uvicorn.run", lambda *_a, **_k: None)
    result = CliRunner().invoke(cli, ["serve", "--config", str(config), "--host", host, "--port", "8123"])
    assert result.exit_code == 0, result.output
    assert (seen[0] is not None) is advertised
    if advertised:
        assert seen[0].port == 8123 and seen[0].host == host
    assert advertise.SERVICE_TYPE == "_vramstoker._tcp.local."


def test_a_failing_advertiser_still_closes_the_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = Broker(BrokerConfig.model_validate(CONFIG), client=network())
    closed = {"n": 0}
    original = broker.aclose

    async def closing() -> None:
        closed["n"] += 1
        await original()

    broker.aclose = closing  # type: ignore[method-assign]

    async def boom(self) -> None:  # noqa: ANN001
        raise OSError("no multicast")

    monkeypatch.setattr(Advertiser, "start", boom)
    ad = Advertisement(name="garage", port=8120, host="0.0.0.0")  # noqa: S104
    with pytest.raises(OSError, match="no multicast"), TestClient(create_app(broker=broker, poll=True, advertise=ad)):
        pass
    assert closed["n"] == 1
