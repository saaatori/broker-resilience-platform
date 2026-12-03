"""recovery/manager.py 故障执行异常路径兜底（M3 第 51 天，实施规划 §3 决策 10）。

run_with_forced_cleanup 包装 faults.base.execute_strategy：任何异常退出路径
（阶段异常/超时/取消/信号中断）都先尽力 recover（有句柄时，超时保护、失败只记
日志），再强制清理实验环境（默认 lab_factory.down，label 白名单销毁），最后
重抛原始异常——兜底失败不掩盖原始异常。正常成功路径不清理（环境清理归执行器
_teardown，避免双重销毁）。

口径注记：
- 原始异常是 recover 段 StageTimeoutError 时跳过兜底二次 recover——超时守护
  线程可能仍在执行 recover（并发重入），直接交由强制清理收口；策略 recover
  仍应实现为幂等/可重入。
- inject 段超时后守护线程的句柄可能晚到（capturing.handle 为 None），此时只清理。

install_signal_guard 把 SIGINT/SIGTERM/SIGBREAK 转为 KeyboardInterrupt，
确保 try/except BaseException 的兜底在进程被信号中断时依然执行；仅在主线程
注册（signal.signal 限制），返回恢复函数，非主线程返回 None。Windows 上
SIGTERM/os.kill 硬杀（TerminateProcess）不经处理器——该场景依赖第 52 天
孤儿清扫 + Go 清理任务双保险兜底（决策 10 的既定设计）。
"""

from __future__ import annotations

import logging
import signal
import time
from collections.abc import Callable
from typing import Any

if __package__ and __package__.startswith("agent."):
    from ..envmgr import lab_factory
    from ..faults.base import (
        FaultHandle,
        FaultRunResult,
        StageTimeoutError,
        StageTimeouts,
        execute_strategy,
        run_with_timeout,
    )
else:
    from envmgr import lab_factory
    from faults.base import (
        FaultHandle,
        FaultRunResult,
        StageTimeoutError,
        StageTimeouts,
        execute_strategy,
        run_with_timeout,
    )

logger = logging.getLogger(__name__)


class _HandleCapture:
    """代理策略：inject 成功时记录句柄，供异常路径兜底 recover 使用。"""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.handle: FaultHandle | None = None

    @property
    def name(self) -> str:
        return self.inner.name

    def plan(self, cfg: dict[str, Any]):
        return self.inner.plan(cfg)

    def inject(self, ctx: Any) -> FaultHandle:
        handle = self.inner.inject(ctx)
        self.handle = handle
        return handle

    def recover(self, handle: FaultHandle):
        return self.inner.recover(handle)

    def verify(self, ctx: Any) -> bool:
        return self.inner.verify(ctx)


def run_with_forced_cleanup(
    strategy: Any,
    cfg: dict[str, Any],
    *,
    task_id: str,
    execution_id: str,
    docker_client: Any = None,
    timeouts: StageTimeouts | None = None,
    extra: dict[str, Any] | None = None,
    cancel_event: Any | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    execute_fn: Callable[..., FaultRunResult] | None = None,
    cleanup_fn: Callable[[Any, str, str | None], None] | None = None,
) -> FaultRunResult:
    """执行故障策略；异常路径强制 recover（有句柄时）+ 实验环境清理后重抛原异常。"""
    execute = execute_fn if execute_fn is not None else execute_strategy
    cleanup = cleanup_fn if cleanup_fn is not None else lab_factory.down
    stage_timeouts = timeouts if timeouts is not None else StageTimeouts()
    capturing = _HandleCapture(strategy)

    try:
        return execute(
            capturing,
            cfg,
            task_id=task_id,
            execution_id=execution_id,
            docker_client=docker_client,
            timeouts=stage_timeouts,
            extra=extra,
            cancel_event=cancel_event,
            sleep_fn=sleep_fn,
        )
    except BaseException as exc:
        logger.warning(
            "fault execution aborted (task=%s execution=%s): %r — forcing recovery+cleanup",
            task_id,
            execution_id,
            exc,
        )

        if isinstance(exc, StageTimeoutError) and exc.stage == "recover":
            # recover 段超时：守护线程可能仍在执行 recover，跳过并发二次 recover，直接清理
            logger.info(
                "original failure is recover-stage timeout (task=%s execution=%s) — "
                "skip fallback recover, cleanup only",
                task_id,
                execution_id,
            )
        elif capturing.handle is not None:
            try:
                report = run_with_timeout(
                    "recover",
                    stage_timeouts.recover_s,
                    lambda: strategy.recover(capturing.handle),
                )
                logger.info(
                    "fallback recover done (task=%s execution=%s): recovered=%s detail=%s",
                    task_id,
                    execution_id,
                    report.recovered,
                    report.detail,
                )
            except BaseException as recover_exc:  # noqa: BLE001 — 兜底失败不得掩盖原始异常
                logger.error(
                    "fallback recover failed (task=%s execution=%s): %r",
                    task_id,
                    execution_id,
                    recover_exc,
                )
        else:
            logger.info(
                "no handle to recover (task=%s execution=%s), cleanup only",
                task_id,
                execution_id,
            )

        try:
            cleanup(docker_client, task_id, execution_id)
            logger.info(
                "forced cleanup done (task=%s execution=%s)", task_id, execution_id
            )
        except BaseException as cleanup_exc:  # noqa: BLE001 — 兜底失败不得掩盖原始异常
            logger.error(
                "forced cleanup failed (task=%s execution=%s): %r",
                task_id,
                execution_id,
                cleanup_exc,
            )

        raise


def install_signal_guard() -> Callable[[], None] | None:
    """注册 SIGINT/SIGTERM/SIGBREAK → KeyboardInterrupt；返回恢复函数（非主线程返回 None）。"""

    def _handler(signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt(f"signal {signum}")

    guarded = [sig for sig in (signal.SIGINT, signal.SIGTERM) if sig is not None]
    sigbreak = getattr(signal, "SIGBREAK", None)
    if sigbreak is not None:
        guarded.append(sigbreak)

    previous: dict[int, Any] = {}
    try:
        for sig in guarded:
            previous[sig] = signal.signal(sig, _handler)
    except ValueError:
        # signal.signal 仅主线程可用——非主线程调用视为无操作
        return None

    def restore() -> None:
        for sig, handler in previous.items():
            try:
                signal.signal(sig, handler)
            except ValueError:
                pass

    return restore
