"""第 48 天：BrokerRestartStrategy 单测（mock docker client）。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from docker.errors import APIError, DockerException, NotFound

from faults.base import FaultHandle, FaultStrategy, RunContext, execute_strategy
from faults.broker_restart import BrokerRestartStrategy


class FakeContainer:
    """模拟 docker.models.containers.Container（真实 daemon 允许对 exited restart，非 running 由策略层拦截）。"""

    def __init__(
        self,
        cid: str,
        name: str,
        labels: dict[str, str],
        *,
        status: str = "running",
        status_after_restart: str = "running",
        start_succeeds: bool = True,
        start_error: Exception | None = None,
        reload_error: Exception | None = None,
    ) -> None:
        self.id = cid
        self.name = name
        self.labels = labels
        self.status = status
        self._status_after_restart = status_after_restart
        self._start_succeeds = start_succeeds
        self._start_error = start_error
        self._reload_error = reload_error
        self.actions: list[str] = []

    def restart(self) -> None:
        self.actions.append("restart")
        self.status = self._status_after_restart

    def start(self) -> None:
        self.actions.append("start")
        if self._start_error is not None:
            raise self._start_error
        if self._start_succeeds:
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


def _make_broker(
    *,
    task_id: str = "t48",
    execution_id: str = "e48",
    role: str = "broker",
    status: str = "running",
    status_after_restart: str = "running",
    start_succeeds: bool = True,
    start_error: Exception | None = None,
    reload_error: Exception | None = None,
    cid: str | None = None,
) -> FakeContainer:
    return FakeContainer(
        cid=cid or f"cid-{task_id}-{execution_id}-{role}",
        name=f"brp_{task_id}_{role}",
        labels={"brp.task": task_id, "brp.execution": execution_id, "brp.role": role},
        status=status,
        status_after_restart=status_after_restart,
        start_succeeds=start_succeeds,
        start_error=start_error,
        reload_error=reload_error,
    )


def test_package_export_identity() -> None:
    import agent.faults as pkg_faults
    import agent.faults.broker_restart as pkg_br

    assert pkg_faults.BrokerRestartStrategy is pkg_br.BrokerRestartStrategy
    assert isinstance(BrokerRestartStrategy(), FaultStrategy)


def test_plan_defaults_and_invalid_cfg() -> None:
    strategy = BrokerRestartStrategy()
    plan = strategy.plan({})
    assert plan.strategy == "broker_restart"
    assert plan.target == "broker"
    assert plan.inject_at_s == 0.0
    assert plan.duration_s == 0.0

    with pytest.raises(ValueError):
        strategy.plan({"target": None})
    with pytest.raises(ValueError):
        strategy.plan({"duration_s": True})


def test_execute_strategy_full_restart_flow() -> None:
    broker = _make_broker(task_id="t48", execution_id="e48", role="broker")
    consumer = _make_broker(task_id="t48", execution_id="e48", role="consumer")
    other_task = _make_broker(task_id="other", execution_id="e48", role="broker")
    other_exec = _make_broker(task_id="t48", execution_id="e-other", role="broker")
    client = FakeDockerClient([broker, consumer, other_task, other_exec])
    sleeps: list[float] = []

    result = execute_strategy(
        BrokerRestartStrategy(),
        {"inject_at_s": 1, "duration_s": 3},
        task_id="t48",
        execution_id="e48",
        docker_client=client,
        sleep_fn=sleeps.append,
    )

    assert client.containers.last_list_kwargs == {
        "all": True,
        "filters": {"label": ["brp.task=t48", "brp.execution=e48", "brp.role=broker"]},
    }
    assert sleeps == [1, 3]
    assert broker.actions == ["restart", "reload", "reload"]
    assert broker.status == "running"
    assert consumer.actions == []
    assert other_task.actions == []
    assert other_exec.actions == []
    assert result.handle.strategy == "broker_restart"
    assert result.recovery.recovered is True
    assert result.verified is True


def test_inject_validation_and_error_paths() -> None:
    strategy = BrokerRestartStrategy()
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

    dup1 = _make_broker(cid="cid-1")
    dup2 = _make_broker(cid="cid-2")
    with pytest.raises(RuntimeError, match="expected 1 target container"):
        strategy.inject(
            RunContext(
                task_id="t48",
                execution_id="e48",
                plan=plan,
                docker_client=FakeDockerClient([dup1, dup2]),
            )
        )

    exited = _make_broker(status="exited")
    with pytest.raises(RuntimeError, match="is not running"):
        strategy.inject(
            RunContext(
                task_id="t48",
                execution_id="e48",
                plan=plan,
                docker_client=FakeDockerClient([exited]),
            )
        )


def test_recover_idempotent_starts_if_exited_and_handles_failures() -> None:
    strategy = BrokerRestartStrategy()

    # 若 restart 后异常退出，recover 补做 start 恢复，二次调用幂等仅 reload
    broker = _make_broker(status="running", status_after_restart="exited")
    client = FakeDockerClient([broker])
    ctx = RunContext(task_id="t48", execution_id="e48", plan=strategy.plan({}), docker_client=client)
    handle = strategy.inject(ctx)
    assert broker.status == "exited"

    first = strategy.recover(handle)
    assert first.recovered is True
    assert broker.actions == ["restart", "reload", "start", "reload"]

    second = strategy.recover(handle)
    assert second.recovered is True
    assert broker.actions == ["restart", "reload", "start", "reload", "reload"]

    # start 执行后仍非 running -> recovered=False
    stuck = _make_broker(status="exited", start_succeeds=False)
    stuck_handle = FaultHandle(
        strategy="broker_restart",
        target=stuck.name,
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([stuck]),
            "task_id": "t48",
            "execution_id": "e48",
            "role": "broker",
            "container_id": stuck.id,
        },
    )
    stuck_report = strategy.recover(stuck_handle)
    assert stuck_report.recovered is False
    assert stuck.actions == ["reload", "start", "reload"]
    assert "after recover" in stuck_report.detail

    # Docker API 异常 -> recovered=False 且明确进入 docker error 分支
    err_b = _make_broker(status="exited", start_error=APIError("daemon err"))
    err_handle = FaultHandle(
        strategy="broker_restart",
        target=err_b.name,
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([err_b]),
            "task_id": "t48",
            "execution_id": "e48",
            "role": "broker",
            "container_id": err_b.id,
        },
    )
    err_report = strategy.recover(err_handle)
    assert err_report.recovered is False
    assert err_b.actions == ["reload", "start"]
    assert "docker error" in err_report.detail


def test_recover_metadata_container_id_and_ambiguity() -> None:
    strategy = BrokerRestartStrategy()

    bad_meta = FaultHandle(
        strategy="broker_restart",
        target="brp_t48_broker",
        injected_at=datetime.now(UTC),
        metadata={"docker_client": FakeDockerClient([]), "task_id": " ", "execution_id": "e48", "role": "broker"},
    )
    assert strategy.recover(bad_meta).recovered is False

    missing = FaultHandle(
        strategy="broker_restart",
        target="brp_t48_broker",
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([]),
            "task_id": "t48",
            "execution_id": "e48",
            "role": "broker",
            "container_id": "cid-none",
        },
    )
    assert strategy.recover(missing).recovered is False

    c1 = _make_broker(cid="cid-1", status="exited")
    c2 = _make_broker(cid="cid-2", status="exited")
    targeted = FaultHandle(
        strategy="broker_restart",
        target="brp_t48_broker",
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([c1, c2]),
            "task_id": "t48",
            "execution_id": "e48",
            "role": "broker",
            "container_id": "cid-2",
        },
    )
    assert strategy.recover(targeted).recovered is True
    assert c1.actions == []
    assert c2.status == "running"

    ambiguous = FaultHandle(
        strategy="broker_restart",
        target="brp_t48_broker",
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([c1, c2]),
            "task_id": "t48",
            "execution_id": "e48",
            "role": "broker",
        },
    )
    ambiguous_report = strategy.recover(ambiguous)
    assert ambiguous_report.recovered is False
    assert "ambiguous" in ambiguous_report.detail


def test_verify_checks_running_and_handles_errors() -> None:
    strategy = BrokerRestartStrategy()
    plan = strategy.plan({})

    assert strategy.verify(RunContext(task_id="t48", execution_id="e48", plan=plan)) is False
    assert (
        strategy.verify(
            RunContext(task_id="t48", execution_id="e48", plan=plan, docker_client=FakeDockerClient([]))
        )
        is False
    )

    exited = _make_broker(status="exited")
    assert (
        strategy.verify(
            RunContext(
                task_id="t48", execution_id="e48", plan=plan, docker_client=FakeDockerClient([exited])
            )
        )
        is False
    )

    gone = _make_broker(status="running", reload_error=NotFound("gone"))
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
