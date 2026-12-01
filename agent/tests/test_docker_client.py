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
