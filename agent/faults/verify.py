"""故障恢复验证判据（M3 第 50 天，实施规划 §10 默认口径，2026-11-30 定稿）。

在 recovery_timeout_s 内按 sample_interval_s 周期采样业务队列 Ready 深度：
- 连续 required_drops 次严格下降（depth < last_depth）即判恢复通过，通过时刻记 verified_at；
- 若积压从正数直接排空至 0（last_depth > 0 and depth == 0），因不可能继续严格 < 0，直接判通过；
- 若全程持续为 0（[0, 0, ...]），不满足"下降"判据，按超时失败处理（防生产者断连导致假空队列误判）；
- 采样函数抛出的任何 Exception（含 json.JSONDecodeError 等暂态错误）重置连续下降计数并继续；
- 反弹（depth >= last_depth）重置连续下降计数；
- 取消事件置位立即退出并返回 reason="cancelled"。
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .base import RunContext

logger = logging.getLogger(__name__)

DEFAULT_RECOVERY_TIMEOUT_S = 60.0
DEFAULT_SAMPLE_INTERVAL_S = 5.0
DEFAULT_REQUIRED_DROPS = 2


@dataclass(frozen=True)
class VerifyResult:
    """恢复验证结果：samples 为不可变元组，记录每次采样值（暂态异常样本记 None）。"""

    verified: bool
    verified_at: datetime | None
    samples: tuple[int | None, ...]
    reason: str

    def __post_init__(self) -> None:
        if self.verified and self.verified_at is None:
            raise ValueError("verified_at is required when verified is True")
        if self.verified_at is not None and (
            self.verified_at.tzinfo is None or self.verified_at.utcoffset() is None
        ):
            raise ValueError(f"verified_at must be timezone-aware datetime, got {self.verified_at!r}")


def _validate_positive(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite positive number, got {value!r}")
    if value <= 0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    return float(value)


def _validate_required_drops(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"required_drops must be an integer >= 1, got {value!r}")
    return value


def _validate_depth(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"queue depth sample must be a non-negative integer, got {value!r}")
    return value


def verify_recovery(
    *,
    sample_depth: Callable[[], int],
    recovery_timeout_s: float = DEFAULT_RECOVERY_TIMEOUT_S,
    sample_interval_s: float = DEFAULT_SAMPLE_INTERVAL_S,
    required_drops: int = DEFAULT_REQUIRED_DROPS,
    sleep_fn: Callable[[float], None] | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
    cancel_event: threading.Event | None = None,
) -> VerifyResult:
    """按定稿口径采样判定恢复。

    未注入 sleep_fn 时：若提供 cancel_event 则使用 cancel_event.wait(step) 实现即时唤醒，
    否则回退 time.sleep(step)。
    """
    timeout_s = _validate_positive("recovery_timeout_s", recovery_timeout_s)
    interval_s = _validate_positive("sample_interval_s", sample_interval_s)
    drops_needed = _validate_required_drops(required_drops)

    samples: list[int | None] = []
    consecutive_drops = 0
    last_depth: int | None = None

    def _wait(seconds: float) -> None:
        if sleep_fn is not None:
            sleep_fn(seconds)
        elif cancel_event is not None:
            cancel_event.wait(seconds)
        else:
            time.sleep(seconds)

    def _take_sample() -> bool:
        nonlocal consecutive_drops, last_depth
        try:
            raw_depth = sample_depth()
        except Exception as exc:  # noqa: BLE001
            logger.warning("queue depth sampling failed, resetting drop counter: %s", exc)
            samples.append(None)
            consecutive_drops = 0
            last_depth = None
            return False

        depth = _validate_depth(raw_depth)
        samples.append(depth)
        if last_depth is not None and depth < last_depth:
            consecutive_drops += 1
            if depth == 0:
                return True
        else:
            consecutive_drops = 0
        last_depth = depth
        return consecutive_drops >= drops_needed

    if cancel_event is not None and cancel_event.is_set():
        return VerifyResult(False, None, tuple(samples), "cancelled")

    deadline = clock_fn() + timeout_s

    if _take_sample():
        return VerifyResult(True, datetime.now(UTC), tuple(samples), "queue_depth_dropped")

    while True:
        if cancel_event is not None and cancel_event.is_set():
            return VerifyResult(False, None, tuple(samples), "cancelled")

        remaining = deadline - clock_fn()
        if remaining <= 0:
            break

        _wait(min(interval_s, remaining))

        if cancel_event is not None and cancel_event.is_set():
            return VerifyResult(False, None, tuple(samples), "cancelled")

        if _take_sample():
            return VerifyResult(True, datetime.now(UTC), tuple(samples), "queue_depth_dropped")

    if cancel_event is not None and cancel_event.is_set():
        return VerifyResult(False, None, tuple(samples), "cancelled")
    return VerifyResult(False, None, tuple(samples), "recovery_timeout")


def verify_recovery_from_context(
    ctx: RunContext,
    *,
    sample_depth: Callable[[], int],
    recovery_timeout_s: float | None = None,
    sample_interval_s: float | None = None,
    required_drops: int = DEFAULT_REQUIRED_DROPS,
    sleep_fn: Callable[[float], None] | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
    cancel_event: threading.Event | None = None,
) -> VerifyResult:
    """从 RunContext.extra 读取 recovery_timeout_s / sample_interval_s 并继承 ctx.cancel_event。

    优先级：显式传入参数 > ctx.extra（非 None）> 默认常量。
    """
    timeout = recovery_timeout_s
    if timeout is None:
        extra_timeout = ctx.extra.get("recovery_timeout_s")
        timeout = DEFAULT_RECOVERY_TIMEOUT_S if extra_timeout is None else extra_timeout

    interval = sample_interval_s
    if interval is None:
        extra_interval = ctx.extra.get("sample_interval_s")
        interval = DEFAULT_SAMPLE_INTERVAL_S if extra_interval is None else extra_interval

    return verify_recovery(
        sample_depth=sample_depth,
        recovery_timeout_s=timeout,
        sample_interval_s=interval,
        required_drops=required_drops,
        sleep_fn=sleep_fn,
        clock_fn=clock_fn,
        cancel_event=cancel_event if cancel_event is not None else ctx.cancel_event,
    )
