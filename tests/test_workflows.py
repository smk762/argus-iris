"""CI and release hold the least privilege they need and run nothing fetched at run time."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def _runs(job: dict) -> str:
    return "\n".join(step.get("run", "") for step in job.get("steps", []))


def _over_read(perms: object) -> bool:
    """A mapping is within ``contents: read`` or less when every scope is ``none`` or ``read``. ``read-all`` and
    ``write-all`` are strings, and a missing block is the repository default: neither is that mapping."""
    if not isinstance(perms, dict):
        return True
    if any(level not in {"none", "read"} for level in perms.values()):
        return True
    return perms.get("contents", "none") not in {"none", "read"}


def _token_grants(workflow: dict) -> dict[str, object]:
    """Every ``permissions`` in *workflow* that is not ``contents: read`` or less, by where it is declared. A job's
    block replaces the workflow's, so each one is read."""
    declared = {"workflow": workflow.get("permissions")}
    declared |= {f"jobs.{name}": job["permissions"] for name, job in workflow["jobs"].items() if "permissions" in job}
    return {where: perms for where, perms in declared.items() if _over_read(perms)}


def _checkouts(workflow: dict) -> list[dict]:
    """Every ``actions/checkout`` step of every job in *workflow*."""
    return [
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if step.get("uses", "").startswith("actions/checkout@")
    ]


def _keeps_credentials(step: dict) -> bool:
    """actions/checkout treats the string ``false`` the same as the boolean, via getBooleanInput."""
    value = (step.get("with") or {}).get("persist-credentials", True)
    if isinstance(value, str) and value.strip().lower() == "false":
        return False
    return value is not False


def _minting(workflow: dict) -> set[str]:
    """Where *workflow* grants ``id-token: write``: ``workflow`` (every job that declares nothing inherits it) and
    the jobs that declare it. ``write-all`` grants it too, and is a string that a key lookup would not see."""

    def mints(perms: object) -> bool:
        if perms is None:
            return False  # an empty ``permissions:`` key, not a grant
        if isinstance(perms, dict):
            return perms.get("id-token") == "write"  # ``read`` cannot mint; only an explicit write can
        return perms != "read-all"  # write-all, or anything this test does not know: assume it mints

    declared = {"workflow": workflow.get("permissions", "write-all")}  # no block at all is the repository default
    declared |= {name: job["permissions"] for name, job in workflow["jobs"].items() if "permissions" in job}
    return {where for where, perms in declared.items() if mints(perms)}


def test_ci_token_is_read_only_and_checkout_keeps_no_credentials() -> None:
    ci = _load(WORKFLOWS / "ci.yml")
    assert _token_grants(ci) == {}
    checkouts = _checkouts(ci)
    assert checkouts, "no checkout step found: this test would check nothing"
    assert not [step for step in checkouts if _keeps_credentials(step)]


def test_a_narrower_read_mapping_is_still_read_only() -> None:
    extra_none = {"contents": "read", "issues": "none"}
    assert _token_grants({"permissions": extra_none, "jobs": {"a": {"permissions": extra_none}}}) == {}


def test_a_job_level_grant_is_not_read_only() -> None:
    quiet = {"permissions": {"contents": "read"}, "jobs": {"a": {}, "b": {"permissions": {"contents": "read"}}}}
    assert _token_grants(quiet) == {}
    assert _token_grants({"jobs": {"a": {}}}) == {"workflow": None}  # no block: the repository default
    for perms in ("write-all", "read-all", {"contents": "write"}, {"contents": "read", "packages": "write"}):
        assert _token_grants(quiet | {"permissions": perms}) == {"workflow": perms}
        assert _token_grants(quiet | {"jobs": {"a": {}, "b": {"permissions": perms}}}) == {"jobs.b": perms}


def test_a_checkout_in_any_job_is_found_and_must_drop_its_credentials() -> None:
    kept = {"uses": "actions/checkout@abc"}
    dropped = kept | {"with": {"persist-credentials": False}}
    workflow = {"jobs": {"reusable": {"uses": "o/r/.github/workflows/x.yml@abc"}, "a": {"steps": [{"run": "true"}]}}}
    assert _checkouts(workflow) == []
    workflow["jobs"]["b"] = {"steps": [{"run": "true"}, kept, dropped]}
    assert _checkouts(workflow) == [kept, dropped]
    assert _keeps_credentials(kept) and _keeps_credentials(kept | {"with": {"persist-credentials": True}})
    assert not _keeps_credentials(dropped)
    assert not _keeps_credentials(kept | {"with": {"persist-credentials": "false"}})
    assert not _keeps_credentials(kept | {"with": {"persist-credentials": "False"}})


