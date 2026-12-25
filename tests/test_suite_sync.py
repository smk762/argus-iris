"""Vramstoker's Kind, Port and suite ownership stay aligned with argus-cortex's SUITE.md.

Kind is `.copier-answers.yml`'s `has_server` flag: true is a `service`. The broker port is the default
on `vramstoker serve`, the agent port the default on `vramstoker agent`, and the compose files,
announcement default and `EXPOSE` that publish those ports name the same numbers. SUITE.md writes
the pair as ``8120 (agent 9110)``. A "Need it? Use it" row belongs to vramstoker when its Use cell names
``**vramstoker**``, or one of the names SUITE.md used before the rename (``**iris**``, ``**argus-iris**``). Leases and the resident contract are cortex's rows, so vramstoker owns
none; ``DECLARED_OWNED_NEEDS`` is that list.

argus-cortex's wheel packages ``src/argus_cortex`` only, and this repo does not vendor SUITE.md
(a test must not read a sibling checkout). The text is taken from the installed distribution when
a wheel bundles the file, and otherwise fetched from ``dev``. A fetch that cannot connect skips.
"""

from __future__ import annotations

import ast
import re
import urllib.error
import urllib.request
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
CORTEX_SUITE_URL = "https://raw.githubusercontent.com/smk762/argus-cortex/dev/SUITE.md"

# Need cells of the "Need it? Use it" rows whose Use cell names vramstoker. Empty: callers are sent to
# argus_cortex.gpu and argus_cortex.admin_evict, not to vramstoker.
DECLARED_OWNED_NEEDS: tuple[str, ...] = ()

# SUITE.md called this repo argus-iris until the rename (ADR-0033): its row and Use cells are read under either name.
SUITE_NAMES = ("vramstoker", "argus-iris")
_OWNER = re.compile(r"\*\*(vramstoker|iris|argus-iris)\*\*")
_SEPARATOR = re.compile(r"\s*\|(?:\s*:?-+:?\s*\|)+\s*")
_ENV_DEFAULT = re.compile(r"\$\{[A-Z0-9_]+:-(\d+)\}")


def _int_from(node: ast.AST | None) -> int | None:
    """An int default: a literal, ``Field``/``Option``'s first argument, or ``env(name, default)``."""
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return None
        if isinstance(node.value, int):
            return node.value
        if isinstance(node.value, str) and node.value.isascii() and node.value.isdigit():
            return int(node.value)
        return None
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    if isinstance(func, ast.Name):
        name = func.id
    elif isinstance(func, ast.Attribute):
        name = func.attr
    else:
        return None
    if name == "env" and len(node.args) >= 2:
        return _int_from(node.args[1])
    if name in {"int", "Option", "Field"} and node.args:
        return _int_from(node.args[0])
    return None


def _tree(path: Path) -> ast.AST:
    return ast.parse((ROOT / path).read_text(encoding="utf-8"))


def _function_default(path: Path, fn: str, param: str) -> int:
    found: list[int | None] = []
    for node in _tree(path).body:
        if not isinstance(node, ast.FunctionDef) or node.name != fn:
            continue
        args = node.args.args
        defaults = node.args.defaults
        offset = len(args) - len(defaults)
        for index, arg in enumerate(args):
            if arg.arg == param and index >= offset:
                found.append(_int_from(defaults[index - offset]))
    values = [v for v in found if v is not None]
    assert len(values) == 1, f"{path} {fn}({param}) default is {found}"
    return values[0]


def _class_attr(path: Path, class_name: str, attr: str) -> int:
    for node in _tree(path).body:
        if not isinstance(node, ast.ClassDef) or node.name != class_name:
            continue
        for stmt in node.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.target.id == attr:
                value = _int_from(stmt.value)
                assert value is not None, f"{path} {class_name}.{attr} default is not an int"
                return value
    raise AssertionError(f"{path} has no {class_name}.{attr}")


