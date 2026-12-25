"""The broker behind a path-prefix proxy (Home Assistant ingress, #156, ADR-0017).

The proxy here does what the Supervisor's does: it strips its prefix and passes ``Host``, ``Origin`` and
``Authorization`` through unchanged. ``VRAMSTOKER_INGRESS`` is the opt-in; without it nothing differs from before.
"""

from __future__ import annotations

import re
from importlib import resources
from urllib.parse import urljoin

import pytest
from fastapi.testclient import TestClient
from test_broker import CONFIG, network

from vramstoker.broker.config import BrokerConfig
from vramstoker.broker.state import Broker
from vramstoker.server.app import create_app

PREFIX = "/api/hassio_ingress/abc123"
HA = "http://homeassistant.local:8123"
UI = resources.files("vramstoker") / "ui"


def behind_prefix(app):  # noqa: ANN001, ANN201
    async def proxy(scope, receive, send) -> None:  # noqa: ANN001
        if scope["type"] == "http":
            assert scope["path"].startswith(PREFIX + "/"), f"{scope['path']} escaped the ingress prefix"
            path = scope["path"][len(PREFIX) :]
            scope = {**scope, "path": path, "raw_path": path.encode()}
        await app(scope, receive, send)

    return proxy


def client(monkeypatch: pytest.MonkeyPatch, *, ingress: bool) -> TestClient:
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    monkeypatch.setenv("VRAMSTOKER_OPERATOR_TOKEN", "op")
    if ingress:
        monkeypatch.setenv("VRAMSTOKER_INGRESS", "1")
    else:
        monkeypatch.delenv("VRAMSTOKER_INGRESS", raising=False)
    broker = Broker(BrokerConfig.model_validate(CONFIG), client=network())
    return TestClient(behind_prefix(create_app(broker=broker, poll=False)), base_url=HA)


def test_the_dashboard_and_every_route_it_reads_stay_under_the_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    with client(monkeypatch, ingress=True) as c:
        root = c.get(PREFIX + "/", follow_redirects=False)
        assert root.status_code == 307 and root.headers["location"] == "ui/"
        page = c.get(PREFIX + "/")  # follows the redirect; the proxy asserts it stayed under the prefix
        assert str(page.url) == f"{HA}{PREFIX}/ui/" and "<title>" in page.text
        # Every file the page names is relative, and is served.
        refs = re.findall(r'(?:src|href)="([^"#]+)"', page.text)
        local = [r for r in refs if not re.match(r"[a-z]+:", r)]
        assert local and not [r for r in local if r.startswith("/")]
        for ref in local:
            assert c.get(urljoin(str(page.url), ref)).status_code == 200, ref
        # The scripts build API URLs as "../<route>" from the page (app.js and manage.js `api`).
        for script in ("app.js", "manage.js"):
            assert "new URL(`../${path}`, location.href)" in (UI / script).read_text()
        for route in ("health", "config", "nodes", "services", "registry", "directory", "leases", "policy"):
            auth = {"Authorization": "Bearer tok"}
            assert c.get(urljoin(str(page.url), f"../{route}"), headers=auth).status_code == 200, route
        assert c.get(f"{PREFIX}/health").json()["ingress"] is True


def test_the_scripts_name_no_absolute_path() -> None:
    """A fetch or link to "/x" would leave the prefix. Paths in prose (help text, comments) are not requests."""
    for script in ("app.js", "manage.js", "token.js"):
        src = (UI / script).read_text()
        assert not re.findall(
            r"""(?:fetch|EventSource|new URL|XMLHttpRequest\.open|Request|window\.open)\(\s*["'`]/""", src
        ), script
        assert not re.findall(r"""(?:href|src|action)\s*=\s*["'`]/""", src), script


def test_ingress_lets_a_same_host_write_through_and_still_needs_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    same_host = {"Origin": HA}  # the browser sends Home Assistant's own origin; Host is the same host
    with client(monkeypatch, ingress=True) as c:
        warm = f"{PREFIX}/services/nope/warm"
        # Past the guard, and no further: the token is still what opens the route.
        assert c.post(warm, headers=same_host).status_code == 401
        assert c.post(warm, headers={**same_host, "Authorization": "Bearer wrong"}).status_code == 401
        assert c.post(warm, headers={**same_host, "Authorization": "Bearer tok"}).status_code == 404  # no such service
        assert c.get(f"{PREFIX}/operator", headers={"Authorization": "Bearer tok"}).status_code == 401
        put = c.put(f"{PREFIX}/operator/nodes/n1", json={"agent_url": "http://n1:9110"}, headers=same_host)
        assert put.status_code == 401
        # The one route outside /operator whose token is the operator's (ADR-0020): a proxy must not add the caller's.
        node = f"{PREFIX}/nodes/nope"
        assert c.delete(node, headers={**same_host, "Authorization": "Bearer tok"}).status_code == 401
        assert c.delete(node, headers={**same_host, "Authorization": "Bearer op"}).status_code == 404  # no such node
        # Another site is refused before the token is looked at, as without ingress.
        cross = c.post(warm, headers={"Origin": "http://evil.example", "Authorization": "Bearer tok"})
        assert cross.status_code == 403 and "cross-site" in cross.text
        # A reverse proxy in front of Home Assistant that rewrites Host says where the browser sent it.
        fronted = {"Origin": "https://ha.example.org", "X-Forwarded-Host": "ha.example.org", "Host": "10.0.0.2:8123"}
        assert c.post(warm, headers={**fronted, "Authorization": "Bearer tok"}).status_code == 404


def test_without_ingress_nothing_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    with client(monkeypatch, ingress=False) as c:
        warm = f"{PREFIX}/services/nope/warm"
        assert c.get(f"{PREFIX}/health").json()["ingress"] is False
        # A same-host write under a DNS name is still refused (DNS rebinding), token or not.
        named = c.post(warm, headers={"Origin": HA, "Authorization": "Bearer tok"})
        assert named.status_code == 403 and "cross-site" in named.text
        # Under an IP literal it passes, as before; so does a client that sends no Origin.
        ip = {"Origin": "http://192.168.1.5:8123", "Host": "192.168.1.5:8123", "Authorization": "Bearer tok"}
        assert c.post(warm, headers=ip).status_code == 404
        assert c.post(warm, headers={"Authorization": "Bearer tok"}).status_code == 404


@pytest.mark.parametrize(
    ("value", "told"),
    [
        (None, None),
        ("", None),
        ("192.0.2.4:8120", None),
        ("http://192.0.2.4:8120/", "http://192.0.2.4:8120"),
        ("none", "none"),
        ("http://user:secret@192.0.2.4:8120/", "http://192.0.2.4:8120"),
        ("https://user:secret@broker.example:8120", "https://broker.example:8120"),
        ("http://user:secret@", None),
        # A bare scheme, or a scheme whose authority is only slashes, a query or a fragment, is not an address.
        ("http://", None),
        ("https://", None),
        ("http:///", None),
        ("http:////", None),
        ("http:///broker", None),
        ("https://?token=1", None),
        ("http://#pair", None),
    ],
)
def test_health_tells_the_dashboard_the_pairing_address(monkeypatch: pytest.MonkeyPatch, value, told) -> None:
    if value is None:
        monkeypatch.delenv("VRAMSTOKER_PAIRING_URL", raising=False)
    else:
        monkeypatch.setenv("VRAMSTOKER_PAIRING_URL", value)
    with client(monkeypatch, ingress=True) as c:
        body = c.get(f"{PREFIX}/health").json()
        assert body["pairing_url"] == told
        dumped = str(body)
        assert "secret" not in dumped
        assert "user:secret" not in dumped
