"""故障策略协议与四段执行框架（M3 第 46 天，实施规划 §3 决策 10 / §10）。

所有故障策略实现 FaultStrategy 四段协议：plan → inject → recover → verify。
每段调用均受跨平台超时保护（daemon 线程 + join(timeout)，规避 Windows 无 SIGALRM
及 ThreadPoolExecutor 退出阻塞问题）。注意：Python 无法强杀工作线程，策略实现
自身须为底层 I/O（Docker/HTTP/AMQP）配置超时。
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


def _validate_number(name: str, value: float, *, allow_zero: bool) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    if allow_zero:
        if value < 0:
            raise ValueError(f"{name} must be >= 0, got {value!r}")
    elif value <= 0:
        raise ValueError(f"{name} must be > 0, got {value!r}")


def _validate_aware_datetime(name: str, value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware datetime, got {value!r}")


class StageTimeoutError(TimeoutError):
    """单阶段执行超过约定超时时间时抛出。"""

    def __init__(self, stage: str, timeout_s: float) -> None:
        self.stage = stage
        self.timeout_s = timeout_s
        super().__init__(f"fault stage '{stage}' timed out after {timeout_s}s")


@dataclass(frozen=True)
class FaultPlan:
    """plan 阶段产出的故障执行计划。"""

    strategy: str
    target: str
    inject_at_s: float
    duration_s: float
    params: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.strategy, str) or not self.strategy.strip():
            raise ValueError(f"strategy must be a non-empty string, got {self.strategy!r}")
        if not isinstance(self.target, str) or not self.target.strip():
            raise ValueError(f"target must be a non-empty string, got {self.target!r}")
        _validate_number("inject_at_s", self.inject_at_s, allow_zero=True)
        _validate_number("duration_s", self.duration_s, allow_zero=True)


@dataclass(frozen=True)
class RunContext:
    """注入与验证阶段共享的执行上下文。"""

    task_id: str
    execution_id: str
    plan: FaultPlan
    docker_client: Any = None
    extra: dict[str, Any] = field(default_factory=dict)
    cancel_event: threading.Event = field(default_factory=threading.Event)


@dataclass(frozen=True)
class FaultHandle:
    """inject 阶段返回的故障句柄，供 recover 阶段精准恢复。"""

    strategy: str
    target: str
    injected_at: datetime
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _validate_aware_datetime("injected_at", self.injected_at)


@dataclass(frozen=True)
class RecoveryReport:
    """recover 阶段返回的恢复报告。"""

    recovered: bool
    recovered_at: datetime | None = None
    detail: str = ""

    def __post_init__(self) -> None:
        if self.recovered and self.recovered_at is None:
            raise ValueError("recovered_at is required when recovered is True")
        if self.recovered_at is not None:
            _validate_aware_datetime("recovered_at", self.recovered_at)


@dataclass(frozen=True)
class StageTimeouts:
    """四段各自的超时保护上限（秒，均须为有限正数）。

    verify_s 默认 75.0s（高于典型 recovery_timeout_s=60s，预留 15s 裕量避免
    正常恢复判据返回 False 与硬超时 StageTimeoutError 竞态）。
    """

    plan_s: float = 10.0
    inject_s: float = 30.0
    recover_s: float = 30.0
    verify_s: float = 75.0

    def __post_init__(self) -> None:
        for field_name in ("plan_s", "inject_s", "recover_s", "verify_s"):
            _validate_number(field_name, getattr(self, field_name), allow_zero=False)


@dataclass(frozen=True)
class FaultRunResult:
    """execute_strategy 四段完整执行结果。"""

    plan: FaultPlan
    handle: FaultHandle
    recovery: RecoveryReport
    verified: bool
    verified_at: datetime | None


@runtime_checkable
class FaultStrategy(Protocol):
    """故障注入策略四段协议（实施规划 §10）。"""

    name: str

    def plan(self, cfg: dict[str, Any]) -> FaultPlan: ...

    def inject(self, ctx: RunContext) -> FaultHandle: ...

    def recover(self, handle: FaultHandle) -> RecoveryReport: ...

    def verify(self, ctx: RunContext) -> bool: ...


def run_with_timeout[T](
    stage: str,
    timeout_s: float,
    fn: Callable[[], T],
    *,
    cancel_event: threading.Event | None = None,
) -> T:
    """在守护线程中执行 fn，超时置位 cancel_event 并立即抛出 StageTimeoutError。"""
    _validate_number("timeout_s", timeout_s, allow_zero=False)

    outcome: dict[str, Any] = {}

    def _target() -> None:
        try:
            outcome["value"] = fn()
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=_target, name=f"fault-{stage}", daemon=True)
    thread.start()
    thread.join(timeout=timeout_s)

    if thread.is_alive():
        if cancel_event is not None:
            cancel_event.set()
        logger.warning(
            "fault stage '%s' timed out after %ss (thread=%s still alive)",
            stage,
            timeout_s,
            thread.name,
        )
        raise StageTimeoutError(stage, timeout_s)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def execute_strategy(
    strategy: FaultStrategy,
    cfg: dict[str, Any],
    *,
    task_id: str,
    execution_id: str,
    docker_client: Any = None,
    timeouts: StageTimeouts | None = None,
    extra: dict[str, Any] | None = None,
    cancel_event: threading.Event | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> FaultRunResult:
    """按 plan → inject → recover → verify 顺序执行故障策略，每段加超时保护。

    inject 成功后若在 duration_s 等待期间发生异常，先在超时保护下兜底调用
    strategy.recover(handle)，再重新抛出原始异常。
    若 recover 返回 recovered=False，则跳过 verify 并置 verified=False, verified_at=None。
    """
    stage_timeouts = timeouts if timeouts is not None else StageTimeouts()
    event = cancel_event if cancel_event is not None else threading.Event()

    plan = run_with_timeout(
        "plan", stage_timeouts.plan_s, lambda: strategy.plan(cfg), cancel_event=event
    )
    ctx = RunContext(
        task_id=task_id,
        execution_id=execution_id,
        plan=plan,
        docker_client=docker_client,
        extra=dict(extra) if extra is not None else {},
        cancel_event=event,
    )

    if plan.inject_at_s > 0:
        sleep_fn(plan.inject_at_s)

    handle = run_with_timeout(
        "inject", stage_timeouts.inject_s, lambda: strategy.inject(ctx), cancel_event=event
    )

    try:
        if plan.duration_s > 0:
            sleep_fn(plan.duration_s)
    except BaseException:
        try:
            run_with_timeout(
                "recover",
                stage_timeouts.recover_s,
                lambda: strategy.recover(handle),
                cancel_event=event,
            )
        except BaseException:
            logger.exception("fallback recover failed after duration wait error")
        raise

    recovery = run_with_timeout(
        "recover",
        stage_timeouts.recover_s,
        lambda: strategy.recover(handle),
        cancel_event=event,
    )

    if not recovery.recovered:
        return FaultRunResult(
            plan=plan,
            handle=handle,
            recovery=recovery,
            verified=False,
            verified_at=None,
        )

    verified = run_with_timeout(
        "verify", stage_timeouts.verify_s, lambda: strategy.verify(ctx), cancel_event=event
    )
    if not isinstance(verified, bool):
        raise TypeError(f"verify must return bool, got {type(verified).__name__}")
    verified_at = datetime.now(UTC) if verified else None

    return FaultRunResult(
        plan=plan,
        handle=handle,
        recovery=recovery,
        verified=verified,
        verified_at=verified_at,
    )