def _from_env_port(path: Path, class_name: str) -> int:
    for node in _tree(path).body:
        if not isinstance(node, ast.ClassDef) or node.name != class_name:
            continue
        for stmt in node.body:
            if not isinstance(stmt, ast.FunctionDef) or stmt.name != "from_env":
                continue
            found = [
                _int_from(kw.value)
                for child in ast.walk(stmt)
                if isinstance(child, ast.Call)
                for kw in child.keywords
                if kw.arg == "port"
            ]
            values = [v for v in found if v is not None]
            assert len(values) == 1, f"{path} {class_name}.from_env port default is {found}"
            return values[0]
    raise AssertionError(f"{path} has no {class_name}.from_env")


def _compose(rel: str) -> dict:
    loaded = yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))
    assert isinstance(loaded, dict) and isinstance(loaded.get("services"), dict), rel
    return loaded["services"]


def _container_port(spec: dict, rel: str) -> int:
    ports = spec.get("ports") or []
    assert len(ports) == 1, f"{rel} publishes {ports}"
    entry = ports[0]
    if isinstance(entry, dict):
        return int(entry["target"])
    container = str(entry).rsplit(":", 1)[-1]
    assert container.isdigit(), f"{rel} port {entry!r}"
    return int(container)


def _label_port(spec: dict, rel: str) -> int:
    raw = spec["labels"]["argus.port"]
    assert str(raw).isdigit(), f"{rel} argus.port is {raw!r}"
    return int(raw)


def _env_default(spec: dict, key: str, rel: str) -> int:
    match = _ENV_DEFAULT.fullmatch(str(spec["environment"][key]).strip())
    assert match, f"{rel} {key} is {spec['environment'][key]!r}"
    return int(match.group(1))


def _agreed(label: str, found: dict[str, int]) -> int:
    assert len(set(found.values())) == 1, f"{label} declarations disagree: {found}"
    return next(iter(found.values()))


def _declared_kind() -> str:
    """``has_server: true`` is the template's declaration that this package is a service."""
    answers = yaml.safe_load((ROOT / ".copier-answers.yml").read_text(encoding="utf-8"))
    assert isinstance(answers, dict), ".copier-answers.yml"
    return "service" if answers.get("has_server") is True else "library"


