"""`scripts/deploy` and `.octopus/runbooks` read plain environment variables, so they run without Octopus.

PR #150: vramstoker must never need Octopus Deploy. `get_octopusvariable` and `#{Octopus...}` stay in the step prelude
under `.octopus/project/`. CI runs this file with the rest of pytest.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# `.octopus/project/` is Octopus's own OCL and is allowed to use these. These two directories are not.
_SCAN = (ROOT / "scripts" / "deploy", ROOT / ".octopus" / "runbooks")

# Octopus Deploy-only constructs, in one list. A shell comment is removed before matching, so a `#{` inside a
# comment that explains the rule does not count; `#{...}` in code does. The word "octopus" in prose is not a CLI
# call, and neither is the `##octopus[setVariable]` service message (lib.sh, only when VRAMSTOKER_IN_OCTOPUS is set).
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("#{...}", re.compile(r"#\{[^}\n]*\}")),
    ("$OctopusParameters", re.compile(r"\$OctopusParameters\b")),
    ("Octopus.Action...", re.compile(r"\bOctopus\.Action\b")),
    ("Octopus.Environment...", re.compile(r"\bOctopus\.Environment\b")),
    ("Get-OctopusVariable", re.compile(r"\b(?:Get-OctopusVariable|get_octopusvariable)\b", re.IGNORECASE)),
    ("Set-OctopusVariable", re.compile(r"\b(?:Set-OctopusVariable|set_octopusvariable)\b", re.IGNORECASE)),
    ("New-OctopusArtifact", re.compile(r"\b(?:New-OctopusArtifact|new_octopusartifact)\b", re.IGNORECASE)),
    ("fail_step", re.compile(r"\bfail_step\b")),
    (
        "octo/octopus CLI",
        re.compile(
            r"(?:^|[;&|`(]|&&|\|\|)\s*((?:[\w./-]*/)?(?:octopus|octo)(?:\.exe)?)(?![\w.[])",
            re.IGNORECASE,
        ),
    ),
)

# A `#` begins a comment only at the start of a word. These metacharacters end the word before it.
_WORD_SEP = set(" \t;&|()`<>{}")


@dataclass(frozen=True)
class Hit:
    path: Path
    line: int
    construct: str
    match: str

    def __str__(self) -> str:
        try:
            where = self.path.relative_to(ROOT).as_posix()
        except ValueError:
            where = self.path.as_posix()
        return f"{where}:{self.line}: {self.construct}: {self.match}"


def _starts_comment(done: list[str], line: str, index: int) -> bool:
    """True when `line[index]` is a `#` that begins a shell comment.

    `#{` is Octopus substitution, not a comment. `$#` and `${#...}` are length syntax, not comments either.
    """
    if index + 1 < len(line) and line[index + 1] == "{":
        return False
    if len(done) >= 2 and done[-2] == "$" and done[-1] == "{":
        return False
    if not done:
        return True
    return done[-1] in _WORD_SEP


def _code(line: str) -> str:
    """`line` with a shell comment removed. A `#` inside quotes stays."""
    out: list[str] = []
    quote = ""
    index = 0
    while index < len(line):
        char = line[index]
        if quote:
            out.append(char)
            if char == "\\" and quote == '"' and index + 1 < len(line):
                out.append(line[index + 1])
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in "\"'":
            quote = char
            out.append(char)
            index += 1
            continue
        if char == "#" and _starts_comment(out, line, index):
            break
        out.append(char)
        index += 1
    return "".join(out)


def scan_file(path: Path) -> list[Hit]:
    text = path.read_text(encoding="utf-8")
    hits: list[Hit] = []
    for number, line in enumerate(text.splitlines(), start=1):
        code = _code(line)
        found: list[tuple[int, int, str, str]] = []
        for order, (name, pattern) in enumerate(_PATTERNS):
            for match in pattern.finditer(code):
                text_match = match.group(1) if match.lastindex else match.group(0)
                found.append((match.start(), order, name, text_match))
        hits.extend(Hit(path, number, name, text_match) for _start, _order, name, text_match in sorted(found))
    return hits


def scan(root: Path) -> list[Hit]:
    """Every file under `root`, each hit naming the file, the line, and the construct."""
    return [hit for path in sorted(p for p in root.rglob("*") if p.is_file()) for hit in scan_file(path)]


def test_scripts_and_runbooks_read_plain_env_only() -> None:
    """The directories the rule names stay free of Octopus-only syntax."""
    missing = [path.relative_to(ROOT).as_posix() for path in _SCAN if not path.is_dir()]
    assert not missing, f"missing {missing}"
    hits = [hit for root in _SCAN for hit in scan(root)]
    assert not hits, "Octopus-only construct in a script that must run from plain env:\n" + "\n".join(map(str, hits))


# The step prelude PR #150 kept in `.octopus/project/deployment_process.ocl`, plus the constructs the rule names.
# A line whose expected tuple is empty must not be reported: comments, prose, `${#...}`, and the service message.
_SAMPLE: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("#!/usr/bin/env bash", ()),
    (
        "# by hand as in an Octopus step. Octopus defines get_octopusvariable in the step's own shell, not in a script that",
        (),
    ),
    (
        "# output NAME VALUE: an Octopus output variable. set_octopusvariable only prints a service message to stdout, which",
        (),
    ),
    ('echo "octopus is optional"', ()),
    (
        """if [ -n "${VRAMSTOKER_IN_OCTOPUS:-}" ]; then echo "##octopus[setVariable name='$enc_name' value='$enc_value']"; fi""",
        (),
    ),
    (
        'if [ "${#token[@]}" -eq 0 ]; then get_octopusvariable VRAMSTOKER_TAG; fi # #{Octopus.Environment.Name} in a comment',
        ("Get-OctopusVariable",),
    ),
    ('val=$(get_octopusvariable "$v"); [ -n "$val" ] && export "$v=$val"', ("Get-OctopusVariable",)),
    (
        'src=$(get_octopusvariable "Octopus.Action.Package[vramstoker-src].ExtractedPath")',
        ("Get-OctopusVariable", "Octopus.Action..."),
    ),
    (
        "#{Octopus.Action[Render broker config].Output.NeedsApproval}",
        ("#{...}", "Octopus.Action..."),
    ),
    (
        "reasons=#{Octopus.Action[Render broker config].Output.ApprovalReasons}",
        ("#{...}", "Octopus.Action..."),
    ),
    ("env=#{Octopus.Environment.Name}", ("#{...}", "Octopus.Environment...")),
    ("echo \"$OctopusParameters['VRAMSTOKER_TAG']\"", ("$OctopusParameters",)),
    ("Set-OctopusVariable -name NeedsApproval -value True", ("Set-OctopusVariable",)),
    ('set_octopusvariable "NeedsApproval" "True"', ("Set-OctopusVariable",)),
    ("New-OctopusArtifact -Path ./diff.txt", ("New-OctopusArtifact",)),
    ('new_octopusartifact "./diff.txt"', ("New-OctopusArtifact",)),
    ('fail_step "unhealthy"', ("fail_step",)),
    ("octo pack", ("octo/octopus CLI",)),
    ("octopus deploy", ("octo/octopus CLI",)),
    ("/usr/bin/octo push --package vramstoker", ("octo/octopus CLI",)),
    ("true && octopus.exe --version", ("octo/octopus CLI",)),
    ("$(octo pack --id vramstoker)", ("octo/octopus CLI",)),
    ("echo ready # #{Octopus.Action.Name} and get_octopusvariable stay in this comment", ()),
)


def test_the_check_names_file_line_and_construct_for_the_pr_150_prelude(tmp_path: Path) -> None:
    """A script with the step prelude fails, and each hit names the file, the line, and the construct."""
    script = tmp_path / "scripts" / "prelude.sh"
    script.parent.mkdir()
    script.write_text("".join(f"{line}\n" for line, _expected in _SAMPLE))
    hits = scan(script.parent)
    found: dict[int, list[str]] = {}
    for hit in hits:
        assert hit.path == script
        found.setdefault(hit.line, []).append(hit.construct)
    expected = {number: list(names) for number, (_line, names) in enumerate(_SAMPLE, start=1) if names}
    assert found == expected, "\n".join(map(str, hits))
    rendered = "\n".join(map(str, hits))
    prelude = next(number for number, (line, _) in enumerate(_SAMPLE, start=1) if 'get_octopusvariable "$v"' in line)
    package = next(number for number, (line, _) in enumerate(_SAMPLE, start=1) if "vramstoker-src" in line)
    approval = next(number for number, (line, _) in enumerate(_SAMPLE, start=1) if line.startswith("#{Octopus.Action["))
    assert f"{script}:{prelude}: Get-OctopusVariable: get_octopusvariable" in rendered
    assert f"{script}:{package}: Octopus.Action...: Octopus.Action" in rendered
    assert f"{script}:{approval}: #{{...}}: #{{Octopus.Action[Render broker config].Output.NeedsApproval}}" in rendered
