"""第 46 天：faults/base.py 协议、超时保护与四段调用顺序单测。"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from typing import Any

import pytest

from faults.base import (
    FaultHandle,
    FaultPlan,
    FaultRunResult,
    FaultStrategy,
    RecoveryReport,
    RunContext,
    StageTimeoutError,
    StageTimeouts,
    execute_strategy,
    run_with_timeout,
)


class FakeStrategy:
    """记录四段调用顺序与参数的假策略。"""

    name = "fake_fault"

    def __init__(
        self,
        *,
        recovered: bool = True,
        verify_result: Any = True,
        slow_stage: str | None = None,
        slow_event: threading.Event | None = None,
        fail_stage: str | None = None,
    ) -> None:
        self.calls: list[str] = []
        self.received_cfg: dict[str, Any] | None = None
        self.received_inject_ctx: RunContext | None = None
        self.received_recover_handle: FaultHandle | None = None
        self.received_verify_ctx: RunContext | None = None
        self._recovered = recovered
        self._verify_result = verify_result
        self._slow_stage = slow_stage
        self._slow_event = slow_event
        self._fail_stage = fail_stage

    def _maybe_block_or_fail(self, stage: str) -> None:
        if self._slow_stage == stage and self._slow_event is not None:
            self._slow_event.wait(timeout=2.0)
        if self._fail_stage == stage:
            raise RuntimeError(f"{stage} failed")

    def plan(self, cfg: dict[str, Any]) -> FaultPlan:
        self.calls.append("plan")
        self._maybe_block_or_fail("plan")
        self.received_cfg = cfg
        return FaultPlan(
            strategy=self.name,
            target=cfg.get("target", "consumer-1"),
            inject_at_s=float(cfg.get("inject_at_s", 0)),
            duration_s=float(cfg.get("duration_s", 0)),
            params=dict(cfg),
        )

    def inject(self, ctx: RunContext) -> FaultHandle:
        self.calls.append("inject")
        self._maybe_block_or_fail("inject")
        self.received_inject_ctx = ctx
        return FaultHandle(
            strategy=self.name,
            target=ctx.plan.target,
            injected_at=datetime.now(UTC),
            metadata={"execution_id": ctx.execution_id},
        )

    def recover(self, handle: FaultHandle) -> RecoveryReport:
        self.calls.append("recover")
        self._maybe_block_or_fail("recover")
        self.received_recover_handle = handle
        return RecoveryReport(
            recovered=self._recovered,
            recovered_at=datetime.now(UTC) if self._recovered else None,
            detail="fake recovered" if self._recovered else "recover failed",
        )

    def verify(self, ctx: RunContext) -> bool:
        self.calls.append("verify")
        self._maybe_block_or_fail("verify")
        self.received_verify_ctx = ctx
        return self._verify_result


def test_package_import_identity() -> None:
    import agent.faults as pkg_faults
    import agent.faults.base as pkg_base

    assert pkg_faults.StageTimeoutError is pkg_base.StageTimeoutError


def test_fake_strategy_satisfies_protocol_and_incomplete_does_not() -> None:
    assert isinstance(FakeStrategy(), FaultStrategy)

    class MissingVerify:
        name = "incomplete"

        def plan(self, cfg: dict[str, Any]) -> FaultPlan: ...
        def inject(self, ctx: RunContext) -> FaultHandle: ...
        def recover(self, handle: FaultHandle) -> RecoveryReport: ...

    assert not isinstance(MissingVerify(), FaultStrategy)


def test_execute_strategy_calls_four_stages_in_order() -> None:
    strategy = FakeStrategy(verify_result=True)
    sleeps: list[float] = []
    cfg = {"target": "consumer-a", "inject_at_s": 5, "duration_s": 10}
    extra = {"queue": "q.test"}

    result = execute_strategy(
        strategy,
        cfg,
        task_id="task-1",
        execution_id="exec-1",
        docker_client="fake-docker",
        extra=extra,
        sleep_fn=sleeps.append,
    )

    assert isinstance(result, FaultRunResult)
    assert strategy.calls == ["plan", "inject", "recover", "verify"]
    assert sleeps == [5.0, 10.0]
    assert strategy.received_cfg == cfg
    assert strategy.received_inject_ctx is not None
    assert strategy.received_inject_ctx.task_id == "task-1"
    assert strategy.received_inject_ctx.execution_id == "exec-1"
    assert strategy.received_inject_ctx.docker_client == "fake-docker"
    assert strategy.received_inject_ctx.extra == {"queue": "q.test"}
    assert strategy.received_inject_ctx.extra is not extra
    assert strategy.received_recover_handle == result.handle
    assert strategy.received_verify_ctx == strategy.received_inject_ctx
    assert result.plan.target == "consumer-a"
    assert result.recovery.recovered is True
    assert result.verified is True
    assert result.verified_at is not None
    assert result.verified_at.tzinfo is not None


def test_execute_strategy_empty_cfg_and_default_extra() -> None:
    strategy = FakeStrategy()
    sleeps: list[float] = []

    execute_strategy(
        strategy,
        {},
        task_id="task-1",
        execution_id="exec-1",
        sleep_fn=sleeps.append,
    )

    assert strategy.calls == ["plan", "inject", "recover", "verify"]
    assert sleeps == []
    assert strategy.received_inject_ctx is not None
    assert strategy.received_inject_ctx.extra == {}


def test_execute_strategy_verify_false_sets_verified_at_none() -> None:
    strategy = FakeStrategy(verify_result=False)

    result = execute_strategy(
        strategy,
        {"inject_at_s": 0, "duration_s": 0},
        task_id="task-1",
        execution_id="exec-1",
        sleep_fn=lambda _: None,
    )

    assert strategy.calls == ["plan", "inject", "recover", "verify"]
    assert result.verified is False
    assert result.verified_at is None


def test_execute_strategy_skips_verify_when_recover_returns_false() -> None:
    strategy = FakeStrategy(recovered=False, verify_result=True)

    result = execute_strategy(
        strategy,
        {"inject_at_s": 0, "duration_s": 0},
        task_id="task-1",
        execution_id="exec-1",
        sleep_fn=lambda _: None,
    )

    assert strategy.calls == ["plan", "inject", "recover"]
    assert result.recovery.recovered is False
    assert result.recovery.recovered_at is None
    assert result.verified is False
    assert result.verified_at is None


def test_execute_strategy_fallback_recovers_on_duration_sleep_error() -> None:
    strategy = FakeStrategy()

    def abort_sleep(_: float) -> None:
        raise KeyboardInterrupt("cancelled")

    with pytest.raises(KeyboardInterrupt, match="cancelled"):
        execute_strategy(
            strategy,
            {"inject_at_s": 0, "duration_s": 10},
            task_id="task-1",
            execution_id="exec-1",
            sleep_fn=abort_sleep,
        )

    assert strategy.calls == ["plan", "inject", "recover"]
    assert strategy.received_recover_handle is not None


def test_execute_strategy_rejects_non_bool_verify_return() -> None:
    strategy = FakeStrategy(verify_result="false")

    with pytest.raises(TypeError, match="verify must return bool"):
        execute_strategy(
            strategy,
            {},
            task_id="task-1",
            execution_id="exec-1",
            sleep_fn=lambda _: None,
        )


def test_run_with_timeout_raises_stage_timeout_without_blocking() -> None:
    release = threading.Event()
    start = time.monotonic()
    try:
        with pytest.raises(StageTimeoutError) as exc_info:
            run_with_timeout("inject", 0.05, lambda: release.wait(timeout=2.0))
        elapsed = time.monotonic() - start
    finally:
        release.set()

    assert exc_info.value.stage == "inject"
    assert exc_info.value.timeout_s == 0.05
    assert elapsed < 0.5


@pytest.mark.parametrize(
    ("stage", "expected_calls"),
    [
        ("plan", ["plan"]),
        ("inject", ["plan", "inject"]),
        ("recover", ["plan", "inject", "recover"]),
        ("verify", ["plan", "inject", "recover", "verify"]),
    ],
)
def test_execute_strategy_stage_timeout_propagates_and_short_circuits(
    stage: str, expected_calls: list[str]
) -> None:
    release = threading.Event()
    strategy = FakeStrategy(slow_stage=stage, slow_event=release)
    timeout_kwargs = {
        "plan_s": 5.0,
        "inject_s": 5.0,
        "recover_s": 5.0,
        "verify_s": 5.0,
        f"{stage}_s": 0.05,
    }
    timeouts = StageTimeouts(**timeout_kwargs)

    try:
        with pytest.raises(StageTimeoutError) as exc_info:
            execute_strategy(
                strategy,
                {},
                task_id="task-1",
                execution_id="exec-1",
                timeouts=timeouts,
                sleep_fn=lambda _: None,
            )
    finally:
        release.set()

    assert exc_info.value.stage == stage
    assert exc_info.value.timeout_s == 0.05
    assert strategy.calls == expected_calls


@pytest.mark.parametrize(
    ("stage", "expected_calls"),
    [
        ("plan", ["plan"]),
        ("inject", ["plan", "inject"]),
        ("recover", ["plan", "inject", "recover"]),
        ("verify", ["plan", "inject", "recover", "verify"]),
    ],
)
def test_execute_strategy_inner_exception_propagates_and_short_circuits(
    stage: str, expected_calls: list[str]
) -> None:
    strategy = FakeStrategy(fail_stage=stage)

    with pytest.raises(RuntimeError, match=f"{stage} failed"):
        execute_strategy(
            strategy,
            {},
            task_id="task-1",
            execution_id="exec-1",
            sleep_fn=lambda _: None,
        )

    assert strategy.calls == expected_calls


@pytest.mark.parametrize("bad_timeout", [0, -1.0, float("nan"), float("inf"), True, False])
def test_invalid_timeout_raises_value_error(bad_timeout: Any) -> None:
    with pytest.raises(ValueError):
        run_with_timeout("plan", bad_timeout, lambda: None)

    for field_name in ("plan_s", "inject_s", "recover_s", "verify_s"):
        with pytest.raises(ValueError):
            StageTimeouts(**{field_name: bad_timeout})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"strategy": "", "target": "c1", "inject_at_s": 0, "duration_s": 0},
        {"strategy": "s1", "target": "  ", "inject_at_s": 0, "duration_s": 0},
        {"strategy": "s1", "target": "c1", "inject_at_s": -1, "duration_s": 0},
        {"strategy": "s1", "target": "c1", "inject_at_s": 0, "duration_s": -0.1},
        {"strategy": "s1", "target": "c1", "inject_at_s": float("nan"), "duration_s": 0},
        {"strategy": "s1", "target": "c1", "inject_at_s": 0, "duration_s": float("inf")},
        {"strategy": "s1", "target": "c1", "inject_at_s": True, "duration_s": 0},
    ],
)
def test_invalid_fault_plan_raises_value_error(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        FaultPlan(**kwargs)


def test_naive_datetime_rejected_in_handle_and_report() -> None:
    naive = datetime(2026, 12, 2, 12, 0, 0)
    with pytest.raises(ValueError, match="timezone-aware"):
        FaultHandle(strategy="s", target="t", injected_at=naive)
    with pytest.raises(ValueError, match="timezone-aware"):
        RecoveryReport(recovered=True, recovered_at=naive)
    with pytest.raises(ValueError, match="recovered_at is required"):
        RecoveryReport(recovered=True, recovered_at=None)


def test_timeout_sets_cancel_event_and_default_verify_margin() -> None:
    assert StageTimeouts().verify_s > 60.0

    cancel_event = threading.Event()
    strategy = FakeStrategy(slow_stage="verify", slow_event=cancel_event)
    timeouts = StageTimeouts(verify_s=0.05)

    with pytest.raises(StageTimeoutError) as exc_info:
        execute_strategy(
            strategy,
            {},
            task_id="task-1",
            execution_id="exec-1",
            timeouts=timeouts,
            cancel_event=cancel_event,
            sleep_fn=lambda _: None,
        )

    assert exc_info.value.stage == "verify"
    assert cancel_event.is_set()
    assert strategy.received_inject_ctx is not None
    assert strategy.received_inject_ctx.cancel_event is cancel_event
