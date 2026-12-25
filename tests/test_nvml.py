"""NvmlSampler against a fake pynvml: init and shutdown stay balanced."""

from __future__ import annotations

import sys
import types

from vramstoker.agent.nvml import NvmlSampler


class _NVMLError(Exception):
    pass


def _fake_pynvml(monkeypatch) -> types.SimpleNamespace:
    calls = types.SimpleNamespace(init=0, shutdown=0)
    mod = types.ModuleType("pynvml")
    mod.NVMLError = _NVMLError

    def init() -> None:
        calls.init += 1

    def shutdown() -> None:
        calls.shutdown += 1

    def count() -> int:
        raise _NVMLError("GPU is lost")  # a persistent failure, every poll

    mod.nvmlInit, mod.nvmlShutdown, mod.nvmlDeviceGetCount = init, shutdown, count
    monkeypatch.setitem(sys.modules, "pynvml", mod)
    return calls


def test_failed_samples_do_not_leak_nvml_inits(monkeypatch) -> None:
    calls = _fake_pynvml(monkeypatch)
    sampler = NvmlSampler()
    errors = [sampler.sample().error for _ in range(3)]
    sampler.close()
    assert all(e and "GPU is lost" in e for e in errors)
    assert (calls.init, calls.shutdown) == (3, 3)


def _one_card(monkeypatch, power) -> None:
    """A fake pynvml with one card. *power* is the milliwatt reading, or an exception class to raise for it."""
    mod = types.ModuleType("pynvml")
    mod.NVMLError = _NVMLError
    mod.NVMLError_NotFound = type("NVMLError_NotFound", (_NVMLError,), {})

    def power_usage(_handle) -> int:
        if isinstance(power, type):
            raise power("Not Supported")
        return power

    mod.nvmlInit = mod.nvmlShutdown = lambda: None
    mod.nvmlDeviceGetCount = lambda: 1
    mod.nvmlDeviceGetHandleByIndex = lambda idx: idx
    mod.nvmlDeviceGetMemoryInfo = lambda _h: types.SimpleNamespace(total=8 << 30, free=6 << 30, used=2 << 30)
    mod.nvmlDeviceGetUtilizationRates = lambda _h: types.SimpleNamespace(gpu=40)
    mod.nvmlDeviceGetCudaComputeCapability = lambda _h: (8, 9)
    mod.nvmlDeviceGetName = lambda _h: "RTX 4060"
    mod.nvmlDeviceGetUUID = lambda _h: "GPU-1"
    mod.nvmlDeviceGetPowerUsage = power_usage
    mod.nvmlDeviceGetComputeRunningProcesses = mod.nvmlDeviceGetGraphicsRunningProcesses = lambda _h: []
    mod.nvmlDeviceGetProcessUtilization = lambda _h, _ts: []
    monkeypatch.setitem(sys.modules, "pynvml", mod)


def test_power_draw_is_reported_in_watts(monkeypatch) -> None:
    _one_card(monkeypatch, 87_654)
    sample = NvmlSampler().sample()
    assert sample.error is None and sample.gpus[0].power_w == 87.7


def test_a_card_with_no_power_sensor_reports_none_not_zero(monkeypatch) -> None:
    _one_card(monkeypatch, _NVMLError)
    sample = NvmlSampler().sample()
    assert sample.error is None and sample.gpus[0].power_w is None and sample.gpus[0].used_mb == 2048
