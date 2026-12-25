"""CI and release hold the least privilege they need and run nothing fetched at run time."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest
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
    ``jobs.<name>`` for each job that declares it, so a job named ``workflow`` cannot overwrite the workflow's entry.
    ``write-all`` grants it too, and is a string that a key lookup would not see."""

    def mints(perms: object) -> bool:
        if perms is None:
            return False  # an empty ``permissions:`` key, not a grant
        if isinstance(perms, dict):
            return perms.get("id-token") == "write"  # ``read`` cannot mint; only an explicit write can
        return perms != "read-all"  # write-all, or anything this test does not know: assume it mints

    declared = {"workflow": workflow.get("permissions", "write-all")}  # no block at all is the repository default
    declared |= {f"jobs.{name}": job["permissions"] for name, job in workflow["jobs"].items() if "permissions" in job}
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


CHECKER = "src/vramstoker/ui/vendor/dh/sync-shared.mjs"
BRAND_CHECKER = "scripts/sync_brand.py"


def _effective_shell(step: dict, job: dict, workflow: dict | None) -> str:
    """The shell GitHub runs *step* with: the step, else the job's ``defaults.run.shell``, else the workflow's.

    A missing key inherits. Only an explicit ``bash`` (or no shell anywhere, which is GitHub's ``bash -e``) keeps
    the checksum failure from being ignored.
    """
    if isinstance(step.get("shell"), str):
        return step["shell"]
    for owner in (job, workflow or {}):
        defaults = owner.get("defaults")
        if not isinstance(defaults, dict):
            continue
        run = defaults.get("run")
        if isinstance(run, dict) and isinstance(run.get("shell"), str):
            return run["shell"]
    return "bash"


