"""第 49 天：NetworkFaultStrategy 单测（mock Toxiproxy HTTP API）。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
import requests

from faults.base import FaultHandle, FaultStrategy, RunContext, execute_strategy
from faults.network_fault import NetworkFaultStrategy


class FakeResponse:
    def __init__(self, status_code: int = 200, json_data: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.text = text

    def json(self) -> Any:
        if isinstance(self._json_data, Exception):
            raise self._json_data
        return self._json_data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class FakeToxiproxyHTTP:
    """模拟 requests 的 post / delete / get 接口。"""

    def __init__(
        self,
        *,
        post_status: int = 200,
        delete_status: int = 204,
        delete_error: Exception | None = None,
        get_status: int = 200,
        get_error: Exception | None = None,
        get_override_json: Any = None,
    ) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.toxics: dict[str, list[dict[str, Any]]] = {}
        self._post_status = post_status
        self._delete_status = delete_status
        self._delete_error = delete_error
        self._get_status = get_status
        self._get_error = get_error
        self._get_override_json = get_override_json

    def post(self, url: str, *, json: dict[str, Any], timeout: float) -> FakeResponse:
        self.calls.append(("POST", url, {"json": json, "timeout": timeout}))
        if self._post_status >= 400:
            return FakeResponse(self._post_status, text="post error")
        proxy = url.split("/proxies/")[1].split("/toxics")[0]
        existing = self.toxics.setdefault(proxy, [])
        if any(t.get("name") == json.get("name") for t in existing):
            return FakeResponse(409, text="toxic already exists")
        existing.append(dict(json))
        return FakeResponse(self._post_status, json_data=json)

    def delete(self, url: str, *, timeout: float) -> FakeResponse:
        self.calls.append(("DELETE", url, {"timeout": timeout}))
        if self._delete_error is not None:
            raise self._delete_error
        proxy = url.split("/proxies/")[1].split("/toxics/")[0]
        toxic_name = url.rsplit("/toxics/", 1)[1]
        if self._delete_status in (200, 204):
            existing = self.toxics.get(proxy, [])
            remaining = [t for t in existing if t.get("name") != toxic_name]
            if len(remaining) == len(existing):
                return FakeResponse(404, text="not found")
            self.toxics[proxy] = remaining
        return FakeResponse(self._delete_status)

    def get(self, url: str, *, timeout: float) -> FakeResponse:
        self.calls.append(("GET", url, {"timeout": timeout}))
        if self._get_error is not None:
            raise self._get_error
        if self._get_override_json is not None:
            return FakeResponse(self._get_status, json_data=self._get_override_json)
        proxy = url.split("/proxies/")[1].split("/toxics")[0]
        return FakeResponse(self._get_status, json_data=list(self.toxics.get(proxy, [])))


def test_package_export_identity() -> None:
    import agent.faults as pkg_faults
    import agent.faults.network_fault as pkg_nf

    assert pkg_faults.NetworkFaultStrategy is pkg_nf.NetworkFaultStrategy
    assert isinstance(NetworkFaultStrategy(), FaultStrategy)


def test_plan_latency_timeout_and_invalid_cfg() -> None:
    strategy = NetworkFaultStrategy()

    lat_plan = strategy.plan({"toxic_type": "latency", "latency_ms": 300, "jitter_ms": 50})
    assert lat_plan.strategy == "network_fault"
    assert lat_plan.target == "up"
    assert lat_plan.params["toxic_type"] == "latency"
    assert lat_plan.params["attributes"] == {"latency": 300, "jitter": 50}
    assert lat_plan.params["toxic_name"] == "brp_latency_up"

    to_plan = strategy.plan({"target": "down", "toxic_type": "timeout", "timeout_ms": 1500})
    assert to_plan.target == "down"
    assert to_plan.params["toxic_type"] == "timeout"
    assert to_plan.params["attributes"] == {"timeout": 1500}

    for bad_cfg in (
        {"toxic_type": "bandwidth"},
        {"stream": "both"},
        {"latency_ms": -1},
        {"latency_ms": 499.9},
        {"latency_ms": True},
        {"jitter_ms": float("nan")},
        {"toxic_type": "timeout", "timeout_ms": -5},
        {"toxicity": 0},
        {"toxicity": 1.5},
        {"toxicity": -0.1},
        {"toxic_name": "  "},
    ):
        with pytest.raises(ValueError):
            strategy.plan(bad_cfg)

    with pytest.raises(ValueError, match="target"):
        strategy.plan({"target": None})


def test_execute_strategy_full_latency_inject_recover_verify() -> None:
    http = FakeToxiproxyHTTP()
    sleeps: list[float] = []

    result = execute_strategy(
        NetworkFaultStrategy(),
        {
            "inject_at_s": 2,
            "duration_s": 5,
            "toxic_type": "latency",
            "stream": "upstream",
            "latency_ms": 400,
        },
        task_id="t49",
        execution_id="e49",
        extra={"toxiproxy_url": "http://brp_t49_proxy:8474/", "http_client": http},
        sleep_fn=sleeps.append,
    )

    assert sleeps == [2, 5]
    assert [m for m, _, _ in http.calls] == ["POST", "DELETE", "GET"]
    assert http.calls[0][1] == "http://brp_t49_proxy:8474/proxies/up/toxics"
    assert http.calls[0][2]["json"]["type"] == "latency"
    assert http.calls[0][2]["json"]["stream"] == "upstream"
    assert http.calls[0][2]["json"]["attributes"] == {"latency": 400, "jitter": 0}
    assert all(call[2]["timeout"] == 10.0 for call in http.calls)
    assert http.calls[1][1] == "http://brp_t49_proxy:8474/proxies/up/toxics/brp_latency_up"
    assert http.calls[2][1] == "http://brp_t49_proxy:8474/proxies/up/toxics"
    assert result.recovery.recovered is True
    assert result.verified is True
    assert result.verified_at is not None


def test_inject_validation_and_http_error() -> None:
    strategy = NetworkFaultStrategy()
    plan = strategy.plan({})

    with pytest.raises(ValueError, match="toxiproxy_url"):
        strategy.inject(RunContext(task_id="t49", execution_id="e49", plan=plan))
    with pytest.raises(ValueError, match="toxiproxy_url"):
        strategy.inject(
            RunContext(
                task_id="t49",
                execution_id="e49",
                plan=plan,
                extra={"toxiproxy_url": "ftp://bad:8474"},
            )
        )

    failing_http = FakeToxiproxyHTTP(post_status=500)
    with pytest.raises(requests.HTTPError):
        strategy.inject(
            RunContext(
                task_id="t49",
                execution_id="e49",
                plan=plan,
                extra={"toxiproxy_url": "http://proxy:8474", "http_client": failing_http},
            )
        )


def test_inject_replaces_conflicting_leftover_toxic() -> None:
    strategy = NetworkFaultStrategy()
    plan = strategy.plan({"toxic_type": "latency", "latency_ms": 300})
    http = FakeToxiproxyHTTP()
    http.toxics["up"] = [{"name": "brp_latency_up", "type": "latency", "attributes": {"latency": 10}}]
    ctx = RunContext(
        task_id="t49",
        execution_id="e49",
        plan=plan,
        extra={"toxiproxy_url": "http://proxy:8474", "http_client": http},
    )

    handle = strategy.inject(ctx)
    assert handle.metadata["toxic_name"] == "brp_latency_up"
    assert [m for m, _, _ in http.calls] == ["POST", "DELETE", "POST"]
    assert http.toxics["up"][0]["attributes"]["latency"] == 300


def test_recover_idempotent_404_and_failure_branches() -> None:
    strategy = NetworkFaultStrategy()
    http = FakeToxiproxyHTTP()
    ctx = RunContext(
        task_id="t49",
        execution_id="e49",
        plan=strategy.plan({"toxic_type": "timeout", "timeout_ms": 0}),
        extra={"toxiproxy_url": "http://proxy:8474", "http_client": http},
    )

    handle = strategy.inject(ctx)
    first = strategy.recover(handle)
    assert first.recovered is True
    assert first.recovered_at is not None

    # 二次 recover 收到 404 -> 幂等成功
    second = strategy.recover(handle)
    assert second.recovered is True
    assert "already removed" in second.detail

    # 500 -> recovered=False
    err_http = FakeToxiproxyHTTP(delete_status=500)
    err_handle = FaultHandle(
        strategy="network_fault",
        target="up",
        injected_at=datetime.now(UTC),
        metadata={
            "toxiproxy_url": "http://proxy:8474",
            "proxy": "up",
            "toxic_name": "brp_timeout_up",
            "http_client": err_http,
        },
    )
    err_report = strategy.recover(err_handle)
    assert err_report.recovered is False
    assert "HTTP 500" in err_report.detail

    # RequestException -> recovered=False
    net_http = FakeToxiproxyHTTP(delete_error=requests.ConnectionError("refused"))
    net_handle = FaultHandle(
        strategy="network_fault",
        target="up",
        injected_at=datetime.now(UTC),
        metadata={
            "toxiproxy_url": "http://proxy:8474",
            "proxy": "up",
            "toxic_name": "brp_timeout_up",
            "http_client": net_http,
        },
    )
    net_report = strategy.recover(net_handle)
    assert net_report.recovered is False
    assert "request error" in net_report.detail

    # 缺失 metadata -> recovered=False
    bad_handle = FaultHandle(
        strategy="network_fault",
        target="up",
        injected_at=datetime.now(UTC),
        metadata={},
    )
    assert strategy.recover(bad_handle).recovered is False


def test_verify_detects_remaining_toxic_and_errors() -> None:
    strategy = NetworkFaultStrategy()
    plan = strategy.plan({"toxic_type": "latency", "latency_ms": 200})
    http = FakeToxiproxyHTTP()
    ctx = RunContext(
        task_id="t49",
        execution_id="e49",
        plan=plan,
        extra={"toxiproxy_url": "http://proxy:8474", "http_client": http},
    )

    # 注入后未删除 -> verify False
    strategy.inject(ctx)
    assert strategy.verify(ctx) is False

    # 仅有无关 toxic 共存、无目标 toxic -> verify True
    other_http = FakeToxiproxyHTTP()
    other_http.toxics["up"] = [{"name": "other_unrelated_toxic"}]
    other_ctx = RunContext(
        task_id="t49",
        execution_id="e49",
        plan=plan,
        extra={"toxiproxy_url": "http://proxy:8474", "http_client": other_http},
    )
    assert strategy.verify(other_ctx) is True

    # 非列表 JSON 响应 -> verify False
    dict_ctx = RunContext(
        task_id="t49",
        execution_id="e49",
        plan=plan,
        extra={
            "toxiproxy_url": "http://proxy:8474",
            "http_client": FakeToxiproxyHTTP(get_override_json={"error": "unexpected"}),
        },
    )
    assert strategy.verify(dict_ctx) is False

    # 缺少 toxiproxy_url -> False
    assert strategy.verify(RunContext(task_id="t49", execution_id="e49", plan=plan)) is False

    # GET 非 200 / RequestException -> False
    bad_status_ctx = RunContext(
        task_id="t49",
        execution_id="e49",
        plan=plan,
        extra={"toxiproxy_url": "http://proxy:8474", "http_client": FakeToxiproxyHTTP(get_status=503)},
    )
    assert strategy.verify(bad_status_ctx) is False

    bad_net_ctx = RunContext(
        task_id="t49",
        execution_id="e49",
        plan=plan,
        extra={
            "toxiproxy_url": "http://proxy:8474",
            "http_client": FakeToxiproxyHTTP(get_error=requests.Timeout("timed out")),
        },
    )
    assert strategy.verify(bad_net_ctx) is False