def _declared_ports() -> tuple[int, int]:
    cli = Path("src/vramstoker/cli.py")
    agent = Path("src/vramstoker/agent/app.py")
    server = Path("src/vramstoker/server/app.py")
    broker_compose = "deploy/broker.compose.yaml"
    agent_compose = "deploy/agent.compose.yaml"
    staging = "deploy/broker.staging.compose.yaml"
    standalone = "deploy/standalone/compose.yaml"
    broker_spec = _compose(broker_compose)["vramstoker"]
    agent_spec = _compose(agent_compose)["vramstoker-agent"]
    staging_spec = _compose(staging)["vramstoker-staging"]
    standalone_services = _compose(standalone)
    broker = _agreed(
        "broker port",
        {
            "cli serve": _function_default(cli, "serve", "port"),
            f"{broker_compose} argus.port": _label_port(broker_spec, broker_compose),
            f"{broker_compose} container": _container_port(broker_spec, broker_compose),
            f"{staging} container": _container_port(staging_spec, staging),
            f"{standalone} VRAMSTOKER_PORT": _env_default(standalone_services["broker"], "VRAMSTOKER_PORT", standalone),
        },
    )
    agent_port = _agreed(
        "agent port",
        {
            "cli agent": _function_default(cli, "agent", "port"),
            "AgentSettings.port": _class_attr(agent, "AgentSettings", "port"),
            "AgentSettings.from_env": _from_env_port(agent, "AgentSettings"),
            "NodeAnnouncement.port": _class_attr(server, "NodeAnnouncement", "port"),
            f"{agent_compose} argus.port": _label_port(agent_spec, agent_compose),
            f"{agent_compose} container": _container_port(agent_spec, agent_compose),
            f"{standalone} VRAMSTOKER_AGENT_PORT": _env_default(
                standalone_services["agent"], "VRAMSTOKER_AGENT_PORT", standalone
            ),
        },
    )
    exposed = set()
    for line in (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.upper().startswith("EXPOSE "):
            for part in stripped.split()[1:]:
                assert part.isdigit(), f"Dockerfile EXPOSE {stripped!r}"
                exposed.add(int(part))
    assert exposed == {broker, agent_port}, f"Dockerfile EXPOSE {sorted(exposed)} is not {broker} and {agent_port}"
    return broker, agent_port


def _bundled_suite() -> str | None:
    """SUITE.md from the installed argus-cortex distribution, when the wheel contains it."""
    try:
        dist = distribution("argus-cortex")
    except PackageNotFoundError:
        return None
    for entry in dist.files or []:
        if Path(entry.as_posix()).name != "SUITE.md":
            continue
        path = Path(str(dist.locate_file(entry)))
        if path.is_file():
            return path.read_text(encoding="utf-8")
    return None


def _suite_text() -> str:
    bundled = _bundled_suite()
    if bundled is not None:
        return bundled
    request = urllib.request.Request(CORTEX_SUITE_URL, headers={"User-Agent": "vramstoker-suite-check"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        pytest.fail(f"argus-cortex SUITE.md returned HTTP {exc.code} from {CORTEX_SUITE_URL}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        pytest.skip(
            "argus-cortex's wheel has no SUITE.md and this repo does not ship one; "
            f"fetching {CORTEX_SUITE_URL} failed ({exc})"
        )
    return body.decode("utf-8")


def _section(name: str, text: str) -> list[str]:
    lines = text.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.rstrip() == f"## {name}")
    except StopIteration:
        raise AssertionError(f"SUITE.md has no '## {name}' section") from None
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return lines[start + 1 : end]


def _table_rows(section: str, text: str) -> list[str]:
    rows = [line for line in _section(section, text) if line.lstrip().startswith("|")]
    assert len(rows) >= 2 and _SEPARATOR.fullmatch(rows[1]), (
        f"SUITE.md {section!r} needs a header row and a |---| separator"
    )
    return rows[2:]


def _cells(line: str) -> list[str]:
    return [" ".join(cell.split()) for cell in line.strip().strip("|").split("|")]


def _vramstoker_row(text: str) -> tuple[str, str]:
    matched = [
        cells for line in _table_rows("Repos", text) if (cells := _cells(line)) and cells[0].strip("*") in SUITE_NAMES
    ]
    assert len(matched) == 1, f"SUITE.md vramstoker rows: {matched}"
    assert len(matched[0]) >= 3, matched[0]
    return matched[0][1], matched[0][2]


def _owned_needs(text: str) -> list[str]:
    owned: list[str] = []
    for line in _table_rows("Need it? Use it", text):
        cells = _cells(line)
        assert len(cells) >= 2, f"Need it? Use it row has no Use cell: {line}"
        if _OWNER.search(cells[1]):
            owned.append(cells[0])
    return owned


def test_kind_port_and_ownership_match_cortex_suite() -> None:
    """A release that changes Kind, Port or ownership updates argus-cortex's SUITE.md with it."""
    kind = _declared_kind()
    broker, agent = _declared_ports()
    port = f"{broker} (agent {agent})"
    text = _suite_text()
    suite_kind, suite_port = _vramstoker_row(text)
    assert suite_kind == kind, (
        f"Kind {kind!r} and SUITE.md {suite_kind!r} differ. Update argus-cortex's SUITE.md in the same release."
    )
    assert suite_port == port, (
        f"Port {port!r} and SUITE.md {suite_port!r} differ. Update argus-cortex's SUITE.md in the same release."
    )
    owned = _owned_needs(text)
    assert owned == list(DECLARED_OWNED_NEEDS), (
        f"Need it? Use it rows naming vramstoker are {owned}; this repo declares {list(DECLARED_OWNED_NEEDS)}. "
        "Update argus-cortex's SUITE.md in the same release."
    )
