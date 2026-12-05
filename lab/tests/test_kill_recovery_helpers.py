"""第 54 天：consumer_kill_recovery 场景防漂移钉子（纯函数与默认参数形态）。"""

import json
from pathlib import Path

from lab.scenarios.consumer_kill_recovery.test_flow import (
    DEFAULT_SCENARIO_ASSERTIONS,
    resolve_assertions,
)

SCENARIO_DIR = Path(__file__).resolve().parents[1] / "scenarios" / "consumer_kill_recovery"


def test_default_params_shape_matches_plan() -> None:
    """默认参数钉子：2000 条/100/s、10s 注入、15s 故障、恢复超时 60s、三断言。"""
    params = json.loads((SCENARIO_DIR / "params.default.json").read_text(encoding="utf-8"))
    assert params["message_count"] == 2000
    assert params["publish_rate"] == 100
    assert params["fault"] == {"strategy": "consumer_kill", "inject_at_s": 10, "duration_s": 15}
    assert params["recovery_timeout_s"] == 60
    assert params["idle_timeout_s"] == 30
    assert params["assertions"] == [dict(a) for a in DEFAULT_SCENARIO_ASSERTIONS]


def test_default_assertions_tolerate_small_dup_but_no_loss() -> None:
    """断言语义：不丢（loss=0）+ 处理完成（rate=1）+ dup 容忍 1%（in-flight 重投）。"""
    by_metric = {a["metric"]: a for a in DEFAULT_SCENARIO_ASSERTIONS}
    assert by_metric["loss_rate"] == {"metric": "loss_rate", "op": "<=", "value": 0.0}
    assert by_metric["processed_rate"]["value"] == 1.0
    assert 0 < by_metric["dup_rate"]["value"] <= 0.01


def test_resolve_assertions_default_none_and_explicit_empty() -> None:
    assert resolve_assertions({}) == [dict(a) for a in DEFAULT_SCENARIO_ASSERTIONS]
    assert resolve_assertions({"assertions": None}) == [dict(a) for a in DEFAULT_SCENARIO_ASSERTIONS]
    assert resolve_assertions({"assertions": []}) == []  # 显式空集保留（同场景① 语义）
