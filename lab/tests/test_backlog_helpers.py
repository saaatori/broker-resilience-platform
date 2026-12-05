"""场景③ backlog 防漂移钉子（day57）：params 定稿值与本文件失配即红。"""

from __future__ import annotations

import json
from pathlib import Path

PARAMS = Path(__file__).resolve().parents[1] / "scenarios" / "backlog" / "params.default.json"


def test_backlog_params_pinned():
    """定稿值：1000 条 / 发布 100/s / 处理耗时 0.02s（消费≈50/s）/ idle 30s / 四断言。"""
    params = json.loads(PARAMS.read_text(encoding="utf-8"))
    assert params["message_count"] == 1000
    assert params["publish_rate"] == 100
    assert params["process_delay_s"] == 0.02
    assert params["idle_timeout_s"] == 30
    assert "fault" not in params  # 积压场景无故障键（同场景①口径）
    assert "observe_window_s" not in params  # v1.3 已删除的死键
    assert params["assertions"] == [
        {"metric": "processed_rate", "op": ">=", "value": 1.0},
        {"metric": "dup_rate", "op": "<=", "value": 0.0},
        {"metric": "loss_rate", "op": "<=", "value": 0.0},
        {"metric": "avg_delivery_latency_s", "op": ">=", "value": 2.0},
    ]


def test_backlog_params_passes_protocol_schema():
    """定稿 params 须过协议 v1.3 schema（process_delay_s 已入 properties）。"""
    import jsonschema

    schema = json.loads(
        (Path(__file__).resolve().parents[2] / "docs" / "protocol" / "schema"
         / "params_snapshot.schema.json").read_text(encoding="utf-8")
    )
    params = json.loads(PARAMS.read_text(encoding="utf-8"))
    jsonschema.validate(params, schema)
