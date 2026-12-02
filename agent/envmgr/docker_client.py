"""Docker SDK 封装 + brp label 白名单过滤（工程目录 §3.2；实施规划决策 8）。

实验资源的一切查询/销毁都经本模块的 label AND 过滤入口；remove 类操作只应
接收本模块查询返回的对象，绝不按外部传入的裸名字操作容器。
"""

import docker

LABEL_TASK = "brp.task"
LABEL_EXECUTION = "brp.execution"
LABEL_ROLE = "brp.role"

# client 超时契约（day22 评审 I-2，与 lab/conftest.DOCKER_CLIENT_TIMEOUT_S 同值同源）：
# 显式 300s 而非 docker-py 默认 60s——等待型调用（如 _setup_broker 的 containers.run，
# 内部连接重试 10×3s）在失败路径上可逼近默认上限。两侧勿单方漂移（agent 侧钉子：
# tests/test_docker_client.py）。
DOCKER_CLIENT_TIMEOUT_S = 300


def get_client():
    """按环境（本机 npipe / 容器内 DOCKER_HOST）返回 docker client（显式 timeout）。"""
    return docker.from_env(timeout=DOCKER_CLIENT_TIMEOUT_S)


def _require_non_empty(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value


def _label_filters(
    task_id: str,
    execution_id: str | None = None,
    role: str | None = None,
) -> list[str]:
    filters = [f"{LABEL_TASK}={_require_non_empty('task_id', task_id)}"]
    if execution_id is not None:
        filters.append(f"{LABEL_EXECUTION}={_require_non_empty('execution_id', execution_id)}")
    if role is not None:
        filters.append(f"{LABEL_ROLE}={_require_non_empty('role', role)}")
    return filters


def lab_containers(
    client,
    task_id: str,
    execution_id: str | None = None,
    role: str | None = None,
) -> list:
    """按 label 白名单查实验容器（含已停止的）。"""
    return client.containers.list(
        all=True, filters={"label": _label_filters(task_id, execution_id, role)}
    )


def lab_networks(client, task_id: str, execution_id: str | None = None) -> list:
    return client.networks.list(filters={"label": _label_filters(task_id, execution_id)})


def lab_volumes(client, task_id: str, execution_id: str | None = None) -> list:
    return client.volumes.list(filters={"label": _label_filters(task_id, execution_id)})
