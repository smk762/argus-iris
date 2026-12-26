"""The console script is registered for every install, so its imports cannot be an extra."""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).parents[1]


def test_console_script_dependencies_are_installed_by_default() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["scripts"]["vramstoker"] == "vramstoker.cli:app"
    core = {canonicalize_name(Requirement(req).name) for req in project["dependencies"]}
    assert {"typer", "rich"} <= core
