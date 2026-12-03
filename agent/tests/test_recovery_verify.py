"""第 50 天：faults/verify.py 恢复验证判据单测（快慢恢复曲线 + 边界条件）。"""

from __future__ import annotations

import json
import threading
from dataclasses import FrozenInstanceError
from datetime import datetime
from typing import Any

import pytest

from faults.verify import VerifyResult, verify_recovery, verify_recovery_from_context


class FakeClock:
    """确定性虚拟单调时钟：sleep 时精确推进当前时间并记录睡眠列表。"""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class DepthCurve:
    """按序返回队列深度样本的采样器（溢出抛 BaseException 防止被 except Exception 吞掉）。"""

    def __init__(self, samples: list[Any]) -> None:
        self.samples = list(samples)
        self.calls = 0

    def __call__(self) -> int:
        index = self.calls
        self.calls += 1
        if index >= len(self.samples):
            raise SystemExit(f"sample_depth called more times than samples: {index + 1}")
        value = self.samples[index]
        if isinstance(value, Exception):
            raise value
        return value


def test_package_export_identity() -> None:
    import agent.faults as pkg_faults
    import agent.faults.verify as pkg_verify

    assert pkg_faults.VerifyResult is pkg_verify.VerifyResult
    assert pkg_faults.verify_recovery is pkg_verify.verify_recovery
    assert pkg_faults.verify_recovery_from_context is pkg_verify.verify_recovery_from_context


def test_fast_recovery_drop_to_zero_passes() -> None:
    clock = FakeClock()
    sampler = DepthCurve([100, 0])
    result = verify_recovery(
        sample_depth=sampler,
        recovery_timeout_s=60,
        sample_interval_s=5,
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
    )
    assert result.verified is True
    assert result.verified_at is not None
    assert result.verified_at.tzinfo is not None
    assert result.samples == (100, 0)
    assert result.reason == "queue_depth_dropped"
    assert clock.sleeps == [5.0]
    assert sampler.calls == 2


def test_fast_recovery_two_drops_passes() -> None:
    clock = FakeClock()
    sampler = DepthCurve([100, 40, 5])
    result = verify_recovery(
        sample_depth=sampler,
        recovery_timeout_s=60,
        sample_interval_s=5,
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
    )
    assert result.verified is True
    assert result.samples == (100, 40, 5)
    assert clock.sleeps == [5.0, 5.0]


def test_slow_recovery_with_plateau_then_two_drops_passes() -> None:
    clock = FakeClock()
    sampler = DepthCurve([500, 520, 520, 490, 450])
    result = verify_recovery(
        sample_depth=sampler,
        recovery_timeout_s=60,
        sample_interval_s=5,
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
    )
    assert result.verified is True
    assert result.samples == (500, 520, 520, 490, 450)


def test_timeout_rising_oscillating_flat_and_all_zero_fail() -> None:
    # timeout=13, interval=5 -> 采样 4 次（t=0, 5, 10, 13）
    for samples in (
        [500, 600, 700, 800],
        [500, 490, 495, 485],
        [500, 500, 500, 500],
        [0, 0, 0, 0],
    ):
        clock = FakeClock()
        sampler = DepthCurve(samples)
        result = verify_recovery(
            sample_depth=sampler,
            recovery_timeout_s=13,
            sample_interval_s=5,
            sleep_fn=clock.sleep,
            clock_fn=clock.clock,
        )
        assert result.verified is False
        assert result.verified_at is None
        assert result.reason == "recovery_timeout"
        assert result.samples == tuple(samples)
        assert clock.sleeps == [5.0, 5.0, 3.0]
        assert sampler.calls == 4


def test_rebound_resets_consecutive_drop_count() -> None:
    # timeout=15, interval=5 -> 采样 4 次（t=0, 5, 10, 15）
    # 100->80 下降1次；80->90 反弹归零；90->70 下降1次——不足连续2次
    clock = FakeClock()
    sampler = DepthCurve([100, 80, 90, 70])
    result = verify_recovery(
        sample_depth=sampler,
        recovery_timeout_s=15,
        sample_interval_s=5,
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
    )
    assert result.verified is False
    assert result.reason == "recovery_timeout"
    assert result.samples == (100, 80, 90, 70)


def test_transient_sample_error_resets_existing_drops_and_handles_json_decode_error() -> None:
    # 500->400 已计 1 次下降；随后暂态 JSONDecodeError（ValueError 子类）重置计数；
    # 300 成为新基线，200（drop=1），100（drop=2）才通过
    clock = FakeClock()
    sampler = DepthCurve(
        [500, 400, json.JSONDecodeError("bad gateway html", "", 0), 300, 200, 100]
    )
    result = verify_recovery(
        sample_depth=sampler,
        recovery_timeout_s=60,
        sample_interval_s=5,
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
    )
    assert result.verified is True
    assert result.samples == (500, 400, None, 300, 200, 100)
    assert sampler.calls == 6


