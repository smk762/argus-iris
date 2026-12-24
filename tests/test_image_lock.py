"""requirements-image.txt pins what the image installs; it must still satisfy what the package asks for."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).parents[1]


def _unhashed(lock: str) -> list[str]:
    """Pins with no ``--hash`` of their own. A requirement runs from its unindented line to the next one."""
    blocks = re.split(r"^(?=[^\s#])", lock, flags=re.M)
    return [b.split()[0] for b in blocks if re.match(r"[^\s#-]", b) and "--hash=sha256:" not in b]


def test_a_pin_without_a_hash_is_named_however_many_the_others_have() -> None:
    a, c = "a==1 \\\n    --hash=sha256:1 \\\n    --hash=sha256:2\n    # via x\n", "c==3 \\\n    --hash=sha256:3\n"
    assert _unhashed("# header\n" + a + c) == []
    assert _unhashed(a + "b==2\n    # via a\n" + c) == ["b==2"]


def test_the_image_lock_satisfies_every_dependency_and_hashes_it() -> None:
    lock = (ROOT / "requirements-image.txt").read_text()
    pinned = {canonicalize_name(n): v for n, v in re.findall(r"^([A-Za-z0-9._-]+)==([^\s;\\]+)", lock, re.M)}
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    wanted = list(project["dependencies"])
    for extra in ("server", "agent", "cli", "zeroconf"):
        wanted += project["optional-dependencies"][extra]
    for requirement in map(Requirement, wanted):
        name = canonicalize_name(requirement.name)
        assert name in pinned, f"{name} is not locked: run `make lock`"
        assert requirement.specifier.contains(pinned[name]), f"{name} {pinned[name]}: run `make lock`"
    assert _unhashed(lock) == []
