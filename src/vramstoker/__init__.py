"""vramstoker — VRAM-aware GPU lease broker for homelabs and small GPU fleets: priorities, schedules, keepalive and idle-kill across NVIDIA cards, standalone or in the Argus suite"""

from __future__ import annotations

try:
    # Written by hatch-vcs at build time (see pyproject [tool.hatch.build.hooks.vcs]).
    from vramstoker._version import __version__
except ImportError:  # running from a source checkout that hasn't been built
    from importlib.metadata import PackageNotFoundError, version

    try:
        __version__ = version("vramstoker")
    except PackageNotFoundError:
        __version__ = "0.0.0+unknown"

__all__ = ["__version__"]
