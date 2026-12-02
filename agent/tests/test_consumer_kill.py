"""第 47 天：ConsumerKillStrategy 单测（mock docker client）。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from docker.errors import APIError, DockerException, NotFound

from faults.base import FaultHandle, FaultStrategy, RunContext, execute_strategy
from faults.consumer_kill import ConsumerKillStrategy


class FakeContainer:
    """模拟 docker.models.containers.Container。"""

    def __init__(
        self,
        cid: str,
        name: str,
        labels: dict[str, str],
        *,
        status: str = "running",
        start_succeeds: bool = True,
        start_error: Exception | None = None,
        reload_error: Exception | None = None,
    ) -> None:
        self.id = cid
        self.name = name
        self.labels = labels
        self.status = status
        self._start_succeeds = start_succeeds
        self._start_error = start_error
        self._reload_error = reload_error
        self.actions: list[str] = []

    def kill(self) -> None:
        if self.status != "running":
            raise APIError(f"container {self.name} is not running")
        self.actions.append("kill")
        self.status = "exited"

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
        required: dict[str, str] = {}
        for item in label_filters:
            k, v = item.split("=", 1)
            required[k] = v
        matched = []
        for c in self._containers:
            if (all or c.status == "running") and all_labels_match(c.labels, required):
                matched.append(c)
        return matched


def all_labels_match(labels: dict[str, str], required: dict[str, str]) -> bool:
    return all(labels.get(k) == v for k, v in required.items())


class FakeDockerClient:
    def __init__(
        self, containers: list[FakeContainer], *, list_error: Exception | None = None
    ) -> None:
        self.containers = FakeContainersAPI(containers, list_error=list_error)


def _make_consumer(
    *,
    task_id: str = "t47",
    execution_id: str = "e47",
    role: str = "consumer",
    status: str = "running",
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
        start_succeeds=start_succeeds,
        start_error=start_error,
        reload_error=reload_error,
    )


def test_package_export_identity() -> None:
    import agent.faults as pkg_faults
    import agent.faults.consumer_kill as pkg_ck

    assert pkg_faults.ConsumerKillStrategy is pkg_ck.ConsumerKillStrategy
    assert isinstance(ConsumerKillStrategy(), FaultStrategy)


def test_plan_defaults_custom_and_invalid_cfg() -> None:
    strategy = ConsumerKillStrategy()
    default_plan = strategy.plan({})
    assert default_plan.strategy == "consumer_kill"
    assert default_plan.target == "consumer"
    assert default_plan.inject_at_s == 0.0
    assert default_plan.duration_s == 0.0

    custom_plan = strategy.plan({"inject_at_s": 5, "duration_s": 10, "target": "consumer"})
    assert custom_plan.inject_at_s == 5
    assert custom_plan.duration_s == 10

    with pytest.raises(ValueError):
        strategy.plan({"target": None})
    with pytest.raises(ValueError):
        strategy.plan({"inject_at_s": True})
    with pytest.raises(ValueError):
        strategy.plan({"duration_s": False})


def test_execute_strategy_full_kill_and_recover_flow() -> None:
    target = _make_consumer(task_id="t47", execution_id="e47", role="consumer")
    broker = _make_consumer(task_id="t47", execution_id="e47", role="broker")
    other_task = _make_consumer(task_id="other", execution_id="e47", role="consumer")
    other_exec = _make_consumer(task_id="t47", execution_id="e-other", role="consumer")
    client = FakeDockerClient([target, broker, other_task, other_exec])
    sleeps: list[float] = []

    result = execute_strategy(
        ConsumerKillStrategy(),
        {"inject_at_s": 3, "duration_s": 5},
        task_id="t47",
        execution_id="e47",
        docker_client=client,
        sleep_fn=sleeps.append,
    )

    assert client.containers.last_list_kwargs == {
        "all": True,
        "filters": {
            "label": ["brp.task=t47", "brp.execution=e47", "brp.role=consumer"],
        },
    }
    assert sleeps == [3, 5]
    assert target.actions == ["kill", "reload", "start", "reload", "reload"]
    assert target.status == "running"
    assert broker.actions == []
    assert other_task.actions == []
    assert other_exec.actions == []
    assert result.handle.strategy == "consumer_kill"
    assert result.handle.target == "brp_t47_consumer"
    assert result.recovery.recovered is True
    assert result.recovery.recovered_at is not None
    assert result.verified is True
    assert result.verified_at is not None


def test_inject_validation_errors() -> None:
    strategy = ConsumerKillStrategy()
    plan = strategy.plan({})

    with pytest.raises(ValueError, match="docker_client"):
        strategy.inject(RunContext(task_id="t47", execution_id="e47", plan=plan))

    with pytest.raises(ValueError, match="task_id"):
        strategy.inject(
            RunContext(task_id="  ", execution_id="e47", plan=plan, docker_client=FakeDockerClient([]))
        )

    with pytest.raises(ValueError, match="execution_id"):
        strategy.inject(
            RunContext(task_id="t47", execution_id="", plan=plan, docker_client=FakeDockerClient([]))
        )


def test_inject_raises_when_zero_multiple_or_not_running() -> None:
    strategy = ConsumerKillStrategy()
    plan = strategy.plan({})

    with pytest.raises(RuntimeError, match="no target container"):
        strategy.inject(
            RunContext(task_id="t47", execution_id="e47", plan=plan, docker_client=FakeDockerClient([]))
        )

    dup1 = _make_consumer(cid="cid-1")
    dup2 = _make_consumer(cid="cid-2")
    with pytest.raises(RuntimeError, match="expected 1 target container"):
        strategy.inject(
            RunContext(
                task_id="t47",
                execution_id="e47",
                plan=plan,
                docker_client=FakeDockerClient([dup1, dup2]),
            )
        )

    stopped = _make_consumer(status="exited")
    with pytest.raises(RuntimeError, match="is not running"):
        strategy.inject(
            RunContext(
                task_id="t47",
                execution_id="e47",
                plan=plan,
                docker_client=FakeDockerClient([stopped]),
            )
        )


def test_recover_idempotent_after_kill_and_repeated_calls() -> None:
    target = _make_consumer(status="running")
    client = FakeDockerClient([target])
    strategy = ConsumerKillStrategy()
    ctx = RunContext(task_id="t47", execution_id="e47", plan=strategy.plan({}), docker_client=client)

    handle = strategy.inject(ctx)
    assert target.status == "exited"

    first = strategy.recover(handle)
    assert first.recovered is True
    assert first.recovered_at is not None
    assert target.actions == ["kill", "reload", "start", "reload"]

    second = strategy.recover(handle)
    assert second.recovered is True
    assert second.recovered_at is not None
    assert target.actions == ["kill", "reload", "start", "reload", "reload"]


def test_recover_filters_by_container_id_and_rejects_ambiguity_or_bad_meta() -> None:
    strategy = ConsumerKillStrategy()

    # 缺少/纯空白白名单 metadata
    bad_meta_handle = FaultHandle(
        strategy="consumer_kill",
        target="brp_t47_consumer",
        injected_at=datetime.now(UTC),
        metadata={"docker_client": FakeDockerClient([]), "task_id": " ", "execution_id": "e47", "role": "consumer"},
    )
    assert strategy.recover(bad_meta_handle).recovered is False

    # 按 container_id 精准筛选
    c1 = _make_consumer(cid="cid-1", status="exited")
    c2 = _make_consumer(cid="cid-2", status="exited")
    targeted_handle = FaultHandle(
        strategy="consumer_kill",
        target="brp_t47_consumer",
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([c1, c2]),
            "task_id": "t47",
            "execution_id": "e47",
            "role": "consumer",
            "container_id": "cid-2",
        },
    )
    report = strategy.recover(targeted_handle)
    assert report.recovered is True
    assert c1.actions == []
    assert c2.status == "running"

    # 无 container_id 且命中多容器 -> 拒绝歧义
    ambiguous_handle = FaultHandle(
        strategy="consumer_kill",
        target="brp_t47_consumer",
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([c1, c2]),
            "task_id": "t47",
            "execution_id": "e47",
            "role": "consumer",
        },
    )
    ambiguous_report = strategy.recover(ambiguous_handle)
    assert ambiguous_report.recovered is False
    assert "ambiguous" in ambiguous_report.detail


def test_recover_returns_false_on_missing_stuck_or_docker_error() -> None:
    strategy = ConsumerKillStrategy()

    missing_handle = FaultHandle(
        strategy="consumer_kill",
        target="brp_t47_consumer",
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([]),
            "task_id": "t47",
            "execution_id": "e47",
            "role": "consumer",
            "container_id": "cid-missing",
        },
    )
    assert strategy.recover(missing_handle).recovered is False

    stuck = _make_consumer(status="exited", start_succeeds=False)
    stuck_handle = FaultHandle(
        strategy="consumer_kill",
        target=stuck.name,
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([stuck]),
            "task_id": "t47",
            "execution_id": "e47",
            "role": "consumer",
            "container_id": stuck.id,
        },
    )
    assert strategy.recover(stuck_handle).recovered is False

    err_container = _make_consumer(status="exited", start_error=APIError("daemon error"))
    err_handle = FaultHandle(
        strategy="consumer_kill",
        target=err_container.name,
        injected_at=datetime.now(UTC),
        metadata={
            "docker_client": FakeDockerClient([err_container]),
            "task_id": "t47",
            "execution_id": "e47",
            "role": "consumer",
            "container_id": err_container.id,
        },
    )
    err_report = strategy.recover(err_handle)
    assert err_report.recovered is False
    assert "docker error" in err_report.detail


def test_verify_edge_cases_and_docker_errors() -> None:
    strategy = ConsumerKillStrategy()
    plan = strategy.plan({})

    assert strategy.verify(RunContext(task_id="t47", execution_id="e47", plan=plan)) is False
    assert (
        strategy.verify(
            RunContext(task_id="t47", execution_id="e47", plan=plan, docker_client=FakeDockerClient([]))
        )
        is False
    )

    exited = _make_consumer(status="exited")
    assert (
        strategy.verify(
            RunContext(
                task_id="t47", execution_id="e47", plan=plan, docker_client=FakeDockerClient([exited])
            )
        )
        is False
    )

    running = _make_consumer(status="running")
    assert (
        strategy.verify(
            RunContext(
                task_id="t47", execution_id="e47", plan=plan, docker_client=FakeDockerClient([running])
            )
        )
        is True
    )

    gone = _make_consumer(status="running", reload_error=NotFound("gone"))
    assert (
        strategy.verify(
            RunContext(
                task_id="t47", execution_id="e47", plan=plan, docker_client=FakeDockerClient([gone])
            )
        )
        is False
    )

    broken_client = FakeDockerClient([], list_error=DockerException("boom"))
    assert (
        strategy.verify(
            RunContext(task_id="t47", execution_id="e47", plan=plan, docker_client=broken_client)
        )
        is False
    )
