"""Deployment steps must not pick an arbitrary extract subdirectory as the repo.

Octopus passes the extracted GitHub release as `Octopus.Action.Package[iris-src].ExtractedPath`.
The prelude in `.octopus/project/deployment_process.ocl` used `ls -d "$src"/*/ | head -n1` when that
root had no `.octopus`, so two top-level directories ran whichever `ls` listed first, and none left
`REPO_DIR` empty and executed `/scripts/deploy` or `/.octopus/scripts`.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROCESS = ROOT / ".octopus" / "project" / "deployment_process.ocl"
_BASH_LINE = re.compile(r'^\s*bash "\$scripts/([^"]+)"\s*$', re.MULTILINE)
_SCRIPTS = ("render-config.sh", "deploy-broker.sh", "deploy-agent.sh", "verify.sh")

pytestmark = pytest.mark.skipif(os.name != "posix" or not shutil.which("bash"), reason="needs bash")

# Stand-in for the step shell. `bash` is a function so a wrong tree is recorded, not executed
# (the old prelude would otherwise call `bash /.octopus/scripts/...` or a real root directory).
_PRELUDE = r"""
get_octopusvariable() {
  if [ "$1" = "Octopus.Action.Package[iris-src].ExtractedPath" ]; then
    printf '%s' "$IRIS_EXTRACT"
  fi
}
bash() {
  printf '%s\n' "$*" >>"$STUB_BASH_LOG"
  printf '%s\n' "${REPO_DIR-}" >>"$STUB_REPO_LOG"
  return 0
}
"""


@dataclass(frozen=True)
class StepRun:
    name: str
    returncode: int
    stderr: str
    invoked: tuple[str, ...]
    repo_dirs: tuple[str, ...]


def script_bodies(text: str) -> list[tuple[str, str]]:
    """Each inline step body and the script it is supposed to run."""
    lines = text.splitlines()
    bodies: list[tuple[str, str]] = []
    index = 0
    while index < len(lines):
        if "ScriptBody = <<-EOT" not in lines[index]:
            index += 1
            continue
        index += 1
        chunk: list[str] = []
        while index < len(lines) and lines[index].strip() != "EOT":
            chunk.append(lines[index])
            index += 1
        body = "\n".join(chunk) + "\n"
        found = _BASH_LINE.findall(body)
        assert len(found) == 1, body
        bodies.append((found[0], body))
        index += 1
    return bodies


def write_scripts(directory: Path, names: tuple[str, ...] = _SCRIPTS) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_text("#!/bin/bash\nexit 0\n")


def run_steps(tmp_path: Path, extract: str) -> list[StepRun]:
    bash_bin = shutil.which("bash")
    assert bash_bin
    runs: list[StepRun] = []
    for name, body in script_bodies(PROCESS.read_text(encoding="utf-8")):
        log = tmp_path / f"bash-{name}.log"
        repos = tmp_path / f"repo-{name}.log"
        log.write_text("")
        repos.write_text("")
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tmp_path),
            "LC_ALL": "C",
            "IRIS_EXTRACT": extract,
            "STUB_BASH_LOG": str(log),
            "STUB_REPO_LOG": str(repos),
        }
        done = subprocess.run(
            [bash_bin, "-c", _PRELUDE + body],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        invoked = tuple(line for line in log.read_text().splitlines() if line)
        repo_dirs = tuple(line for line in repos.read_text().splitlines() if line)
        runs.append(StepRun(name, done.returncode, done.stderr, invoked, repo_dirs))
    assert [run.name for run in runs] == list(_SCRIPTS)
    return runs


def test_step_preludes_no_longer_take_the_first_ls_match() -> None:
    text = PROCESS.read_text(encoding="utf-8")
    assert "ls -d" not in text
    assert "head -n1" not in text
    assert len(script_bodies(text)) == 4


def test_multiple_top_level_directories_are_not_executed(tmp_path: Path) -> None:
    extract = tmp_path / "extract"
    for name in ("aaa", "zzz"):
        write_scripts(extract / name / "scripts" / "deploy")
    for run in run_steps(tmp_path, str(extract)):
        assert run.returncode != 0, run.stderr
        assert run.invoked == (), run.invoked
        assert "exactly one top-level directory" in run.stderr


def test_no_top_level_directory_does_not_run_from_filesystem_root(tmp_path: Path) -> None:
    extract = tmp_path / "extract"
    extract.mkdir()
    (extract / "README").write_text("archive had no top-level directory\n")
    for run in run_steps(tmp_path, str(extract)):
        assert run.returncode != 0, run.stderr
        assert run.invoked == (), run.invoked
        joined = " ".join(run.invoked)
        assert "/scripts/" not in joined
        assert "/.octopus/" not in joined


def test_single_directory_without_deploy_scripts_is_rejected(tmp_path: Path) -> None:
    extract = tmp_path / "extract"
    (extract / "only" / "docs").mkdir(parents=True)
    for run in run_steps(tmp_path, str(extract)):
        assert run.returncode != 0, run.stderr
        assert run.invoked == (), run.invoked
        assert "lacks scripts/deploy and .octopus/scripts" in run.stderr


def test_missing_script_file_is_not_executed(tmp_path: Path) -> None:
    """A scripts directory without the step's file must not be handed to bash."""
    rootish = tmp_path / "rootish"
    (rootish / ".octopus").mkdir(parents=True)
    (rootish / "scripts" / "deploy").mkdir(parents=True)
    nested = tmp_path / "nested"
    (nested / "pkg" / "scripts" / "deploy").mkdir(parents=True)
    for extract in (rootish, nested):
        runs = list(run_steps(tmp_path, str(extract)))
        assert runs
        for run in runs:
            assert run.returncode != 0, (extract, run.stderr)
            assert run.invoked == (), run.invoked
            assert "missing " in run.stderr and run.name in run.stderr


def test_empty_extract_path_is_rejected(tmp_path: Path) -> None:
    for run in run_steps(tmp_path, ""):
        assert run.returncode != 0, run.stderr
        assert run.invoked == (), run.invoked
        assert "extract path is missing" in run.stderr


def test_one_directory_with_scripts_deploy_is_the_repo(tmp_path: Path) -> None:
    extract = tmp_path / "extract"
    repo = extract / "argus-iris-1.2.3"
    write_scripts(repo / "scripts" / "deploy")
    for run in run_steps(tmp_path, str(extract)):
        assert run.returncode == 0, run.stderr
        assert run.invoked == (str(repo / "scripts" / "deploy" / run.name),)
        assert run.repo_dirs == (str(repo),)


def test_legacy_octopus_scripts_directory_is_used(tmp_path: Path) -> None:
    extract = tmp_path / "extract"
    repo = extract / "argus-iris-0.2.0"
    write_scripts(repo / ".octopus" / "scripts")
    for run in run_steps(tmp_path, str(extract)):
        assert run.returncode == 0, run.stderr
        assert run.invoked == (str(repo / ".octopus" / "scripts" / run.name),)
        assert run.repo_dirs == (str(repo),)


def test_extract_root_with_octopus_is_the_repo_even_with_many_directories(tmp_path: Path) -> None:
    extract = tmp_path / "extract"
    write_scripts(extract / "scripts" / "deploy")
    (extract / ".octopus").mkdir()
    (extract / "src").mkdir()
    (extract / "docs").mkdir()
    for run in run_steps(tmp_path, str(extract)):
        assert run.returncode == 0, run.stderr
        assert run.invoked == (str(extract / "scripts" / "deploy" / run.name),)
        assert run.repo_dirs == (str(extract),)