def test_dh_shared_runs_only_the_pinned_vendored_checker() -> None:
    job = _load(WORKFLOWS / "ci.yml")["jobs"]["dh-shared"]
    run = _runs(job)
    assert "curl" not in run and "wget" not in run, "the checker must not be fetched at run time"
    checker = ROOT / "src/argus_iris/ui/vendor/dh/sync-shared.mjs"
    pinned = job["env"]["DH_SHARED_CHECKER_SHA256"]
    assert hashlib.sha256(checker.read_bytes()).hexdigest() == pinned, "re-sync: update DH_SHARED_CHECKER_SHA256"
    assert run.index("sha256sum --check") < run.index('node "$checker"')
    step = next(s for s in job["steps"] if "sha256sum --check" in s.get("run", ""))
    assert step.get("continue-on-error") in (None, False)
    code = [ln for ln in step["run"].splitlines() if ln.strip() and not ln.strip().startswith("#")]
    body = "\n".join(code)
    check, _, after = body.partition("sha256sum --check")
    assert check and "set +e" not in check
    assert "|| true" not in check.splitlines()[-1] and "|| true" not in after.splitlines()[0]


def test_only_the_publish_jobs_can_mint_an_oidc_token() -> None:
    release = _load(WORKFLOWS / "release.yml")
    assert _minting(release) == {"publish-testpypi", "publish-pypi"}


def test_write_all_counts_as_minting_wherever_it_is_declared() -> None:
    jobs = {"build": {}, "publish": {"permissions": {"contents": "read", "id-token": "write"}}}
    assert _minting({"permissions": {"contents": "read"}, "jobs": jobs}) == {"publish"}
    assert _minting({"permissions": "read-all", "jobs": jobs}) == {"publish"}
    assert _minting({"permissions": "write-all", "jobs": jobs}) == {"workflow", "publish"}
    assert _minting({"jobs": jobs}) == {"workflow", "publish"}
    assert _minting({"permissions": {"id-token": "write"}, "jobs": jobs}) == {"workflow", "publish"}
    assert _minting({"permissions": {}, "jobs": jobs | {"build": {"permissions": "write-all"}}}) == {"build", "publish"}
    assert _minting({"permissions": {"id-token": "read"}, "jobs": jobs}) == {"publish"}
    assert _minting({"permissions": {"contents": "read"}, "jobs": jobs | {"build": {"permissions": None}}}) == {
        "publish"
    }


def test_a_pre_release_never_moves_latest() -> None:
    release = _load(WORKFLOWS / "release.yml")
    job = release["jobs"]["publish-image"]
    meta = next(s for s in job["steps"] if s.get("id") == "meta")
    latest = [t.strip() for t in meta["with"]["tags"].splitlines() if "value=latest" in t]
    assert latest == ["type=raw,value=latest,enable=${{ needs.release-tag.outputs.final == 'true' }}"], latest
    # A dash check lets PEP 440 ``v0.2.0rc1`` through. Run the workflow's own check.
    script = next(s["run"] for s in release["jobs"]["release-tag"]["steps"] if s.get("id") == "tag")
    [check] = [line.strip() for line in script.splitlines() if "final=true; else final=false" in line]
    for tag, final in (("v1.2.0", "true"), ("v0.2.0-rc1", "false"), ("v0.2.0rc1", "false")):
        out = subprocess.run(
            ["bash", "-c", f"{check}; echo $final"],
            env={"GITHUB_REF_NAME": tag, "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            capture_output=True,
            text=True,
            check=True,
        )
        assert out.stdout.strip() == final, tag


def test_dependabot_waits_a_week_for_new_releases() -> None:
    for update in _load(ROOT / ".github" / "dependabot.yml")["updates"]:
        assert update["cooldown"]["default-days"] >= 7
