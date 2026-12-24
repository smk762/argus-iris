"""The Bombadil fake probe must refuse the same URLs as the real probe."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
SERVE = ROOT / "tests" / "bombadil" / "serve.py"


def _fake_probe():
    spec = importlib.util.spec_from_file_location("bombadil_serve", SERVE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.fake_probe


def test_the_fake_probe_refuses_a_url_with_credentials() -> None:
    probe = _fake_probe()

    async def run():
        async with httpx.AsyncClient() as client:
            return await probe("http://user:pass@rtx3090/", client)

    result = asyncio.run(run())
    assert result.ok is False
    assert result.steps[0].step == "parse" and result.steps[0].ok is False
