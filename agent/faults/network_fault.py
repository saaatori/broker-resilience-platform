"""策略③：网络故障注入与恢复（M3 第 49 天，实施规划 §10）。

经 Toxiproxy 控制面 HTTP API（默认 :8474）向指定代理（up/down）注入
latency 或 timeout toxic，recover 删除对应 toxic（404 视为已删除幂等成功），
verify 查询 toxic 列表确认目标规则已移除。
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import requests

from .base import FaultHandle, FaultPlan, RecoveryReport, RunContext

logger = logging.getLogger(__name__)

SUPPORTED_TOXIC_TYPES = ("latency", "timeout")
SUPPORTED_STREAMS = ("downstream", "upstream")
HTTP_TIMEOUT_S = 10.0


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _validate_non_negative_int_ms(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"{name} must be an integer number of milliseconds, got {value!r}")
    return int(value)


def _validate_toxicity(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"toxicity must be a finite number in (0, 1], got {value!r}")
    if value <= 0.0 or value > 1.0:
        raise ValueError(f"toxicity must be in (0, 1], got {value!r}")
    return float(value)


def _normalize_base_url(url: Any) -> str:
    if not _is_non_empty_str(url):
        raise ValueError(f"toxiproxy_url must be a non-empty http(s) URL, got {url!r}")
    cleaned = url.strip().rstrip("/")
    if not cleaned.startswith(("http://", "https://")):
        raise ValueError(f"toxiproxy_url must start with http:// or https://, got {url!r}")
    return cleaned


class NetworkFaultStrategy:
    """Toxiproxy 网络故障策略（支持 latency / timeout）。"""

    name = "network_fault"

    def plan(self, cfg: dict[str, Any]) -> FaultPlan:
        target = cfg.get("target", "up")
        if not _is_non_empty_str(target):
            raise ValueError(f"target must be a non-empty string, got {target!r}")
        toxic_type = cfg.get("toxic_type", "latency")
        if toxic_type not in SUPPORTED_TOXIC_TYPES:
            raise ValueError(
                f"unsupported toxic_type {toxic_type!r}, expected one of {SUPPORTED_TOXIC_TYPES}"
            )

        stream = cfg.get("stream", "downstream")
        if stream not in SUPPORTED_STREAMS:
            raise ValueError(
                f"unsupported stream {stream!r}, expected one of {SUPPORTED_STREAMS}"
            )

        toxicity = _validate_toxicity(cfg.get("toxicity", 1.0))

        if toxic_type == "latency":
            attributes = {
                "latency": _validate_non_negative_int_ms("latency_ms", cfg.get("latency_ms", 500)),
                "jitter": _validate_non_negative_int_ms("jitter_ms", cfg.get("jitter_ms", 0)),
            }
        else:
            attributes = {
                "timeout": _validate_non_negative_int_ms("timeout_ms", cfg.get("timeout_ms", 0)),
            }

        default_toxic_name = f"brp_{toxic_type}_{target}"
        toxic_name = cfg.get("toxic_name", default_toxic_name)
        if not _is_non_empty_str(toxic_name):
            raise ValueError(f"toxic_name must be a non-empty string, got {toxic_name!r}")

        return FaultPlan(
            strategy=self.name,
            target=target,
            inject_at_s=cfg.get("inject_at_s", 0.0),
            duration_s=cfg.get("duration_s", 0.0),
            params={
                "toxic_name": toxic_name.strip(),
                "toxic_type": toxic_type,
                "stream": stream,
                "toxicity": toxicity,
                "attributes": attributes,
            },
        )

    def inject(self, ctx: RunContext) -> FaultHandle:
        base_url = _normalize_base_url(ctx.extra.get("toxiproxy_url"))
        http_client = ctx.extra.get("http_client", requests)
        proxy = ctx.plan.target
        params = ctx.plan.params

        payload = {
            "name": params["toxic_name"],
            "type": params["toxic_type"],
            "stream": params["stream"],
            "toxicity": params["toxicity"],
            "attributes": dict(params["attributes"]),
        }
        url = f"{base_url}/proxies/{quote(proxy, safe='')}/toxics"
        resp = http_client.post(url, json=payload, timeout=HTTP_TIMEOUT_S)
        if resp.status_code == 409:
            # 同名残留 toxic 冲突：先删旧再重建，保证注入幂等
            del_url = f"{url}/{quote(params['toxic_name'], safe='')}"
            del_resp = http_client.delete(del_url, timeout=HTTP_TIMEOUT_S)
            if del_resp.status_code not in (200, 204, 404):
                del_resp.raise_for_status()
            resp = http_client.post(url, json=payload, timeout=HTTP_TIMEOUT_S)
        resp.raise_for_status()

        return FaultHandle(
            strategy=self.name,
            target=proxy,
            injected_at=datetime.now(UTC),
            # http_client 为运行期对象，审计序列化时须剥离
            metadata={
                "toxiproxy_url": base_url,
                "proxy": proxy,
                "toxic_name": params["toxic_name"],
                "toxic_type": params["toxic_type"],
                "http_client": http_client,
            },
        )

    def recover(self, handle: FaultHandle) -> RecoveryReport:
        meta = handle.metadata
        base_url_raw = meta.get("toxiproxy_url")
        proxy = meta.get("proxy")
        toxic_name = meta.get("toxic_name")
        http_client = meta.get("http_client", requests)

        if (
            not _is_non_empty_str(base_url_raw)
            or not _is_non_empty_str(proxy)
            or not _is_non_empty_str(toxic_name)
        ):
            return RecoveryReport(
                recovered=False,
                recovered_at=None,
                detail="missing toxiproxy metadata in FaultHandle",
            )

        base_url = base_url_raw.strip().rstrip("/")
        url = (
            f"{base_url}/proxies/{quote(proxy, safe='')}/toxics/{quote(toxic_name, safe='')}"
        )
        try:
            resp = http_client.delete(url, timeout=HTTP_TIMEOUT_S)
        except requests.RequestException as exc:
            logger.warning("toxiproxy request error during recover of %s: %s", toxic_name, exc)
            return RecoveryReport(
                recovered=False,
                recovered_at=None,
                detail=f"toxiproxy request error during recover: {exc}",
            )

        if resp.status_code in (200, 204):
            return RecoveryReport(
                recovered=True,
                recovered_at=datetime.now(UTC),
                detail=f"toxic {toxic_name} removed from proxy {proxy}",
            )
        if resp.status_code == 404:
            return RecoveryReport(
                recovered=True,
                recovered_at=datetime.now(UTC),
                detail=f"toxic {toxic_name} already removed from proxy {proxy}",
            )
        return RecoveryReport(
            recovered=False,
            recovered_at=None,
            detail=f"toxiproxy delete returned HTTP {resp.status_code} for {toxic_name}",
        )

    def verify(self, ctx: RunContext) -> bool:
        try:
            base_url = _normalize_base_url(ctx.extra.get("toxiproxy_url"))
        except ValueError:
            return False

        toxic_name = ctx.plan.params.get("toxic_name")
        if not _is_non_empty_str(toxic_name):
            return False

        http_client = ctx.extra.get("http_client", requests)
        url = f"{base_url}/proxies/{quote(ctx.plan.target, safe='')}/toxics"
        try:
            resp = http_client.get(url, timeout=HTTP_TIMEOUT_S)
            if resp.status_code != 200:
                return False
            toxics = resp.json()
        except (requests.RequestException, ValueError) as exc:
            logger.warning("toxiproxy error during verify of %s: %s", toxic_name, exc)
            return False

        if not isinstance(toxics, list):
            return False
        return all(
            not (isinstance(item, dict) and item.get("name") == toxic_name) for item in toxics
        )
