"""CI and release hold the least privilege they need and run nothing fetched at run time."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def _runs(job: dict) -> str:
    return "\n".join(step.get("run", "") for step in job.get("steps", []))


def test_ci_token_is_read_only_and_checkout_keeps_no_credentials() -> None:
    ci = _load(WORKFLOWS / "ci.yml")
    assert ci["permissions"] == {"contents": "read"}
    for step in ci["jobs"]["dh-shared"]["steps"]:
        if step.get("uses", "").startswith("actions/checkout@"):
            assert step["with"]["persist-credentials"] is False


def test_dh_shared_runs_only_the_pinned_vendored_checker() -> None:
    job = _load(WORKFLOWS / "ci.yml")["jobs"]["dh-shared"]
    run = _runs(job)
    assert "curl" not in run and "wget" not in run, "the checker must not be fetched at run time"
    checker = ROOT / "src/argus_iris/ui/vendor/dh/sync-shared.mjs"
    pinned = job["env"]["DH_SHARED_CHECKER_SHA256"]
    assert hashlib.sha256(checker.read_bytes()).hexdigest() == pinned, "re-sync: update DH_SHARED_CHECKER_SHA256"
    assert run.index("sha256sum --check") < run.index('node "$checker"')


def test_only_the_publish_jobs_can_mint_an_oidc_token() -> None:
    release = _load(WORKFLOWS / "release.yml")
    assert "id-token" not in release["permissions"]
    minting = {name for name, job in release["jobs"].items() if (job.get("permissions") or {}).get("id-token")}
    assert minting == {"publish-testpypi", "publish-pypi"}


def test_a_pre_release_never_moves_latest() -> None:
    job = _load(WORKFLOWS / "release.yml")["jobs"]["publish-image"]
    meta = next(s for s in job["steps"] if s.get("id") == "meta")
    latest = [t for t in meta["with"]["tags"].splitlines() if "value=latest" in t]
    assert latest and all(re.search(r"enable=\$\{\{ !contains\([^)]*tag, '-'\) \}\}", t) for t in latest)


def test_dependabot_waits_a_week_for_new_releases() -> None:
    for update in _load(ROOT / ".github" / "dependabot.yml")["updates"]:
        assert update["cooldown"]["default-days"] >= 7
