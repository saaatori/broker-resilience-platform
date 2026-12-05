"""场景②消费者宕机恢复（M3 第 54 天，实施规划 §5/§6）：在跑中杀消费者 → 重启 → 恢复验证 → 对账。

编排（与场景①的差异 = 并行在跑 + 故障窗口）：
- producer / consumer① 经 docker exec **后台线程**并行在跑（编排零点=两线程启动后）；
- 到 inject_at_s 用 ConsumerKillStrategy 注入（docker kill，label 白名单）——consumer①
  的 exec 随容器死亡非零返回，**属预期路径不解析不判败**（容器重启只恢复 sleep 入口，
  exec 进程不复活——记档）；
- duration_s 后 recover（docker start）→ 二次 exec consumer 排空积压（stopped=idle）；
- 恢复验证与排空**并发**：day50 判据采样业务队列 Ready 深度（5s 周期、连续 2 点下降
  或一步排空），verified_at 入时间线；
- 对账：producer summary 权威、consumer 侧以 JSONL 为权威（consumer① 无 summary 行）；
  断言不丢（loss=0）、最终处理完成（processed_rate=1）、dup 容忍 1%（kill 瞬间已处理
  未 ACK 的 in-flight 重投属预期——记档）；recovery_time_s=注入→解除经 compute_metrics(fault=)；
- faults 八键时间线经 lab.helpers.faults_timeline 构造写入 results.json（day53 落库源）。

依赖：进程在实验网内且可访 docker（生产=agent 容器；手跑=网内容器挂 repo）。
params 须含 execution_id（白名单定位实验容器；平台运行由 runner 注入，缺失即 fail-fast）。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
import uuid
from pathlib import Path

import pytest

from agent.faults import ConsumerKillStrategy, RunContext, verify_recovery_from_context
from agent.reconcile.counter import count_stages
from agent.reconcile.metrics import compute_metrics, evaluate_assertions
from lab.conftest import PROXY_AMQP_PORT, PROXY_AMQP_PORT_DOWN, amqp_parameters
from lab.helpers.events import EVENT_DELIVERED, PROBE_PREFIX
from lab.helpers.faults_timeline import build_fault_record
from lab.helpers.setup_broker import BUSINESS_QUEUE
from lab.scenarios.normal_delivery.test_flow import parse_summary

DEFAULT_SCENARIO_ASSERTIONS = (
    {"metric": "processed_rate", "op": ">=", "value": 1.0},
    {"metric": "dup_rate", "op": "<=", "value": 0.01},  # kill 瞬间 in-flight 重投容忍（记档）
    {"metric": "loss_rate", "op": "<=", "value": 0.0},
)


def test_consumer_kill_recovery(params, task_id, recorder_url, run_helper, read_jsonl):
    """杀消费者 → 重启 → 积压排空且恢复判据通过 → 不丢消息。"""
    n = params["message_count"]
    rate = params.get("publish_rate", 0)
    fault_cfg = params["fault"]
    inject_at_s = fault_cfg["inject_at_s"]
    duration_s = fault_cfg["duration_s"]
    idle_timeout_s = params.get("idle_timeout_s", 30)
    execution_id = params.get("execution_id")
    if not execution_id:
        pytest.fail("本场景须 params.execution_id（label 白名单定位实验容器；平台运行由 runner 注入）")

    # ⓪ 残留护栏 + ① recorder 存活探针（同场景①）
    residue = [e for e in read_jsonl() if not e["message_id"].startswith(PROBE_PREFIX)]
    if residue:
        pytest.fail(f"检测到上次运行残留 {len(residue)} 行——先 lab_factory down 或换 task_id 再跑")
    probe = {"message_id": f"{PROBE_PREFIX}{uuid.uuid4()}", "event": EVENT_DELIVERED, "ts": "t"}
    req = urllib.request.Request(
        recorder_url, data=json.dumps(probe).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert resp.status == 200

    # ② producer / consumer① 后台线程并行在跑（编排零点）
    producer_box: dict = {}

    def run_producer() -> None:
        code, output = run_helper(
            "producer",
            "--host", f"brp_{task_id}_proxy", "--port", str(PROXY_AMQP_PORT),
            "--count", str(n), "--rate", str(rate),
            "--recorder-url", recorder_url,
        )
        producer_box["code"], producer_box["output"] = code, output

    def run_consumer(box: dict) -> None:
        code, output = run_helper(
            "consumer",
            "--host", f"brp_{task_id}_proxy", "--port", str(PROXY_AMQP_PORT_DOWN),
            "--max-messages", str(n), "--idle-timeout-s", str(idle_timeout_s),
            "--recorder-url", recorder_url,
        )
        box["code"], box["output"] = code, output

    consumer1_box: dict = {}
    producer_t = threading.Thread(target=run_producer, name="producer")
    consumer_t1 = threading.Thread(target=run_consumer, args=(consumer1_box,), name="consumer-1")
    producer_t.start()
    consumer_t1.start()

    # ③ 故障窗口：inject_at_s 杀消费者 → duration_s 重启（day46-49 策略 + 白名单）
    import docker

    docker_client = docker.from_env(timeout=300)
    try:
        strategy = ConsumerKillStrategy()
        plan = strategy.plan({"target": "consumer", "inject_at_s": inject_at_s, "duration_s": duration_s})
        ctx = RunContext(
            task_id=task_id,
            execution_id=execution_id,
            plan=plan,
            docker_client=docker_client,
            extra={"recovery_timeout_s": params.get("recovery_timeout_s", 60)},
        )

        time.sleep(inject_at_s)
        handle = strategy.inject(ctx)  # docker kill：consumer① 的 exec 随容器死亡（预期）

        time.sleep(duration_s)
        recovery = strategy.recover(handle)  # docker start
        assert recovery.recovered, f"恢复失败：{recovery.detail}"

        # ④ 二次 exec 排空积压（容器重启后 exec 进程不复活——须重跑）与恢复验证并发
        consumer2_box: dict = {}
        consumer_t2 = threading.Thread(target=run_consumer, args=(consumer2_box,), name="consumer-2")
        consumer_t2.start()
        verify = verify_recovery_from_context(
            ctx, sample_depth=queue_depth_sampler(task_id), sleep_fn=time.sleep
        )
        assert verify.verified, f"恢复判据未通过（{verify.reason}）：样本={list(verify.samples)}"
        verified_at = verify.verified_at
    finally:
        docker_client.close()

    # ⑤ 会合：producer 全量确认；consumer① 允许非零（被杀）；consumer② 排空后 idle 停
    producer_t.join(timeout=max(60.0, n / max(rate, 1) + 60))
    consumer_t1.join(timeout=10)
    assert not consumer_t1.is_alive(), "consumer① 的 exec 未随容器死亡及时返回"
    consumer_t2.join(timeout=idle_timeout_s + 120)
    assert not producer_t.is_alive() and not consumer_t2.is_alive(), "producer/consumer② 未按时结束"

    assert producer_box["code"] == 0, producer_box["output"][-2000:]
    producer = parse_summary(producer_box["output"], required=("sent", "confirmed", "failed", "recorder_misses"))
    assert producer["sent"] == n and producer["confirmed"] == n and producer["failed"] == 0
    assert producer["recorder_misses"] == 0
    # consumer② 退出码语义（helpers/consumer.py）：acked==max_messages→0，否则 2。
    # 本场景 consumer① 已消费部分，consumer② 以 idle 排空收尾 → rc=2 属预期完成态；
    # 错误路径（异常→2）由 summary 行可解析 + stopped=idle + JSONL 权威计数三重区分。
    assert consumer2_box["code"] in (0, 2), consumer2_box["output"][-2000:]
    consumer2 = parse_summary(
        consumer2_box["output"], required=("delivered", "processed", "acked", "requeued", "stopped")
    )
    assert consumer2["requeued"] == 0 and consumer2["stopped"] == "idle"
    # consumer① 被杀无 summary 行属预期（exec 随容器死亡）——不解析、不判败

    # ⑥ 对账：JSONL 为消费侧权威（consumer① 无 summary）；producer summary 喂权威面
    events = read_jsonl()
    result = count_stages(events, producer_summary=producer)
    assert result["sent"] == n and result["confirmed"] == n
    assert result["processed_unique"] == n, f"消息未全部处理完：{result['processed_unique']}/{n}"
    assert result["acked"] == n, f"消息未全部确认：{result['acked']}/{n}"
    evidence = count_stages(events)
    assert evidence["sent"] == n and evidence["confirmed"] == n  # 证据面锚定（recorder_misses=0 已保证）
    assert evidence["processed_unique"] == n and evidence["acked"] == n
    # 宕机重投：delivered 允许 ≥ n（多余即重投次数）；差集须为空（无真丢失）
    assert result["delivered"] >= n  # 宕机重投使 delivered ≥ n（多余即重投）
    for diff_key in (
        "sent_not_confirmed",
        "confirmed_not_delivered",
        "delivered_not_processed",
        "processed_not_acked",
    ):
        assert result[diff_key] == [], f'{diff_key} 非空：{result[diff_key][:5]}'

    # ⑦ 指标 + 断言（recovery_time_s=注入→解除）
    metrics = compute_metrics(
        result,
        events=events,
        fault={"injected_at": handle.injected_at.isoformat(), "recovered_at": recovery.recovered_at.isoformat()},
    )
    verdict = evaluate_assertions(metrics, resolve_assertions(params))

    # ⑧ 故障时间线（八键）落 results.json —— day53 落库数据源
    fault_record = build_fault_record(
        strategy=plan.strategy,
        target=handle.target,
        injected_at=handle.injected_at,
        recovered_at=recovery.recovered_at,
        verified_at=verified_at,
        recovered=recovery.recovered,
        verified=verify.verified,
    )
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
            "faults": [fault_record],
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    assert verdict["verdict"] == "PASS", f"verdict details: {verdict['details']}"


def queue_depth_sampler(task_id: str):
    """恢复判据采样器：业务队列 Ready 深度（被动声明；每次短连，day22 I-1 口径）。"""

    def sample() -> int:
        import pika

        conn = pika.BlockingConnection(amqp_parameters(f"brp_{task_id}_proxy"))
        try:
            method = conn.channel().queue_declare(BUSINESS_QUEUE, passive=True)
            return method.method.message_count
        finally:
            conn.close()

    return sample


def resolve_assertions(params: dict) -> list[dict]:
    """断言集解析：缺省 → 场景默认集（dup 容忍 1%）；显式空列表保留（同场景① 语义）。"""
    assertions = params.get("assertions")
    return list(DEFAULT_SCENARIO_ASSERTIONS) if assertions is None else assertions