def _checker_step_problems(
    job: dict,
    *,
    checker: str = CHECKER,
    pin: str = "DH_SHARED_CHECKER_SHA256",
    invoke: str = 'node "$checker"',
    workflow: dict | None = None,
) -> list[str]:
    """Why *job* might run a checker the pinned hash did not verify. Empty when the step that runs *invoke*
    sets ``checker`` to *checker*, verifies that file against *pin* first, and nothing lets a mismatch through:
    no condition on the step, no ``continue-on-error``, a shell that stops on the first error (the step's own
    shell, else ``defaults.run.shell`` on the job and then the workflow, else GitHub's ``bash -e``), and no
    ``set +e`` or ``||`` anywhere in it. The job must not continue on error either: that
    makes the whole job, mismatch included, non-blocking. Defaults are the dh-shared job; the brand job passes
    its own checker, pin and ``python3`` invoke."""
    if job.get("continue-on-error") not in (None, False):
        return ["the job has continue-on-error"]
    steps = [s for s in job.get("steps", []) if invoke in s.get("run", "")]
    if len(steps) != 1:
        return [f"{len(steps)} steps run the checker, expected one"]
    step = steps[0]
    problems = []
    if step.get("if", True) not in (True, "true", "${{ true }}"):
        problems.append(f"the step is conditional: if: {step['if']}")
    if step.get("continue-on-error") not in (None, False):
        problems.append("continue-on-error")
    shell = _effective_shell(step, job, workflow)
    if shell != "bash":
        problems.append(f"shell {shell!r}: GitHub's bash is the one run with -e")
    joined = re.sub(r"\\\n\s*", " ", step["run"])  # a backslash continuation is one command
    lines = [ln.strip() for ln in joined.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if any(re.search(r"\bset\s+(\+e|\+o\s+errexit)", ln) for ln in lines):
        problems.append("set +e turns errexit off")
    if any("||" in ln for ln in lines):
        problems.append("|| lets a failure through")
    assigns = [i for i, ln in enumerate(lines) if re.match(r"(export\s+)?checker=", ln)]
    checks = [i for i, ln in enumerate(lines) if "sha256sum" in ln]
    runs = [i for i, ln in enumerate(lines) if invoke in ln]
    if [lines[i] for i in assigns] != [f"checker={checker}"]:
        problems.append(f"checker is not set once, to {checker}")
    checksum = re.compile(rf'echo "\${re.escape(pin)}  \$checker" \| sha256sum --check( --strict)? -')
    if len(checks) != 1 or not checksum.fullmatch(lines[checks[0]]):
        problems.append("the checksum line is not the pinned check of $checker")
    if not (assigns and checks and runs and assigns[0] < checks[0] < runs[0]):
        problems.append("the checker must be set, then verified, then run")
    return problems


def test_dh_shared_runs_only_the_pinned_vendored_checker() -> None:
    ci = _load(WORKFLOWS / "ci.yml")
    job = ci["jobs"]["dh-shared"]
    run = _runs(job)
    assert "curl" not in run and "wget" not in run, "the checker must not be fetched at run time"
    pinned = job["env"]["DH_SHARED_CHECKER_SHA256"]
    assert hashlib.sha256((ROOT / CHECKER).read_bytes()).hexdigest() == pinned, (
        "re-sync: update DH_SHARED_CHECKER_SHA256"
    )
    assert _checker_step_problems(job, workflow=ci) == []


def test_brand_runs_only_the_pinned_checker() -> None:
    ci = _load(WORKFLOWS / "ci.yml")
    job = ci["jobs"]["brand"]
    run = _runs(job)
    assert "curl" not in run and "wget" not in run, "the checker must not be fetched at run time"
    assert 'python3 "$checker" --check .' in run
    pinned = job["env"]["BRAND_CHECKER_SHA256"]
    assert hashlib.sha256((ROOT / BRAND_CHECKER).read_bytes()).hexdigest() == pinned, (
        "re-sync: update BRAND_CHECKER_SHA256"
    )
    assert (
        _checker_step_problems(
            job, checker=BRAND_CHECKER, pin="BRAND_CHECKER_SHA256", invoke='python3 "$checker"', workflow=ci
        )
        == []
    )


def test_every_way_round_the_checker_pin_is_caught() -> None:
    good = {
        "run": (
            f'checker={CHECKER}\necho "$DH_SHARED_CHECKER_SHA256  $checker" | sha256sum --check --strict -\n'
            'node "$checker" --check .\n'
        )
    }
    assert _checker_step_problems({"steps": [good]}) == []
    check = 'echo "$DH_SHARED_CHECKER_SHA256  $checker" | sha256sum --check --strict -'
    bad_runs = {
        "set +e hides a failed check": good["run"].replace("node", "set +e\nnode") + "echo ok\n",
        "set +o errexit": "set +o errexit\n" + good["run"],
        "|| true on a continued line": good["run"].replace(check, check + " \\\n  || true"),
        "|| :": good["run"].replace(check, check + " || :"),
        "|| exit 0": good["run"].replace(check, check + " || exit 0"),
        "|| echo": good["run"].replace(check, check + " || echo mismatch"),
        "&& hides the failure from errexit": good["run"].replace(check, check + " && true"),
        "another file is checked": good["run"].replace('$checker" |', 'other.mjs" |'),
        "checker points elsewhere": good["run"].replace(f"checker={CHECKER}", "checker=/tmp/x.mjs"),
        "checker reassigned after the check": good["run"].replace("node", "checker=/tmp/x.mjs\nnode"),
        "run before it is verified": f'checker={CHECKER}\nnode "$checker"\n{check}\n',
        "no check at all": f'checker={CHECKER}\nnode "$checker"\n',
    }
    for why, run in bad_runs.items():
        assert _checker_step_problems({"steps": [{"run": run}]}), why
    for why, extra in {
        "if: always()": {"if": "${{ always() }}"},
        "if: false": {"if": False},
        "continue-on-error": {"continue-on-error": True},
        "sh has no errexit by default": {"shell": "sh"},
    }.items():
        assert _checker_step_problems({"steps": [good | extra]}), why
    assert _checker_step_problems({"defaults": {"run": {"shell": "pwsh"}}, "steps": [good]}), "job defaults.run.shell"
    assert _checker_step_problems({"steps": [good]}, workflow={"defaults": {"run": {"shell": "python"}}}), (
        "workflow defaults.run.shell"
    )
    assert (
        _checker_step_problems(
            {"defaults": {"run": {"shell": "bash"}}, "steps": [good]},
            workflow={"defaults": {"run": {"shell": "pwsh"}}},
        )
        == []
    ), "a job bash default wins over the workflow"
    assert _checker_step_problems({"defaults": {"run": {"shell": "pwsh"}}, "steps": [good | {"shell": "bash"}]}) == []
    assert _checker_step_problems({"steps": [good, good]}), "two steps run the checker"
    assert _checker_step_problems({"continue-on-error": True, "steps": [good]}), "job-level continue-on-error"


def test_only_the_publish_jobs_can_mint_an_oidc_token() -> None:
    release = _load(WORKFLOWS / "release.yml")
    assert _minting(release) == {"jobs.publish-testpypi", "jobs.publish-pypi"}


def test_write_all_counts_as_minting_wherever_it_is_declared() -> None:
    jobs = {"build": {}, "publish": {"permissions": {"contents": "read", "id-token": "write"}}}
    assert _minting({"permissions": {"contents": "read"}, "jobs": jobs}) == {"jobs.publish"}
    assert _minting({"permissions": "read-all", "jobs": jobs}) == {"jobs.publish"}
    assert _minting({"permissions": "write-all", "jobs": jobs}) == {"workflow", "jobs.publish"}
    assert _minting({"jobs": jobs}) == {"workflow", "jobs.publish"}
    assert _minting({"permissions": {"id-token": "write"}, "jobs": jobs}) == {"workflow", "jobs.publish"}
    assert _minting({"permissions": {}, "jobs": jobs | {"build": {"permissions": "write-all"}}}) == {
        "jobs.build",
        "jobs.publish",
    }
    assert _minting({"permissions": {"id-token": "read"}, "jobs": jobs}) == {"jobs.publish"}
    assert _minting({"permissions": {"contents": "read"}, "jobs": jobs | {"build": {"permissions": None}}}) == {
        "jobs.publish"
    }


def test_a_job_named_workflow_does_not_hide_the_workflow_grant() -> None:
    jobs = {"workflow": {"permissions": {"contents": "read"}}, "publish": {}}
    assert _minting({"permissions": {"id-token": "write"}, "jobs": jobs}) == {"workflow"}
    jobs["workflow"] = {"permissions": {"id-token": "write"}}
    assert _minting({"permissions": {"contents": "read"}, "jobs": jobs}) == {"jobs.workflow"}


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


def test_a_tag_gets_a_github_release_after_pypi() -> None:
    """0.2.3 to 0.4.0 were tagged and published with no GitHub Release: release.yml had no job for one."""
    job = _load(WORKFLOWS / "release.yml")["jobs"]["github-release"]
    assert job["needs"] == "publish-pypi"
    assert job["permissions"] == {"contents": "write"}  # write on this job only; the workflow stays read
    run = _runs(job)
    assert "CHANGELOG.md" in run and "gh release create" in run and "gh release edit" in run


def _extract_awk_program(run: str) -> str:
    """The program of the one awk command a workflow ``run:`` block runs, as the shell would pass it: quoting is
    parsed (``'\\''``, quoted pieces side by side, multi-line quotes), and a mention of awk in a comment or an echo
    is no command."""
    joined = re.sub(r"\\\n\s*", " ", run)
    programs = []
    buf: list[str] = []
    for line in joined.splitlines():
        buf.append(line)
        try:
            words = shlex.split("\n".join(buf), comments=True)
        except ValueError:
            continue
        buf.clear()
        starts = [i for i, w in enumerate(words) if w == "awk" and (i == 0 or words[i - 1] in ("|", "&&", "||", ";"))]
        for i in starts:
            args = iter(words[i + 1 :])
            for arg in args:
                if arg in ("-v", "-F"):
                    next(args, None)  # the option's value
                elif not arg.startswith("-"):
                    programs.append(arg)
                    break
    if buf:
        shlex.split("\n".join(buf), comments=True)  # raise on an unbalanced quote
    assert len(programs) == 1, f"expected one awk command with a program, found {len(programs)} in:\n{run}"
    return programs[0]


def _release_notes(changelog: str, version: str) -> str:
    """The workflow's awk extraction of one version's section, run on *changelog*."""
    job = _load(WORKFLOWS / "release.yml")["jobs"]["github-release"]
    [step] = [s for s in job["steps"] if "awk" in s.get("run", "")]
    program = _extract_awk_program(step["run"])
    return subprocess.run(
        ["awk", "-v", f"head=## [{version}]", program], input=changelog, capture_output=True, text=True, check=True
    ).stdout


def test_extract_awk_program_handles_multiline_continuations() -> None:
    run = (
        "awk -v head=\"## [1.0.0]\" \\\n  'index($0, head) == 1 {found = 1; next} found' \\\n  CHANGELOG.md > notes.md"
    )
    assert _extract_awk_program(run) == "index($0, head) == 1 {found = 1; next} found"


def test_extract_awk_program_handles_multiline_quoted_program() -> None:
    run = "echo start\nawk -v head='## [1.0.0]' '\n  index($0, head) == 1 {found = 1; next}\n  found\n' CHANGELOG.md\n"
    assert _extract_awk_program(run) == "\n  index($0, head) == 1 {found = 1; next}\n  found\n"


def test_extract_awk_program_parses_shell_quoting_and_skips_mentions() -> None:
    run = "echo 'awk is next' # awk 'not this'\nawk -F: '{print $1 \"'\\''\" $2}' in.txt | sort\n"
    assert _extract_awk_program(run) == """{print $1 "'" $2}"""
    with pytest.raises(AssertionError, match="found 0"):
        _extract_awk_program("echo 'awk' 'x'\n")
    with pytest.raises(ValueError, match="quotation"):
        _extract_awk_program("awk '{print}\n")


def test_release_notes_are_the_versions_changelog_section() -> None:
    changelog = "# Changelog\n\n## [Unreleased]\n\n## [1.2.0] - 2026-01-02\n\n- New thing\n\n## [1.1.0]\n\n- Old\n"
    assert _release_notes(changelog, "1.2.0").strip() == "- New thing"
    assert _release_notes(changelog, "9.9.9").strip() == ""  # no section: the job fails rather than publish nothing
    assert "## [Unreleased]" in (ROOT / "CHANGELOG.md").read_text()


def test_changelog_has_no_duplicate_headings_within_a_version() -> None:
    lines = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").splitlines()
    version = None
    headings_by_version: dict[str, list[str]] = {}
    for line in lines:
        if line.startswith("## "):
            version = line
            headings_by_version.setdefault(version, [])
        elif line.startswith("### ") and version is not None:
            headings_by_version[version].append(line)

    duplicates = {}
    for ver, heads in headings_by_version.items():
        if len(heads) != len(set(heads)):
            duplicates[ver] = [h for h in heads if heads.count(h) > 1]
    assert not duplicates, f"Duplicate headings in changelog: {duplicates}"
