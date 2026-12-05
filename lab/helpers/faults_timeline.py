"""故障时间线八键记录构造（M3 第 54 天，协议 v1.1 §2.5.2）。

场景编排把 inject/recover/verify 的实际时刻交给 build_fault_record 构造
result.faults 单条记录：八键显式、status/recovery_status 与时间戳自洽
（自洽规则同 schema，构造侧前置拦截——协议 §2.5.2 末段：发送前自检，
别让一条记录的格式问题连带丢掉对账证据）。纯函数，无 IO。
"""

from __future__ import annotations

from datetime import datetime


def _iso(ts: datetime) -> str:
    return ts.isoformat()


def _require_aware(name: str, ts: datetime) -> None:
    if ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError(f"{name} 须为带时区 datetime（协议 §2.5.2 RFC3339），得到 naive：{ts!r}")


def build_fault_record(
    *,
    strategy: str,
    target: str,
    injected_at: datetime | None,
    recovered_at: datetime | None,
    verified_at: datetime | None,
    recovered: bool,
    verified: bool,
    error: str | None = None,
) -> dict:
    """构造一条八键故障记录；时间线自洽破坏抛 ValueError。

    - 注入未生效（injected_at None）：什么都没发生——三时间/恢复状态全空，status=failed；
    - 仍在生效（recovered_at None）：没解除、没验证，status=injected，recovery_status
      只能 None（未尝试恢复）；
    - 已解除：status=recovered；verified=True → recovery_status=ok 且 verified_at 非空，
      否则 recovery_failed；
    - 时间先后：recovered ≥ injected，verified ≥ recovered。
    """
    for name, ts in (
        ("injected_at", injected_at),
        ("recovered_at", recovered_at),
        ("verified_at", verified_at),
    ):
        if ts is not None:
            _require_aware(name, ts)

    if injected_at is None:
        if recovered_at is not None or verified_at is not None or recovered:
            raise ValueError("时间线自洽破坏：注入未生效却出现恢复/验证事实")
        status, recovery_status = "failed", None
    elif not recovered or recovered_at is None:
        if recovered:
            raise ValueError("时间线自洽破坏：恢复事实为真却缺 recovered_at")
        if recovered_at is not None or verified_at is not None:
            raise ValueError("时间线自洽破坏：仍在生效却有解除/验证时刻")
        status, recovery_status = "injected", None
    else:
        if not verified and verified_at is not None:
            raise ValueError("时间线自洽破坏：验证未通过不得携带 verified_at")
        if verified and verified_at is None:
            raise ValueError("时间线自洽破坏：recovery_status=ok 须有 verified_at")
        status = "recovered"
        recovery_status = "ok" if verified else "recovery_failed"

    if injected_at is not None and recovered_at is not None and recovered_at < injected_at:
        raise ValueError("时间先后破坏：recovered_at 早于 injected_at")
    if recovered_at is not None and verified_at is not None and verified_at < recovered_at:
        raise ValueError("时间先后破坏：verified_at 早于 recovered_at")

    return {
        "strategy": strategy,
        "target": target,
        "injected_at": _iso(injected_at) if injected_at else None,
        "recovered_at": _iso(recovered_at) if recovered_at else None,
        "verified_at": _iso(verified_at) if verified_at else None,
        "status": status,
        "recovery_status": recovery_status,
        "error": error,
    }
