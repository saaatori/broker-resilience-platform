"""第 48 天：ConsumerPauseStrategy 单测（mock docker client）。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from docker.errors import APIError, DockerException, NotFound

from faults.base import FaultHandle, FaultStrategy, RunContext, execute_strategy
from faults.consumer_pause import ConsumerPauseStrategy


class FakeContainer:
    """模拟 docker.models.containers.Container（严格校验 pause/unpause 前置状态）。"""

    def __init__(
        self,
        cid: str,
        name: str,
        labels: dict[str, str],
        *,
        status: str = "running",
        unpause_succeeds: bool = True,
        unpause_error: Exception | None = None,
        reload_error: Exception | None = None,
    ) -> None:
        self.id = cid
        self.name = name
        self.labels = labels
        self.status = status
        self._unpause_succeeds = unpause_succeeds
        self._unpause_error = unpause_error
        self._reload_error = reload_error
        self.actions: list[str] = []

    def pause(self) -> None:
        if self.status != "running":
            raise APIError(f"container {self.name} is not running")
        self.actions.append("pause")
        self.status = "paused"

    def unpause(self) -> None:
        if self.status != "paused":
            raise APIError(f"container {self.name} is not paused")
        self.actions.append("unpause")
        if self._unpause_error is not None:
            raise self._unpause_error
        if self._unpause_succeeds:
            self.status = "running"

    def reload(self) -> None:
        self.actions.append("reload")
        if self._reload_error is not None:
            raise self._reload_error


class FakeContainersAPI:
    def __init__(
        self, containers: list[FakeContainer], *, list_error: Exception | None = None
    ) -> None:
        self._containers = containers
        self._list_error = list_error
        self.last_list_kwargs: dict[str, Any] | None = None

    def list(self, *, all: bool = False, filters: dict[str, Any] | None = None) -> list:
        self.last_list_kwargs = {"all": all, "filters": filters}
        if self._list_error is not None:
            raise self._list_error
        label_filters = (filters or {}).get("label", [])
        required = dict(item.split("=", 1) for item in label_filters)
        return [
            c
            for c in self._containers
            if (all or c.status == "running") and _labels_match(c.labels, required)
        ]


def _labels_match(labels: dict[str, str], required: dict[str, str]) -> bool:
    return all(labels.get(k) == v for k, v in required.items())


class FakeDockerClient:
    def __init__(
        self, containers: list[FakeContainer], *, list_error: Exception | None = None
    ) -> None:
        self.containers = FakeContainersAPI(containers, list_error=list_error)


def _make_consumer(
    *,
    task_id: str = "t48",
    execution_id: str = "e48",
    role: str = "consumer",
    status: str = "running",
    unpause_succeeds: bool = True,
    unpause_error: Exception | None = None,
    reload_error: Exception | None = None,
    cid: str | None = None,
) -> FakeContainer:
    return FakeContainer(
        cid=cid or f"cid-{task_id}-{execution_id}-{role}",
        name=f"brp_{task_id}_{role}",
        labels={"brp.task": task_id, "brp.execution": execution_id, "brp.role": role},
        status=status,
        unpause_succeeds=unpause_succeeds,
        unpause_error=unpause_error,
        reload_error=reload_error,
    )


def test_package_export_identity() -> None:
    import agent.faults as pkg_faults
    import agent.faults.consumer_pause as pkg_cp

    assert pkg_faults.ConsumerPauseStrategy is pkg_cp.ConsumerPauseStrategy
    assert isinstance(ConsumerPauseStrategy(), FaultStrategy)


def test_plan_defaults_and_invalid_cfg() -> None:
    strategy = ConsumerPauseStrategy()
    plan = strategy.plan({})
    assert plan.strategy == "consumer_pause"
    assert plan.target == "consumer"
    assert plan.inject_at_s == 0.0
    assert plan.duration_s == 0.0

    with pytest.raises(ValueError):
        strategy.plan({"target": None})
    with pytest.raises(ValueError):
        strategy.plan({"inject_at_s": True})


def test_execute_strategy_full_pause_and_unpause_flow() -> None:
    target = _make_consumer(task_id="t48", execution_id="e48", role="consumer")
    broker = _make_consumer(task_id="t48", execution_id="e48", role="broker")
    other_task = _make_consumer(task_id="other", execution_id="e48", role="consumer")
    other_exec = _make_consumer(task_id="t48", execution_id="e-other", role="consumer")
    client = FakeDockerClient([target, broker, other_task, other_exec])
    sleeps: list[float] = []

    result = execute_strategy(
        ConsumerPauseStrategy(),
        {"inject_at_s": 2, "duration_s": 4},
        task_id="t48",
        execution_id="e48",
        docker_client=client,
        sleep_fn=sleeps.append,
    )

    assert client.containers.last_list_kwargs == {
        "all": True,
        "filters": {"label": ["brp.task=t48", "brp.execution=e48", "brp.role=consumer"]},
    }
    assert sleeps == [2, 4]
    assert target.actions == ["pause", "reload", "unpause", "reload", "reload"]
    assert target.status == "running"
    assert broker.actions == []
    assert other_task.actions == []
    assert other_exec.actions == []
    assert result.handle.strategy == "consumer_pause"
    assert result.recovery.recovered is True
    assert result.verified is True


def test_inject_validation_and_error_paths() -> None:
    strategy = ConsumerPauseStrategy()
    plan = strategy.plan({})

    with pytest.raises(ValueError, match="docker_client"):
        strategy.inject(RunContext(task_id="t48", execution_id="e48", plan=plan))
    with pytest.raises(ValueError, match="task_id"):
        strategy.inject(
            RunContext(task_id=" ", execution_id="e48", plan=plan, docker_client=FakeDockerClient([]))
        )
    with pytest.raises(ValueError, match="execution_id"):
        strategy.inject(
            RunContext(task_id="t48", execution_id="", plan=plan, docker_client=FakeDockerClient([]))
        )
    with pytest.raises(RuntimeError, match="no target container"):
        strategy.inject(
            RunContext(task_id="t48", execution_id="e48", plan=plan, docker_client=FakeDockerClient([]))
        )

    dup1 = _make_consumer(cid="cid-1")
    dup2 = _make_consumer(cid="cid-2")
    with pytest.raises(RuntimeError, match="expected 1 target container"):
        strategy.inject(
            RunContext(
                task_id="t48",
                execution_id="e48",
                plan=plan,
                docker_client=FakeDockerClient([dup1, dup2]),
            )
        )

    paused = _make_consumer(status="paused")
    with pytest.raises(RuntimeError, match="is not running"):
        strategy.inject(
            RunContext(
                task_id="t48",
                execution_id="e48",
                plan=plan,
                docker_client=FakeDockerClient([paused]),
            )
        )


def test_recover_idempotent_and_failure_branches() -> None:
    strategy = ConsumerPauseStrategy()
    target = _make_consumer(status="running")
    client = FakeDockerClient([target])
    ctx = RunContext(task_id="t48", execution_id="e48", plan=strategy.plan({}), docker_client=client)

    handle = strategy.inject(ctx)
    assert target.status == "paused"

    first = strategy.recover(handle)
    assert first.recovered is True
    assert target.actions == ["pause", "reload", "unpause", "reload"]

    second = strategy.recover(handle)
    assert second.recovered is True
    assert target.actions == ["pause", "reload", "unpause", "reload", "reload"]

    # 已退出容器不应调用 unpause -> recovered=False 且无 docker error
    exited = _make_consumer(status="exited")
    exited_handle = FaultHandle(
        strategy="consumer_pause",
        target=exited.name,
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([exited]),
            "task_id": "t48",
            "execution_id": "e48",
            "role": "consumer",
            "container_id": exited.id,
        },
    )
    exited_report = strategy.recover(exited_handle)
    assert exited_report.recovered is False
    assert exited.actions == ["reload"]
    assert "docker error" not in exited_report.detail

    # unpause 执行后仍非 running -> recovered=False
    stuck = _make_consumer(status="paused", unpause_succeeds=False)
    stuck_handle = FaultHandle(
        strategy="consumer_pause",
        target=stuck.name,
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([stuck]),
            "task_id": "t48",
            "execution_id": "e48",
            "role": "consumer",
            "container_id": stuck.id,
        },
    )
    stuck_report = strategy.recover(stuck_handle)
    assert stuck_report.recovered is False
    assert stuck.actions == ["reload", "unpause", "reload"]
    assert "after recover" in stuck_report.detail

    # Docker API 异常 -> recovered=False 且明确进入 docker error 分支
    err_c = _make_consumer(status="paused", unpause_error=APIError("daemon err"))
    err_handle = FaultHandle(
        strategy="consumer_pause",
        target=err_c.name,
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([err_c]),
            "task_id": "t48",
            "execution_id": "e48",
            "role": "consumer",
            "container_id": err_c.id,
        },
    )
    err_report = strategy.recover(err_handle)
    assert err_report.recovered is False
    assert err_c.actions == ["reload", "unpause"]
    assert "docker error" in err_report.detail


def test_recover_metadata_container_id_and_ambiguity() -> None:
    strategy = ConsumerPauseStrategy()

    bad_meta = FaultHandle(
        strategy="consumer_pause",
        target="brp_t48_consumer",
        injected_at=datetime.now(UTC),
        metadata={"docker_client": FakeDockerClient([]), "task_id": " ", "execution_id": "e48", "role": "consumer"},
    )
    assert strategy.recover(bad_meta).recovered is False

    missing = FaultHandle(
        strategy="consumer_pause",
        target="brp_t48_consumer",
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([]),
            "task_id": "t48",
            "execution_id": "e48",
            "role": "consumer",
            "container_id": "cid-none",
        },
    )
    assert strategy.recover(missing).recovered is False

    c1 = _make_consumer(cid="cid-1", status="paused")
    c2 = _make_consumer(cid="cid-2", status="paused")
    targeted = FaultHandle(
        strategy="consumer_pause",
        target="brp_t48_consumer",
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([c1, c2]),
            "task_id": "t48",
            "execution_id": "e48",
            "role": "consumer",
            "container_id": "cid-2",
        },
    )
    assert strategy.recover(targeted).recovered is True
    assert c1.actions == []
    assert c2.status == "running"

    ambiguous = FaultHandle(
        strategy="consumer_pause",
        target="brp_t48_consumer",
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([c1, c2]),
            "task_id": "t48",
            "execution_id": "e48",
            "role": "consumer",
        },
    )
    ambiguous_report = strategy.recover(ambiguous)
    assert ambiguous_report.recovered is False
    assert "ambiguous" in ambiguous_report.detail


def test_verify_checks_running_and_handles_errors() -> None:
    strategy = ConsumerPauseStrategy()
    plan = strategy.plan({})

    assert strategy.verify(RunContext(task_id="t48", execution_id="e48", plan=plan)) is False
    assert (
        strategy.verify(
            RunContext(task_id="t48", execution_id="e48", plan=plan, docker_client=FakeDockerClient([]))
        )
        is False
    )

    paused = _make_consumer(status="paused")
    assert (
        strategy.verify(
            RunContext(
                task_id="t48", execution_id="e48", plan=plan, docker_client=FakeDockerClient([paused])
            )
        )
        is False
    )

    gone = _make_consumer(status="running", reload_error=NotFound("gone"))
    assert (
        strategy.verify(
            RunContext(
                task_id="t48", execution_id="e48", plan=plan, docker_client=FakeDockerClient([gone])
            )
        )
        is False
    )

    broken = FakeDockerClient([], list_error=DockerException("boom"))
    assert (
        strategy.verify(RunContext(task_id="t48", execution_id="e48", plan=plan, docker_client=broken))
        is False
    )
