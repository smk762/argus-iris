from __future__ import annotations

import vramstoker


def test_version_is_exposed() -> None:
    assert isinstance(vramstoker.__version__, str)
    assert vramstoker.__version__
