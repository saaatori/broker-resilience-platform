"""场景③消息积压（M3 第 57 天，实施规划 §5/§6）：降速消费 → 积压增长 → 排空清空观察。

编排（与场景②的差异 = 无故障窗口 + 消费降速）：
- producer 全速发布（n 条 @ publish_rate）；consumer 单实例带 --process-delay-s 降速
  （v1.3，每条消息 DELIVERED 后、PROCESSED 前的业务处理耗时）——消费速率 < 发布速率，
  队列 Ready 深度增长即积压；
- **深度采样线程**每 1s 被动声明采样业务队列 Ready 深度（复用场景② sampler 口径：
  每次短连，day22 I-1），自两线程启动后起、consumer join 后止——断言峰值 > 0
  （积压真实发生）且终值 == 0（清空）；
- 发布结束后 consumer 排空至 max_messages 达成（stopped=max、rc=0——单消费者吃满 n
  与场景①同口径，非场景②的 idle 排空）；
- 对账：producer summary 权威 + JSONL 消费侧权威，五阶段计数双面断言、差集空、
  dup=0（无故障无重投）；avg_delivery_latency_s（=首 ACKED−首 SEND，不含处理耗时
  ——2026-11-30 定稿）作为积压证据入断言集（期望≈5s，下界 2.0）；
- results.json 落 summary（含 backlog_peak_depth / backlog_final_depth / 样本数）
  与 reconciliation；无 fault 窗口故无 faults 键（同场景①）。

依赖：进程在实验网内且可访 recorder/代理（生产=agent 容器；手跑=网内容器挂 repo）。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
import uuid
from pathlib import Path

import pytest

from agent.reconcile.counter import count_stages
from agent.reconcile.metrics import compute_metrics, evaluate_assertions
from lab.conftest import PROXY_AMQP_PORT, PROXY_AMQP_PORT_DOWN
from lab.helpers.events import EVENT_DELIVERED, PROBE_PREFIX
from lab.scenarios.consumer_kill_recovery.test_flow import queue_depth_sampler
from lab.scenarios.normal_delivery.test_flow import parse_summary

DEFAULT_SCENARIO_ASSERTIONS = (
    {"metric": "processed_rate", "op": ">=", "value": 1.0},
    {"metric": "dup_rate", "op": "<=", "value": 0.0},  # 无故障无重投（场景①口径，非场景②容忍）
    {"metric": "loss_rate", "op": "<=", "value": 0.0},
    {"metric": "avg_delivery_latency_s", "op": ">=", "value": 2.0},  # 积压证据（期望≈5s）
)


def test_backlog(params, task_id, recorder_url, run_helper, read_jsonl):
    """降速消费致积压增长，排空后清零、零丢失、延迟证据在档。"""
    n = params["message_count"]
    rate = params.get("publish_rate", 0)
    process_delay_s = params.get("process_delay_s", 0)
    idle_timeout_s = params.get("idle_timeout_s", 30)
    if process_delay_s <= 0:
        pytest.fail("本场景须 params.process_delay_s > 0（降速消费制造积压——v1.3）")

    # ⓪ 残留护栏 + recorder 存活探针（同场景①②）
    residue = [e for e in read_jsonl() if not e["message_id"].startswith(PROBE_PREFIX)]
    if residue:
        pytest.fail(f"检测到上次运行残留 {len(residue)} 行——先 lab_factory down 或换 task_id 再跑")
    probe = {"message_id": f"{PROBE_PREFIX}{uuid.uuid4()}", "event": EVENT_DELIVERED, "ts": "t"}
    req = urllib.request.Request(
        recorder_url, data=json.dumps(probe).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert resp.status == 200

    # ① producer / 降速 consumer 并行在跑（编排零点）
    producer_box: dict = {}
    consumer_box: dict = {}

    def run_producer() -> None:
        code, output = run_helper(
            "producer",
            "--host", f"brp_{task_id}_proxy", "--port", str(PROXY_AMQP_PORT),
            "--count", str(n), "--rate", str(rate),
            "--recorder-url", recorder_url,
        )
        producer_box["code"], producer_box["output"] = code, output

    def run_consumer() -> None:
        code, output = run_helper(
            "consumer",
            "--host", f"brp_{task_id}_proxy", "--port", str(PROXY_AMQP_PORT_DOWN),
            "--max-messages", str(n), "--idle-timeout-s", str(idle_timeout_s),
            "--process-delay-s", str(process_delay_s),
            "--recorder-url", recorder_url,
        )
        consumer_box["code"], consumer_box["output"] = code, output

    producer_t = threading.Thread(target=run_producer, name="producer")
    consumer_t = threading.Thread(target=run_consumer, name="consumer")
    producer_t.start()
    consumer_t.start()

    # ② 积压观察：深度采样线程（1s 周期，consumer 结束后自然停止；
    # 暂态异常跳过不记——记 0 会让 final==0 断言假绿）
    depths: list[int] = []

    def observe_depth() -> None:
        sample = queue_depth_sampler(task_id)
        while consumer_t.is_alive():
            try:
                depths.append(sample())
            except Exception:  # noqa: BLE001 — 暂态连接异常跳过该点
                pass
            time.sleep(1.0)
        # 终值补采：循环条件是 consumer 存活，最后一点是死前 ≤1s 的旧值——
        # consumer 结束（主线程已 join）后队列无并发写，此刻采样才是排空终态
        try:
            depths.append(sample())
        except Exception:  # noqa: BLE001
            pass

    observer_t = threading.Thread(target=observe_depth, name="depth-observer", daemon=True)
    observer_t.start()

    # ③ 会合：producer 全量确认；consumer 吃满 n 条（stopped=max、rc=0——场景①口径）。
    # consumer 时长上界 = 消费全量耗时 + 发布全量耗时 + 余量（不依赖速率配比公式）。
    producer_t.join(timeout=max(60.0, n / max(rate, 1) + 60))
    consumer_t.join(timeout=n * process_delay_s + n / max(rate, 1) + 120)
    observer_t.join(timeout=12)  # 覆盖终值补采：1s sleep + 单样本 socket_timeout=10s（评审 M-1）
    assert not observer_t.is_alive(), "深度观察线程未在超时内完成终值补采"
    assert not producer_t.is_alive() and not consumer_t.is_alive(), "producer/consumer 未按时结束"

    assert producer_box["code"] == 0, producer_box["output"][-2000:]
    producer = parse_summary(producer_box["output"], required=("sent", "confirmed", "failed", "recorder_misses"))
    assert producer["sent"] == n and producer["confirmed"] == n and producer["failed"] == 0
    assert producer["recorder_misses"] == 0
    assert consumer_box["code"] == 0, consumer_box["output"][-2000:]
    consumer = parse_summary(
        consumer_box["output"], required=("delivered", "processed", "acked", "requeued", "stopped")
    )
    assert consumer["acked"] == n and consumer["requeued"] == 0 and consumer["stopped"] == "max"

    # ④ 积压观察断言：峰值 > 0（积压真实发生）且终值 == 0（清空）。
    # 观察面（peak/final/samples）只进 print 与断言消息，不进 results.json——
    # summary 键集受冻结 result schema 约束（additionalProperties:false，评审 C-1）。
    assert len(depths) >= 3, f"深度采样点过少：{depths}"
    peak, final = max(depths), depths[-1]
    assert peak > 0, f"未观察到积压（peak={peak}）——检查 process_delay_s 与 publish_rate 配比"
    assert final == 0, f"排空后队列非空：final={final}（最后 5 点={depths[-5:]}）"
    print(f"[backlog] peak={peak} final={final} samples={len(depths)}")

    # ⑤ 对账：五阶段计数双面断言、差集空（无故障无重投，delivered == n）
    events = read_jsonl()
    result = count_stages(events, producer_summary=producer)
    assert result["sent"] == n and result["confirmed"] == n
    assert result["delivered"] == n
    assert result["processed_unique"] == n, f"消息未全部处理完：{result['processed_unique']}/{n}"
    assert result["acked"] == n, f"消息未全部确认：{result['acked']}/{n}"
    evidence = count_stages(events)
    assert evidence["sent"] == n and evidence["confirmed"] == n
    assert evidence["processed_unique"] == n and evidence["acked"] == n
    for diff_key in (
        "sent_not_confirmed",
        "confirmed_not_delivered",
        "delivered_not_processed",
        "processed_not_acked",
    ):
        assert result[diff_key] == [], f'{diff_key} 非空：{result[diff_key][:5]}'

    # ⑥ 指标 + 断言（avg_delivery_latency_s=积压证据，无 fault → recovery_time_s 无）
    metrics = compute_metrics(result, events=events)
    verdict = evaluate_assertions(metrics, resolve_assertions(params))

    # ⑦ results.json（键集=冻结 result schema：counter 六计数+metrics+verdict/details；
    # 无 faults 键——同场景①；积压观察面见 print，不入 summary——评审 C-1）
    Path("results.json").write_text(
        json.dumps({
            "summary": {
                **{k: result[k] for k in (
                    "sent", "confirmed", "delivered", "processed_unique", "acked", "dup_business",
                )},
                **metrics,
                "verdict": verdict["verdict"],
                "details": verdict["details"],
            },
            "reconciliation": {k: result[k] for k in (
                "dup_business_ids", "sent_not_confirmed", "confirmed_not_delivered",
                "delivered_not_processed", "processed_not_acked", "total_events",
            )},
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    assert verdict["verdict"] == "PASS", f"verdict details: {verdict['details']}"


def resolve_assertions(params: dict) -> list[dict]:
    """断言集解析：缺省 → 场景默认集（dup=0 无容忍）；显式空列表保留（同场景①② 语义）。"""
    assertions = params.get("assertions")
    return list(DEFAULT_SCENARIO_ASSERTIONS) if assertions is None else assertions
