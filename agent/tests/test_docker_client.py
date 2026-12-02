"""envmgr/docker_client.py 单测（2026-11-30 走查 #2）：client 超时契约。

day22 评审 I-2 定的契约（lab/conftest.py 先落地）：docker client 显式 timeout=300，
不吃 docker-py 默认 60s——agent 侧 get_client() 曾漏设（等待型调用 containers.run
在 setup_broker 失败重试路径上可逼近 60s），本文件把契约钉到 agent 侧。
"""

from types import SimpleNamespace

import docker

from envmgr import docker_client


def test_get_client_sets_explicit_timeout(monkeypatch):
    """get_client 必须显式传 timeout=DOCKER_CLIENT_TIMEOUT_S（与 lab/conftest 同契约）。"""
    captured: dict = {}

    def fake_from_env(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(**kwargs)

    monkeypatch.setattr(docker, "from_env", fake_from_env)
    docker_client.get_client()
    assert captured.get("timeout") == docker_client.DOCKER_CLIENT_TIMEOUT_S
    assert captured["timeout"] == 300  # 数值与 lab/conftest.DOCKER_CLIENT_TIMEOUT_S 一致，勿单侧漂移


def test_lab_containers_supports_role_filter():
    """lab_containers 传入 role 时必须在 label 过滤中带上 brp.role=<role>。"""
    recorded: dict = {}

    class FakeContainers:
        def list(self, **kwargs):
            recorded.update(kwargs)
            return []

    fake_client = SimpleNamespace(containers=FakeContainers())
    docker_client.lab_containers(fake_client, "t47", execution_id="e47", role="consumer")
    assert recorded == {
        "all": True,
        "filters": {
            "label": [
                "brp.task=t47",
                "brp.execution=e47",
                "brp.role=consumer",
            ]
        },
    }

    recorded.clear()
    docker_client.lab_containers(fake_client, "t47", execution_id="e47")
    assert recorded == {
        "all": True,
        "filters": {
            "label": [
                "brp.task=t47",
                "brp.execution=e47",
            ]
        },
    }


def test_lab_containers_rejects_empty_label_values():
    """传入空串/纯空白的 task_id/execution_id/role 必须拒绝，防止静默放宽白名单。"""
    import pytest

    fake_client = SimpleNamespace(containers=SimpleNamespace(list=lambda **_: []))
    with pytest.raises(ValueError, match="task_id"):
        docker_client.lab_containers(fake_client, "")
    with pytest.raises(ValueError, match="execution_id"):
        docker_client.lab_containers(fake_client, "t47", execution_id="")
    with pytest.raises(ValueError, match="role"):
        docker_client.lab_containers(fake_client, "t47", execution_id="e47", role="  ")
