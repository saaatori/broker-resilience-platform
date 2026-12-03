"""第 51 天：recovery/manager.py 兜底清理单测（mock execute/cleanup）。"""

from __future__ import annotations

import signal
import threading
from datetime import UTC, datetime
from typing import Any

import pytest

from faults.base import (
    FaultHandle,
    FaultPlan,
    RecoveryReport,
    RunContext,
    StageTimeoutError,
    StageTimeouts,
)
from recovery.manager import (
    _HandleCapture,
    install_signal_guard,
    run_with_forced_cleanup,
)


class RecordingStrategy:
    """记录四段调用与注入句柄的假策略。"""

    name = "fake_fault"

    def __init__(
        self,
        *,
        fail_stage: str | None = None,
        recover_error: Exception | None = None,
        recover_error_on_call: int | None = None,
    ) -> None:
        self.calls: list[str] = []
        self._fail_stage = fail_stage
        self._recover_error = recover_error
        self._recover_error_on_call = recover_error_on_call

    def plan(self, cfg: dict[str, Any]) -> FaultPlan:
        self.calls.append("plan")
        if self._fail_stage == "plan":
            raise RuntimeError("plan failed")
        return FaultPlan(
            strategy=self.name,
            target=cfg.get("target", "consumer"),
            inject_at_s=cfg.get("inject_at_s", 0),
            duration_s=cfg.get("duration_s", 0),
            params=dict(cfg),
        )

    def inject(self, ctx: RunContext) -> FaultHandle:
        self.calls.append("inject")
        if self._fail_stage == "inject":
            raise StageTimeoutError("inject", 30.0)
        return FaultHandle(
            strategy=self.name,
            target=ctx.plan.target,
            injected_at=datetime.now(UTC),
            metadata={},
        )

    def recover(self, handle: FaultHandle) -> RecoveryReport:
        self.calls.append("recover")
        if self._recover_error is not None and (
            self._recover_error_on_call is None
            or self.calls.count("recover") >= self._recover_error_on_call
        ):
            raise self._recover_error
        return RecoveryReport(recovered=True, recovered_at=datetime.now(UTC), detail="ok")

    def verify(self, ctx: RunContext) -> bool:
        self.calls.append("verify")
        if self._fail_stage == "verify":
            raise RuntimeError("verify failed")
        return True


class RecordingCleanup:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls: list[tuple[Any, str, str | None]] = []
        self._error = error

    def __call__(self, client: Any, task_id: str, execution_id: str | None) -> None:
        self.calls.append((client, task_id, execution_id))
        if self._error is not None:
            raise self._error


def _run(strategy, cleanup, **kwargs: Any):
    return run_with_forced_cleanup(
        strategy,
        {"inject_at_s": 0, "duration_s": 0},
        docker_client="fake-docker",
        task_id="t51",
        execution_id="e51",
        sleep_fn=lambda _: None,
        cleanup_fn=cleanup,
        **kwargs,
    )


def test_package_export_identity() -> None:
    import agent.recovery as pkg_recovery
    import agent.recovery.manager as pkg_manager

    assert pkg_recovery.run_with_forced_cleanup is pkg_manager.run_with_forced_cleanup
    assert pkg_recovery.install_signal_guard is pkg_manager.install_signal_guard


def test_success_path_returns_result_without_cleanup() -> None:
    strategy = RecordingStrategy()
    cleanup = RecordingCleanup()

    result = _run(strategy, cleanup)

    assert strategy.calls == ["plan", "inject", "recover", "verify"]
    assert cleanup.calls == []
    assert result.verified is True
    assert result.verified_at is not None


@pytest.mark.parametrize(
    ("fail_stage", "expected_exc"),
    [("plan", RuntimeError), ("inject", StageTimeoutError)],
)
def test_plan_or_inject_failure_forces_cleanup_without_recover(
    fail_stage: str, expected_exc: type[BaseException]
) -> None:
    strategy = RecordingStrategy(fail_stage=fail_stage)
    cleanup = RecordingCleanup()

    with pytest.raises(expected_exc):
        _run(strategy, cleanup)

    assert cleanup.calls == [("fake-docker", "t51", "e51")]
    assert "recover" not in strategy.calls


def test_verify_failure_forces_recover_then_cleanup() -> None:
    strategy = RecordingStrategy(fail_stage="verify")
    cleanup = RecordingCleanup()

    with pytest.raises(RuntimeError, match="verify failed"):
        _run(strategy, cleanup)

    # plan/inject 正常 + execute_strategy 正常 recover + 兜底 recover + verify 失败
    assert strategy.calls == ["plan", "inject", "recover", "verify", "recover"]
    assert cleanup.calls == [("fake-docker", "t51", "e51")]


def test_keyboard_interrupt_during_duration_forces_recover_and_cleanup() -> None:
    strategy = RecordingStrategy()
    cleanup = RecordingCleanup()

    def abort_sleep(_: float) -> None:
        raise KeyboardInterrupt("cancelled")

    with pytest.raises(KeyboardInterrupt):
        run_with_forced_cleanup(
            strategy,
            {"duration_s": 10},
            docker_client="fake-docker",
            task_id="t51",
            execution_id="e51",
            sleep_fn=abort_sleep,
            cleanup_fn=cleanup,
        )

    # execute_strategy 内部 duration 兜底 recover 一次 + manager 兜底再 recover 一次
    assert strategy.calls.count("recover") == 2
    assert cleanup.calls == [("fake-docker", "t51", "e51")]


