"""Tests for deploy shell helpers (scripts/deploy/lib.sh and scripts/deploy/deploy-broker.sh)."""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _run_lib(snippet: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    lib = ROOT / "scripts" / "deploy" / "lib.sh"
    return subprocess.run(
        ["bash", "-c", f'source "{lib}"\n{snippet}'],
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        check=False,
    )


def test_dotenv_preserves_hash_inside_quoted_values(tmp_path: Path) -> None:
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / ".env").write_text(
        'DOUBLE="abc #def"\n'
        "SINGLE='ghi #jkl' # trailing comment\n"
        "PLAIN=mno # inline comment\n",
        encoding="utf-8",
    )
    for key, want in [("DOUBLE", "abc #def"), ("SINGLE", "ghi #jkl"), ("PLAIN", "mno")]:
        res = _run_lib(f'repo="{tmp_path}"; dotenv {key}')
        assert res.returncode == 0, res.stderr
        assert res.stdout == want


def test_output_masks_sensitive_values() -> None:
    secret = "super-secret-value"  # noqa: S105
    res = _run_lib(
        f'output MySecret "{secret}" sensitive',
        env={"VRAMSTOKER_IN_OCTOPUS": "1"},
    )
    assert res.returncode == 0, res.stderr
    assert secret not in res.stdout
    assert "output MySecret=***" in res.stdout
    enc_val = base64.b64encode(secret.encode()).decode()
    assert f"value='{enc_val}' sensitive='True'" in res.stdout


def _make_broker_deploy_stub(tmp_path: Path, *, old_volume: str) -> tuple[Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "docker.log"
    docker = f"""#!/usr/bin/env bash
echo "ARGS $*" >>"{log}"
case "$*" in
  "inspect --type container argus-iris") exit 0 ;;
  "inspect --type container argus-iris --format"*) echo "{old_volume}"; exit 0 ;;
  "volume inspect vramstoker_vramstoker-state") exit 1 ;;
  *) exit 0 ;;
esac
"""
    (bin_dir / "docker").write_text(docker, encoding="utf-8")
    (bin_dir / "docker").chmod(0o755)
    root = tmp_path / "deploy-root"
    root.mkdir()
    (root / "vramstoker.yaml").write_text("nodes: {}\nservices: []\n", encoding="utf-8")
    (root / "policy.yaml").write_text("rules: []\n", encoding="utf-8")
    return bin_dir, root, log


def test_deploy_broker_stops_old_container_before_copying_state(tmp_path: Path) -> None:
    bin_dir, root, log = _make_broker_deploy_stub(tmp_path, old_volume="argus-iris_iris-state")
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "REPO_DIR": str(ROOT),
        "VRAMSTOKER_ENV": "production",
        "VRAMSTOKER_DEPLOY_ROOT": str(root),
        "VRAMSTOKER_TAG": "0.8.0",
    }
    res = subprocess.run(
        ["bash", str(ROOT / "scripts/deploy/deploy-broker.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    lines = log.read_text(encoding="utf-8").splitlines()
    stop_idx = lines.index("ARGS stop argus-iris")
    copy_idx = next(i for i, line in enumerate(lines) if "cp -a /from/. /to/" in line)
    rm_idx = lines.index("ARGS rm -f argus-iris")
    assert stop_idx < copy_idx < rm_idx


def test_deploy_broker_refuses_to_remove_old_container_without_state_volume(tmp_path: Path) -> None:
    bin_dir, root, log = _make_broker_deploy_stub(tmp_path, old_volume="")
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "REPO_DIR": str(ROOT),
        "VRAMSTOKER_ENV": "production",
        "VRAMSTOKER_DEPLOY_ROOT": str(root),
        "VRAMSTOKER_TAG": "0.8.0",
    }
    res = subprocess.run(
        ["bash", str(ROOT / "scripts/deploy/deploy-broker.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    assert "no named state volume" in res.stderr
    lines = log.read_text(encoding="utf-8").splitlines()
    assert "ARGS rm -f argus-iris" not in lines
