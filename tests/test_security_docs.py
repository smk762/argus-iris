"""Security notes operators rely on. The sentences are the contract these pages make."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_cuda_visible_devices_is_paired_with_pci_bus_order() -> None:
    text = (ROOT / "docs" / "compatibility.md").read_text()
    assert "CUDA_DEVICE_ORDER=PCI_BUS_ID" in text
    assert "CUDA_VISIBLE_DEVICES" in text


def test_agent_reads_are_not_an_open_snapshot_for_prometheus() -> None:
    """DESIGN.md must not offer an unauthenticated /snapshot as the Prometheus scrape."""
    text = (ROOT / "DESIGN.md").read_text()
    assert "reads (`/snapshot`, `/metrics`, `/health`) need no token" not in text
    assert "monitoring network" in text
    assert "loopback proxy" in text
    assert "Prometheus scrapes `/metrics`" in text
    assert "behind the broker→agent token" in text


def test_lan_bind_names_open_reads_and_token_gated_config_and_containers() -> None:
    """VRAMSTOKER_BIND=0.0.0.0 must say which reads are open, and that config and container listings are not."""
    text = (ROOT / "docs" / "install.md").read_text()
    start = text.index('echo "VRAMSTOKER_BIND=0.0.0.0"')
    section = text[start : text.index("## Without Docker", start)]
    open_reads = section.split("need no token", 1)[1].split(".", 1)[0]
    tokens = {tok.strip() for tok in re.split(r"[,`]", open_reads)}
    for path in (
        "/health",
        "/nodes",
        "/residents",
        "/services",
        "/leases",
        "/queue",
        "/events",
        "/directory",
        "/directory/sd",
        "/metrics",
    ):
        assert f"GET {path}" in tokens, path
    assert "dashboard's files" in open_reads
    assert "GET /config" not in open_reads
    assert "GET /containers/json" not in open_reads
    assert "labelled containers" in section
    assert "peer addresses" in section
    assert "GET /config" in section
    assert "caller token" in section
    assert "GET /containers/json" in section
    assert "GET /snapshot" in section
    assert "broker→agent token" in section


def test_the_docker_socket_is_described_as_root_equivalent() -> None:
    text = (ROOT / "docs" / "compatibility.md").read_text()
    assert "host-root-equivalent" in text
    assert "The allowlist is not a security boundary." in text
    assert "rootless Podman" in text


def test_the_home_assistant_guide_says_the_token_needs_a_trusted_link() -> None:
    text = (ROOT / "docs" / "home-assistant.md").read_text()
    assert "TLS" in text
    assert "Plain HTTP" in text


def test_the_home_assistant_sensors_degrade_when_the_node_is_missing() -> None:
    # A missing gpu0 node makes `first` return Undefined; `.gpu` on that raises in Jinja, so every
    # gpu0 lookup needs a default, and the availability guard must read `.get('gpu')`: on `{}`,
    # `.gpu` is Undefined and `Undefined is not none` is true, which would keep the sensor available.
    text = (ROOT / "docs" / "home-assistant.md").read_text()
    lookups = text.count("selectattr('name', 'eq', 'gpu0') | first")
    assert lookups > 0
    assert text.count("selectattr('name', 'eq', 'gpu0') | first | default({})") == lookups
    assert "| first | default({})).get('gpu') is not none" in text
    assert ").gpu is not none" not in text


def test_design_documents_fail_open_does_not_hold_for_auth_failures() -> None:
    """DESIGN.md documents that auth misconfiguration is a hard failure that stops GPU jobs."""
    text = (ROOT / "DESIGN.md").read_text()
    assert "fail-open guarantee does not hold for auth failures" in text
    assert "auth misconfiguration is" in text and "hard failure" in text
    assert "stops GPU jobs" in text


def _words(path: str) -> str:
    return " ".join((ROOT / path).read_text().split())


def test_ingress_says_the_direct_port_is_not_protected() -> None:
    text = _words("docs/operating.md")
    ingress = text[text.index("`VRAMSTOKER_INGRESS=1` is for") : text.index("`VRAMSTOKER_PAIRING_URL` is")]
    assert "safe only while the proxy is the one way to reach the broker's port" in ingress
    assert "`VRAMSTOKER_ALLOWED_HOSTS`" in ingress and "session storage" in ingress
    pairing = text[text.index("### Pairing a GPU machine") : text.index("### Adding services and nodes")]
    assert (
        "directly reachable with `VRAMSTOKER_INGRESS=1` set" in pairing
        and "has no setting that narrows this" in pairing
    )


def test_pairing_offers_one_lan_address_before_every_interface() -> None:
    text = _words("docs/operating.md")
    pairing = text[text.index("### Pairing a GPU machine") : text.index("### Adding services and nodes")]
    assert pairing.index("VRAMSTOKER_BIND=<this machine's LAN address>") < pairing.index("VRAMSTOKER_BIND=0.0.0.0")
    assert "`ARGUS_PLAIN_HTTP_KEY_HOSTS=<that address>:8120`" in pairing
    assert "allow port 8120 only from the GPU machine's address" in pairing


def test_the_pairing_adr_says_which_tokens_count_as_generated() -> None:
    adr = _words("docs/adr/0019-the-operator-pairs-an-agent-with-one-command.md")
    assert "A token someone writes there by hand counts as generated and is returned" in adr


def test_operating_says_an_upgrade_approves_only_the_saved_lease_targets() -> None:
    text = _words("docs/operating.md")
    assert "with the lease targets they were saved with; a target claimed after that needs an operator" in text


def test_operating_names_the_token_file_release_once() -> None:
    """The minimum release that reads the agent token file is stated in one place."""
    text = (ROOT / "docs" / "operating.md").read_text()
    token = text[text.index("### The agent's token") : text.index("### Leases")]
    assert "The agent reads this file from 0.7.0." in token
    assert "set `VRAMSTOKER_TAG` to 0.7.0 or later" in token
    fleet = text[text.index("### Deploying a fleet by hand") : text.index("### Octopus Deploy")]
    assert "0.7.0 or later" not in fleet
    assert "The agent's token" in fleet
    adding = text[text.index("### Adding a service or a GPU host") : text.index("### Pairing a GPU machine")]
    assert "[agent token](#the-agents-token)" in adding


def test_the_read_surface_says_how_to_recover_a_lost_lease_event() -> None:
    text = _words("docs/read-surface.md")
    assert "A lost `lease` event is not sent again" in text and "Read `GET /leases` every few minutes" in text


def test_the_design_says_what_holds_for_registrations_resumes_and_stalls() -> None:
    text = _words("DESIGN.md")
    assert "Vramstoker sends a registered service nothing, that token included, until an operator approves" in text
    assert "What stays open until tenants have a credential each" in text
    assert "A resumed lease is granted without admission" in text and "admits nothing new there until" in text
    assert "`lease_stall_reclaim` is off by default" in text and "it ends the lease's protection" in text
    assert "but never above either ceiling: a window matches on the tenant name the caller sends" in text


def test_the_sleep_adr_requires_confining_vllm_dev_mode() -> None:
    adr = _words("docs/adr/0031-put-a-vllm-or-sglang-to-sleep-only-where-asked-and-wake-it-for-a-lease.md")
    decision = adr[adr.index("## Decision") : adr.index("## Consequences")]
    assert "VLLM_SERVER_DEV_MODE=1" in decision
    assert "without checking `--api-key`" in decision
    assert "bind the server to a loopback or private interface" in decision
    assert "front it with an authenticating reverse proxy" in decision
    assert "does not refuse `evict_by: sleep` on its own" in decision
    consequences = adr[adr.index("## Consequences") : adr.index("## Sources")]
    assert "cannot enforce the required bind or proxy mitigation" in consequences
