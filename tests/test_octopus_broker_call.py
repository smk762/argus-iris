"""`.octopus/runbooks/broker-call.sh` sends the caller token without showing it in the process list."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".octopus" / "runbooks" / "broker-call.sh"


@pytest.mark.parametrize(("code", "ok"), [("200", True), ("409", False)])
def test_the_token_reaches_curl_on_stdin_never_as_an_argument(tmp_path: Path, code: str, ok: bool) -> None:
    curl = tmp_path / "curl"
    curl.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >{tmp_path}/args\ncat >{tmp_path}/stdin\nprintf {code}\n')
    curl.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "TMPDIR": str(tmp_path),  # the script calls mktemp, and /tmp may not be writable
        "RUNBOOK": "warm",
        "SERVICE_ID": "lens",
        "ARGUS_GPU_BROKER_TOKEN": "s3cret-tok",
    }
    done = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30
    )
    assert (tmp_path / "args").exists(), done.stderr
    args = (tmp_path / "args").read_text().splitlines()
    assert "http://127.0.0.1:8120/services/lens/warm?force=false" in args
    assert not [a for a in args if "s3cret-tok" in a]
    assert args[args.index("-H") + 1] == "@-"
    assert (tmp_path / "stdin").read_text() == "Authorization: Bearer s3cret-tok\n"
    assert "s3cret-tok" not in done.stdout + done.stderr
    assert (done.returncode == 0) is ok


def test_query_values_are_encoded(tmp_path: Path) -> None:
    curl = tmp_path / "curl"
    curl.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >{tmp_path}/args\ncat >/dev/null\nprintf 200\n')
    curl.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "TMPDIR": str(tmp_path),
        "RUNBOOK": "evict",
        "RESIDENT_ID": "rtx3090/lens",
        "EVICT_MODE": "auto&force=true",
        "ARGUS_GPU_BROKER_TOKEN": "s3cret-tok",
    }
    done = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30
    )
    assert done.returncode == 0, done.stderr
    args = (tmp_path / "args").read_text().splitlines()
    assert "http://127.0.0.1:8120/residents/rtx3090/lens/evict?mode=auto%26force%3Dtrue" in args