def test_fallback_recover_failure_does_not_mask_original() -> None:
    # 第 1 次 recover（execute_strategy 正常路径）成功；第 2 次（manager 兜底）抛错
    strategy = RecordingStrategy(
        fail_stage="verify",
        recover_error=RuntimeError("recover boom"),
        recover_error_on_call=2,
    )
    cleanup = RecordingCleanup()

    with pytest.raises(RuntimeError, match="verify failed"):
        _run(strategy, cleanup)

    # execute_strategy 正常 recover 1 次 + manager 兜底 recover 1 次
    assert strategy.calls.count("recover") == 2
    assert cleanup.calls == [("fake-docker", "t51", "e51")]


def test_cleanup_failure_does_not_mask_original() -> None:
    strategy = RecordingStrategy(fail_stage="plan")
    cleanup = RecordingCleanup(error=RuntimeError("cleanup boom"))

    with pytest.raises(RuntimeError, match="plan failed"):
        _run(strategy, cleanup)

    assert cleanup.calls == [("fake-docker", "t51", "e51")]


def test_recover_stage_timeout_skips_second_recover() -> None:
    release = threading.Event()
    strategy = RecordingStrategy()

    def slow_recover(handle: FaultHandle) -> RecoveryReport:
        strategy.calls.append("recover")
        release.wait(timeout=2.0)
        return RecoveryReport(recovered=True, recovered_at=datetime.now(UTC), detail="slow")

    strategy.recover = slow_recover  # type: ignore[method-assign]
    cleanup = RecordingCleanup()

    try:
        with pytest.raises(StageTimeoutError) as exc_info:
            run_with_forced_cleanup(
                strategy,
                {"inject_at_s": 0, "duration_s": 0},
                docker_client="fake-docker",
                task_id="t51",
                execution_id="e51",
                sleep_fn=lambda _: None,
                cleanup_fn=cleanup,
                timeouts=StageTimeouts(recover_s=0.05),
            )
    finally:
        release.set()

    assert exc_info.value.stage == "recover"
    # recover 段超时 → 跳过兜底二次 recover（守护线程可能仍在执行），只清理
    assert strategy.calls.count("recover") == 1
    assert cleanup.calls == [("fake-docker", "t51", "e51")]


def test_system_exit_triggers_cleanup_and_reraises() -> None:
    strategy = RecordingStrategy()
    cleanup = RecordingCleanup()

    def execute_raises(inner, cfg, **_kwargs: Any) -> None:
        raise SystemExit(3)

    with pytest.raises(SystemExit):
        run_with_forced_cleanup(
            strategy,
            {"inject_at_s": 0, "duration_s": 0},
            task_id="t51",
            execution_id="e51",
            docker_client="fake-docker",
            sleep_fn=lambda _: None,
            cleanup_fn=cleanup,
            execute_fn=execute_raises,
        )

    assert cleanup.calls == [("fake-docker", "t51", "e51")]


def test_execute_fn_override_and_cancel_event_passthrough() -> None:
    strategy = RecordingStrategy()
    cleanup = RecordingCleanup()
    sentinel_result = object()
    cancel_event = threading.Event()
    captured: dict[str, Any] = {}

    def fake_execute(inner, cfg, **kwargs: Any) -> object:
        captured.update(kwargs)
        captured["inner"] = inner
        return sentinel_result

    result = run_with_forced_cleanup(
        strategy,
        {"inject_at_s": 0, "duration_s": 0},
        task_id="t51",
        execution_id="e51",
        docker_client="fake-docker",
        sleep_fn=lambda _: None,
        cleanup_fn=cleanup,
        execute_fn=fake_execute,
        cancel_event=cancel_event,
    )

    assert result is sentinel_result
    assert captured["cancel_event"] is cancel_event
    assert captured["task_id"] == "t51"
    assert captured["execution_id"] == "e51"
    assert isinstance(captured["inner"], _HandleCapture)
    assert captured["inner"].inner is strategy
    assert cleanup.calls == []


def test_signal_guard_converts_signals_and_restores() -> None:
    restore = install_signal_guard()
    try:
        handler = signal.getsignal(signal.SIGINT)
        assert callable(handler)
        # 直接调用注册的处理器，验证转换为 KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            handler(signal.SIGINT, None)
        sigbreak = getattr(signal, "SIGBREAK", None)
        if sigbreak is not None:
            break_handler = signal.getsignal(sigbreak)
            assert callable(break_handler)
            with pytest.raises(KeyboardInterrupt):
                break_handler(sigbreak, None)
    finally:
        restore()

    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_signal_guard_in_non_main_thread_is_noop() -> None:
    result: list[Any] = []

    def target() -> None:
        result.append(install_signal_guard())

    thread = threading.Thread(target=target)
    thread.start()
    thread.join()

    assert result == [None]
