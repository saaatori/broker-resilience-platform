"""策略①：消费者终止与重启恢复（M3 第 47 天，实施规划 §10）。

严格经 envmgr.docker_client.lab_containers 按 brp.task / brp.execution / brp.role
三标签白名单定位目标容器，inject 执行 docker kill，recover 按白名单重新定位并
docker start 恢复。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from docker.errors import DockerException

from .base import FaultHandle, FaultPlan, RecoveryReport, RunContext

if __package__ and __package__.startswith("agent."):
    from ..envmgr.docker_client import lab_containers
else:
    from envmgr.docker_client import lab_containers

logger = logging.getLogger(__name__)


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _require_non_empty_str(name: str, value: Any) -> str:
    if not _is_non_empty_str(value):
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value


class ConsumerKillStrategy:
    """消费者容器强杀（docker kill）与重启恢复策略。"""

    name = "consumer_kill"

    def plan(self, cfg: dict[str, Any]) -> FaultPlan:
        return FaultPlan(
            strategy=self.name,
            target=cfg.get("target", "consumer"),
            inject_at_s=cfg.get("inject_at_s", 0.0),
            duration_s=cfg.get("duration_s", 0.0),
            params=dict(cfg),
        )

    def inject(self, ctx: RunContext) -> FaultHandle:
        if ctx.docker_client is None:
            raise ValueError("docker_client is required for ConsumerKillStrategy.inject")
        task_id = _require_non_empty_str("task_id", ctx.task_id)
        execution_id = _require_non_empty_str("execution_id", ctx.execution_id)
        role = _require_non_empty_str("role", ctx.plan.target)

        containers = lab_containers(
            ctx.docker_client,
            task_id,
            execution_id=execution_id,
            role=role,
        )
        if not containers:
            raise RuntimeError(
                f"no target container found for task={task_id}, "
                f"execution={execution_id}, role={role}"
            )
        if len(containers) > 1:
            raise RuntimeError(
                f"expected 1 target container, found {len(containers)} for "
                f"task={task_id}, execution={execution_id}, role={role}"
            )

        container = containers[0]
        if container.status != "running":
            raise RuntimeError(
                f"target container {container.name} is not running (status={container.status!r})"
            )

        container.kill()
        return FaultHandle(
            strategy=self.name,
            target=container.name,
            injected_at=datetime.now(UTC),
            # 注意：docker_client 为运行期对象（受限于 recover(handle) 签名），
            # 第 53 天审计落库或日志序列化时不得直接 json.dumps(handle.metadata)。
            metadata={
                "docker_client": ctx.docker_client,
                "task_id": task_id,
                "execution_id": execution_id,
                "role": role,
                "container_id": container.id,
            },
        )

    def recover(self, handle: FaultHandle) -> RecoveryReport:
        meta = handle.metadata
        docker_client = meta.get("docker_client")
        task_id = meta.get("task_id")
        execution_id = meta.get("execution_id")
        role = meta.get("role")
        container_id = meta.get("container_id")

        if (
            docker_client is None
            or not _is_non_empty_str(task_id)
            or not _is_non_empty_str(execution_id)
            or not _is_non_empty_str(role)
        ):
            return RecoveryReport(
                recovered=False,
                recovered_at=None,
                detail="missing whitelist metadata in FaultHandle",
            )

        try:
            containers = lab_containers(
                docker_client,
                task_id,
                execution_id=execution_id,
                role=role,
            )
            if _is_non_empty_str(container_id):
                containers = [c for c in containers if c.id == container_id]
            if not containers:
                return RecoveryReport(
                    recovered=False,
                    recovered_at=None,
                    detail=f"target container not found for recovery: {handle.target}",
                )
            if len(containers) > 1:
                return RecoveryReport(
                    recovered=False,
                    recovered_at=None,
                    detail=(
                        f"ambiguous target containers for recovery ({len(containers)} matched): "
                        f"{handle.target}"
                    ),
                )

            container = containers[0]
            container.reload()
            if container.status != "running":
                container.start()
                container.reload()
        except DockerException as exc:
            logger.warning("docker error during recover of %s: %s", handle.target, exc)
            return RecoveryReport(
                recovered=False,
                recovered_at=None,
                detail=f"docker error during recover: {exc}",
            )

        if container.status == "running":
            return RecoveryReport(
                recovered=True,
                recovered_at=datetime.now(UTC),
                detail=f"container {container.name} is running",
            )
        return RecoveryReport(
            recovered=False,
            recovered_at=None,
            detail=f"container {container.name} status is {container.status!r} after start",
        )

    def verify(self, ctx: RunContext) -> bool:
        if (
            ctx.docker_client is None
            or not _is_non_empty_str(ctx.task_id)
            or not _is_non_empty_str(ctx.execution_id)
            or not _is_non_empty_str(ctx.plan.target)
        ):
            return False
        try:
            containers = lab_containers(
                ctx.docker_client,
                ctx.task_id,
                execution_id=ctx.execution_id,
                role=ctx.plan.target,
            )
            if len(containers) != 1:
                return False
            container = containers[0]
            container.reload()
            return container.status == "running"
        except DockerException as exc:
            logger.warning("docker error during verify of %s: %s", ctx.plan.target, exc)
            return False