def test_cancel_before_and_between_samples() -> None:
    clock = FakeClock()
    cancel = threading.Event()
    cancel.set()
    result = verify_recovery(
        sample_depth=DepthCurve([100]),
        recovery_timeout_s=60,
        sample_interval_s=5,
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
        cancel_event=cancel,
    )
    assert result.verified is False
    assert result.reason == "cancelled"
    assert result.samples == ()

    cancel2 = threading.Event()
    clock2 = FakeClock()
    sampler = DepthCurve([100])

    def cancel_during_sleep(seconds: float) -> None:
        clock2.sleep(seconds)
        cancel2.set()

    result2 = verify_recovery(
        sample_depth=sampler,
        recovery_timeout_s=60,
        sample_interval_s=5,
        sleep_fn=cancel_during_sleep,
        clock_fn=clock2.clock,
        cancel_event=cancel2,
    )
    assert result2.verified is False
    assert result2.reason == "cancelled"
    assert result2.samples == (100,)
    assert sampler.calls == 1


def test_last_sleep_truncates_to_remaining_deadline() -> None:
    clock = FakeClock()
    sampler = DepthCurve([500, 500, 500, 500])
    result = verify_recovery(
        sample_depth=sampler,
        recovery_timeout_s=13,
        sample_interval_s=5,
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
    )
    assert result.verified is False
    assert clock.sleeps == [5.0, 5.0, 3.0]
    assert result.samples == (500, 500, 500, 500)


def test_invalid_params_raise_value_error() -> None:
    sampler = DepthCurve([100])
    for bad_timeout in (0, -1, float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            verify_recovery(
                sample_depth=sampler,
                recovery_timeout_s=bad_timeout,
                sample_interval_s=5,
                sleep_fn=lambda _: None,
            )
    for bad_interval in (0, -5, float("nan"), True):
        with pytest.raises(ValueError):
            verify_recovery(
                sample_depth=sampler,
                recovery_timeout_s=60,
                sample_interval_s=bad_interval,
                sleep_fn=lambda _: None,
            )
    for bad_drops in (0, -1, True):
        with pytest.raises(ValueError):
            verify_recovery(
                sample_depth=sampler,
                recovery_timeout_s=60,
                sample_interval_s=5,
                required_drops=bad_drops,
                sleep_fn=lambda _: None,
            )
    with pytest.raises(ValueError):
        verify_recovery(
            sample_depth=DepthCurve([-1]),
            recovery_timeout_s=60,
            sample_interval_s=5,
            sleep_fn=lambda _: None,
        )
    with pytest.raises(ValueError):
        verify_recovery(
            sample_depth=DepthCurve([100.5]),
            recovery_timeout_s=60,
            sample_interval_s=5,
            sleep_fn=lambda _: None,
        )


def test_from_context_priority_none_fallback_and_cancel_inheritance() -> None:
    from faults import RunContext
    from faults.consumer_kill import ConsumerKillStrategy

    plan = ConsumerKillStrategy().plan({})

    # 显式参数优先于 ctx.extra
    clock1 = FakeClock()
    ctx1 = RunContext(
        task_id="t50",
        execution_id="e50",
        plan=plan,
        extra={"recovery_timeout_s": 50, "sample_interval_s": 10},
    )
    res1 = verify_recovery_from_context(
        ctx1,
        sample_depth=DepthCurve([300, 200, 100]),
        sample_interval_s=2,
        sleep_fn=clock1.sleep,
        clock_fn=clock1.clock,
    )
    assert res1.verified is True
    assert clock1.sleeps == [2.0, 2.0]

    # ctx.extra 显式为 None 时回退默认值（5.0s）
    clock2 = FakeClock()
    ctx2 = RunContext(
        task_id="t50",
        execution_id="e50",
        plan=plan,
        extra={"recovery_timeout_s": None, "sample_interval_s": None},
    )
    res2 = verify_recovery_from_context(
        ctx2,
        sample_depth=DepthCurve([300, 200, 100]),
        sleep_fn=clock2.sleep,
        clock_fn=clock2.clock,
    )
    assert res2.verified is True
    assert clock2.sleeps == [5.0, 5.0]

    # 继承 ctx.cancel_event
    cancel = threading.Event()
    cancel.set()
    ctx3 = RunContext(task_id="t50", execution_id="e50", plan=plan, cancel_event=cancel)
    res3 = verify_recovery_from_context(
        ctx3, sample_depth=DepthCurve([300]), sleep_fn=lambda _: None
    )
    assert res3.verified is False
    assert res3.reason == "cancelled"


def test_verify_result_immutability_and_datetime_guards() -> None:
    result = VerifyResult(
        verified=False, verified_at=None, samples=(1, 2), reason="recovery_timeout"
    )
    with pytest.raises(FrozenInstanceError):
        result.verified = True  # type: ignore[misc]

    with pytest.raises(ValueError, match="verified_at is required"):
        VerifyResult(verified=True, verified_at=None, samples=(2, 1, 0), reason="ok")

    naive = datetime(2026, 12, 3, 12, 0, 0)
    with pytest.raises(ValueError, match="timezone-aware"):
        VerifyResult(verified=True, verified_at=naive, samples=(2, 1, 0), reason="ok")
