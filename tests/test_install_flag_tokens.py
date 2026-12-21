"""Flag checks in the install-script test must see a missing flag.

`assert flags in started` accepts "-e" inside "--env" and "-v" inside another argument, and
`startswith("run -d")` accepts "run -detach". A flag line whose value contains `$` used to be
dropped by the extractor, so it was never checked at all.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

INSTALL_TESTS = Path(__file__).with_name("test_install_script.py")


def _dashboard_test_body() -> str:
    source = INSTALL_TESTS.read_text()
    start = source.index("def test_the_agent_starts_like_the_dashboards_command")
    return source[start:].split("\ndef ", 1)[0]


def _load_install_tests():
    spec = importlib.util.spec_from_file_location("install_script_flags", INSTALL_TESTS)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_a_missing_flag_is_not_accepted_as_a_substring():
    body = _dashboard_test_body()
    # The unfixed test passes when these are true and the flag was never an argument.
    assert "assert flags in started" not in body
    assert 'line.startswith("run -d")' not in body
    assert '(-[^"$]+)' not in body
    assert "shlex.split" in body
    assert "assert matched" in body

    flags = _load_install_tests()
    hidden = "run -detach --env KEEP=1 --volume /tmp/-v"
    assert "-e" in hidden and "-v" in hidden and hidden.startswith("run -d")
    assert not flags._flags_are_arguments(hidden, "-e")
    assert not flags._flags_are_arguments(hidden, "-v")
    assert flags.shlex.split(hidden)[:2] != ["run", "-d"]

    sample = '    "-e IRIS_AGENT_NODE=$node",\n'
    assert flags._PAIR_FLAGS.findall(sample) == ["-e IRIS_AGENT_NODE=$node"]
    assert flags._PAIR_FLAGS.findall((flags.ROOT / "src/argus_iris/ui/pair.js").read_text())
