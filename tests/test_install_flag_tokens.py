"""Flag checks in the install-script test must see a missing flag.

`assert flags in started` accepts "-e" inside "--env" and "-v" inside another argument, and
`startswith("run -d")` accepts "run -detach". A flag line whose value contains `$` used to be
dropped by the extractor, so it was never checked at all.
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
import sys

INSTALL_TESTS = Path(__file__).with_name("test_install_script.py")


def _dashboard_test_body() -> str:
    source = INSTALL_TESTS.read_text()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "test_the_agent_starts_like_the_dashboards_command"
        ):
            segment = ast.get_source_segment(source, node)
            if segment is not None:
                return segment
    raise ValueError(
        f"Function test_the_agent_starts_like_the_dashboards_command not found in {INSTALL_TESTS}"
    )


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


def test_dashboard_test_body_exact_extraction(monkeypatch, tmp_path):
    sample_file = tmp_path / "test_sample.py"
    sample_file.write_text(
        "def test_the_agent_starts_like_the_dashboards_command_v2():\n"
        "    prefix_only = True\n"
        "\n"
        "def test_the_agent_starts_like_the_dashboards_command(run):\n"
        "    target_body = True\n"
        "\n"
        "class TrailingClass:\n"
        "    trailing_class_attr = True\n"
        "\n"
        "async def trailing_async_helper():\n"
        "    pass\n"
        "\n"
        "TRAILING_CONSTANT = 'unrelated'\n"
    )
    monkeypatch.setattr(sys.modules[__name__], "INSTALL_TESTS", sample_file)
    body = _dashboard_test_body()
    assert "target_body = True" in body
    assert "prefix_only" not in body
    assert "TrailingClass" not in body
    assert "trailing_class_attr" not in body
    assert "trailing_async_helper" not in body
    assert "TRAILING_CONSTANT" not in body

    sample_async_file = tmp_path / "test_async_sample.py"
    sample_async_file.write_text(
        "async def test_the_agent_starts_like_the_dashboards_command(run):\n"
        "    async_target_body = True\n"
        "\n"
        "class TrailingClass:\n"
        "    trailing_class_attr = True\n"
    )
    monkeypatch.setattr(sys.modules[__name__], "INSTALL_TESTS", sample_async_file)
    async_body = _dashboard_test_body()
    assert "async_target_body = True" in async_body
    assert "TrailingClass" not in async_body

