"""recovery/debt.py 清理债务再消费（M3 第 52 天，协议 v1.2 §2.7）。

Agent 启动孤儿清扫后对账 cleanup:queue 中本 Agent 的失联债务（第 43 天裁决
"完全失联条目留队列作审计"的闭环）：label 扫描确认物理已清的 eid 经
cleanup-ack(cleaned=true) 结算出队；仍有残留的跳过（不撒谎）。
逐条独立容错，任一失败只记日志不中断。
"""

from __future__ import annotations

import logging

from .orphan import scan_lab_groups

logger = logging.getLogger(__name__)


def settle_cleanup_debts(control_client, docker_client) -> dict[str, str]:
    """对账并结算本 Agent 的清理债务；返回 {eid: settled|resources_remain|ack_failed}。"""
    try:
        debts = control_client.get_cleanup_debts()
    except Exception as exc:  # noqa: BLE001 — 对账失败不阻断启动，下次启动再试
        logger.warning("清理债务拉取失败（跳过本次对账）：%r", exc)
        return {}

    if not debts:
        return {}

    try:
        remaining = {eid for (_task, eid) in scan_lab_groups(docker_client)}
    except Exception as exc:  # noqa: BLE001 — 扫描失败不敢断言"物理已清"，跳过对账
        logger.warning("清理债务资源扫描失败（跳过本次对账）：%r", exc)
        return {}

    outcome: dict[str, str] = {}
    for eid in debts:
        if eid in remaining:
            outcome[eid] = "resources_remain"
            logger.info("清理债务 %s 仍有资源残留，跳过结算（等下次清扫或人工）", eid)
            continue
        try:
            control_client.send_cleanup_ack(eid, cleaned=True, leftovers=[])
            outcome[eid] = "settled"
            logger.info("清理债务 %s 已结算（cleanup-ack 出队）", eid)
        except Exception as exc:  # noqa: BLE001 — 单条失败不阻断其余债务结算
            outcome[eid] = "ack_failed"
            logger.warning("清理债务 %s 结算失败（留队列，下次再试）：%r", eid, exc)
    return outcome
