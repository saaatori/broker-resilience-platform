// faultaudit_test.go fault_injection 落库单测（M3 第 53 天，协议 v1.1 §2.5.2 / 表 21）。
package task

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/saaatori/broker-resilience-platform/backend/internal/model"
)

func auditExec(started time.Time) *model.TestExecution {
	return &model.TestExecution{
		ID: 1, TaskID: 7, ExecutionID: "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0",
		Attempt: 1, Status: "DONE", AgentID: 9, StartedAt: &started,
	}
}

func auditTask(snapshot string) *model.TestTask {
	return &model.TestTask{ID: 7, ScenarioID: 1, ParamsSnapshot: snapshot, Status: string(StateRunning)}
}

const wireFaults = `[
  {"strategy":"consumer_kill","target":"brp_7_consumer",
   "injected_at":"2026-12-04T10:00:10.500+00:00",
   "recovered_at":"2026-12-04T10:00:25.100+00:00",
   "verified_at":"2026-12-04T10:00:33.400+00:00",
   "status":"recovered","recovery_status":"ok","error":null}
]`

func mustTime(t *testing.T, s string) time.Time {
	t.Helper()
	ts, err := time.Parse(time.RFC3339, s)
	if err != nil {
		t.Fatal(err)
	}
	return ts
}

// planned 推算（锚点=StartedAt）与 wire→表列映射。
func TestBuildFaultRowsPlannedAndMapping(t *testing.T) {
	started := mustTime(t, "2026-12-04T10:00:00Z")
	task := auditTask(`{"fault":{"strategy":"consumer_kill","inject_at_s":5,"duration_s":10}}`)

	rows, metric, hasMetric, err := buildFaultAudit(auditExec(started), task, json.RawMessage(wireFaults))
	if err != nil {
		t.Fatalf("buildFaultAudit: %v", err)
	}
	if len(rows) != 1 {
		t.Fatalf("期望 1 行，得到 %d", len(rows))
	}
	row := rows[0]
	if !row.PlannedStartAt.Equal(started.Add(5 * time.Second)) {
		t.Fatalf("planned_start=%v，期望 %v", row.PlannedStartAt, started.Add(5*time.Second))
	}
	if !row.PlannedEndAt.Equal(started.Add(15 * time.Second)) {
		t.Fatalf("planned_end=%v，期望 %v", row.PlannedEndAt, started.Add(15*time.Second))
	}
	if row.Strategy != "consumer_kill" || row.Target != "brp_7_consumer" {
		t.Fatalf("strategy/target 映射错误：%s/%s", row.Strategy, row.Target)
	}
	if !row.ActualStartAt.Equal(mustTime(t, "2026-12-04T10:00:10.500+00:00")) {
		t.Fatalf("actual_start 映射错误：%v", row.ActualStartAt)
	}
	if !row.ActualEndAt.Equal(mustTime(t, "2026-12-04T10:00:25.100+00:00")) {
		t.Fatalf("actual_end 映射错误：%v", row.ActualEndAt)
	}
	if row.Status != "recovered" || row.RecoveryStatus == nil || *row.RecoveryStatus != "ok" {
		t.Fatalf("status/recovery_status 映射错误：%s/%v", row.Status, row.RecoveryStatus)
	}
	if row.Error != nil {
		t.Fatalf("error 应为 NULL：%v", *row.Error)
	}

	// 指标：verified_at − recovered_at = 33.4 − 25.1 = 8.3s
	if !hasMetric || metric < 8.29 || metric > 8.31 {
		t.Fatalf("故障恢复时间指标=%v hasMetric=%v，期望 ≈8.3s", metric, hasMetric)
	}
}

// null 映射：failed 行三时间全 NULL、recovery_status NULL 保持。
func TestBuildFaultRowsNullMapping(t *testing.T) {
	started := mustTime(t, "2026-12-04T10:00:00Z")
	task := auditTask(`{"fault":{"strategy":"network_fault","inject_at_s":0,"duration_s":0}}`)
	faults := json.RawMessage(`[
  {"strategy":"network_fault","target":"up","injected_at":null,"recovered_at":null,
   "verified_at":null,"status":"failed","recovery_status":null,"error":"toxiproxy 409"},
  {"strategy":"consumer_pause","target":"brp_7_consumer",
   "injected_at":"2026-12-04T10:00:12Z","recovered_at":null,"verified_at":null,
   "status":"injected","recovery_status":null,"error":null}
]`)

	rows, _, hasMetric, err := buildFaultAudit(auditExec(started), task, faults)
	if err != nil {
		t.Fatalf("buildFaultAudit: %v", err)
	}
	if len(rows) != 2 {
		t.Fatalf("期望 2 行，得到 %d", len(rows))
	}
	if rows[0].ActualStartAt != nil || rows[0].ActualEndAt != nil || rows[0].RecoveryStatus != nil {
		t.Fatalf("failed 行 null 映射错误：%+v", rows[0])
	}
	if rows[0].Error == nil || *rows[0].Error != "toxiproxy 409" {
		t.Fatalf("failed 行 error 映射错误：%v", rows[0].Error)
	}
	if rows[1].ActualStartAt == nil || rows[1].ActualEndAt != nil {
		t.Fatalf("injected 行 null 映射错误：%+v", rows[1])
	}
	if hasMetric {
		t.Fatal("无完整 (recovered, verified) 时间对不应产出指标")
	}
}

// 多故障：指标取 verified_at 最晚的行。
func TestBuildFaultRowsMetricPicksLatestVerified(t *testing.T) {
	started := mustTime(t, "2026-12-04T10:00:00Z")
	task := auditTask(`{"fault":{"strategy":"consumer_kill","inject_at_s":0,"duration_s":0}}`)
	faults := json.RawMessage(`[
  {"strategy":"consumer_kill","target":"c1","injected_at":"2026-12-04T10:00:05Z",
   "recovered_at":"2026-12-04T10:00:10Z","verified_at":"2026-12-04T10:00:14Z",
   "status":"recovered","recovery_status":"ok","error":null},
  {"strategy":"consumer_pause","target":"c2","injected_at":"2026-12-04T10:00:20Z",
   "recovered_at":"2026-12-04T10:00:40Z","verified_at":"2026-12-04T10:00:55Z",
   "status":"recovered","recovery_status":"ok","error":null}
]`)

	_, metric, hasMetric, err := buildFaultAudit(auditExec(started), task, faults)
	if err != nil || !hasMetric {
		t.Fatalf("buildFaultAudit: %v hasMetric=%v", err, hasMetric)
	}
	if metric != 15.0 { // 55 − 40（最晚 verified 的行）
		t.Fatalf("指标=%v，期望 15.0（verified 最晚行）", metric)
	}
}

// 快照与结果不一致：任务无 fault 键而结果带 faults → 400。
func TestBuildFaultRowsRejectsSnapshotMismatch(t *testing.T) {
	started := mustTime(t, "2026-12-04T10:00:00Z")
	task := auditTask(`{"message_count":50}`) // 无 fault 键

	_, _, _, err := buildFaultAudit(auditExec(started), task, json.RawMessage(wireFaults))
	if err == nil || !strings.Contains(err.Error(), "快照") {
		t.Fatalf("快照无 fault 而结果带 faults 应拒收：%v", err)
	}
}

// 无 faults / 空 faults：零行、无指标、无错误。
func TestBuildFaultRowsEmpty(t *testing.T) {
	started := mustTime(t, "2026-12-04T10:00:00Z")
	task := auditTask(`{"fault":{"strategy":"consumer_kill","inject_at_s":1,"duration_s":1}}`)

	rows, _, hasMetric, err := buildFaultAudit(auditExec(started), task, nil)
	if err != nil || len(rows) != 0 || hasMetric {
		t.Fatalf("nil faults：%v %d %v", err, len(rows), hasMetric)
	}
	rows, _, hasMetric, err = buildFaultAudit(auditExec(started), task, json.RawMessage(`[]`))
	if err != nil || len(rows) != 0 || hasMetric {
		t.Fatalf("空 faults：%v %d %v", err, len(rows), hasMetric)
	}
}

// Result 全链路（fake repo）：行入 repo、指标并入 summary 图、单位 s。
func TestResultPersistsFaultRowsAndMetric(t *testing.T) {
	repo := newFakeTaskRepo()
	gate := &fakeEventGate{seen: map[string]bool{}, cancelSet: map[string]bool{}, removedCancel: map[string]bool{}}
	started := mustTime(t, "2026-12-04T10:00:00Z")
	repo.tasks = append(repo.tasks, &model.TestTask{
		ID: 7, ScenarioID: 1, Status: string(StateRunning),
		ParamsSnapshot: `{"fault":{"strategy":"consumer_kill","inject_at_s":5,"duration_s":10}}`,
	})
	repo.execRows = []model.TestExecution{{
		ID: 1, TaskID: 7, ExecutionID: "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0",
		Attempt: 1, Status: "DONE", AgentID: 9, StartedAt: &started,
	}}
	agent := &model.AgentInstance{ID: 9, AgentID: "audit-agent", Status: "online"}
	svc := NewService(repo, ServiceDeps{Result: newTestResultValidator(t), Gate: gate, Hub: NewHub()})

	raw := []byte(`{"attempt":1,"status":"COMPLETED","faults":` + wireFaults + `,
"summary":{"sent":10,"confirmed":10,"delivered":10,"processed_unique":10,"acked":10,"dup_business":0,
"processed_rate":1.0,"dup_rate":0.0,"loss_rate":0.0,"avg_delivery_latency_s":3.2,"recovery_time_s":14.6,
"verdict":"PASS","details":[]},
"reconciliation":{"dup_business_ids":[],"sent_not_confirmed":[],"confirmed_not_delivered":[],
"delivered_not_processed":[],"processed_not_acked":[],"total_events":50},"artifacts":[]}`)

	if err := svc.Result(agent, "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0", raw); err != nil {
		t.Fatalf("Result: %v", err)
	}

	if len(repo.faultRows) != 1 {
		t.Fatalf("fault_injection 应落 1 行，得到 %d", len(repo.faultRows))
	}
	if repo.faultRows[0].ExecutionID != "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0" {
		t.Fatalf("行归属错误：%s", repo.faultRows[0].ExecutionID)
	}

	var found bool
	for _, row := range repo.summaryRows {
		if row.MetricKey == "fault_recovery_time_s" {
			found = true
			if row.Unit != "s" {
				t.Fatalf("指标单位=%s，期望 s", row.Unit)
			}
			if row.Value < 8.29 || row.Value > 8.31 {
				t.Fatalf("指标值=%v，期望 ≈8.3", row.Value)
			}
		}
	}
	if !found {
		t.Fatal("summary 缺 fault_recovery_time_s 行")
	}
}

// 重放被 first-wins 拦截：零新增行。
func TestResultReplayAddsNoFaultRows(t *testing.T) {
	repo := newFakeTaskRepo()
	gate := &fakeEventGate{seen: map[string]bool{}, cancelSet: map[string]bool{}, removedCancel: map[string]bool{}}
	started := mustTime(t, "2026-12-04T10:00:00Z")
	repo.tasks = append(repo.tasks, &model.TestTask{
		ID: 7, ScenarioID: 1, Status: string(StateRunning),
		ParamsSnapshot: `{"fault":{"strategy":"consumer_kill","inject_at_s":5,"duration_s":10}}`,
	})
	repo.execRows = []model.TestExecution{{
		ID: 1, TaskID: 7, ExecutionID: "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0",
		Attempt: 1, Status: "DONE", AgentID: 9, StartedAt: &started,
	}}
	agent := &model.AgentInstance{ID: 9, AgentID: "audit-agent", Status: "online"}
	svc := NewService(repo, ServiceDeps{Result: newTestResultValidator(t), Gate: gate, Hub: NewHub()})
	eid := "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
	raw := []byte(`{"attempt":1,"status":"COMPLETED","faults":` + wireFaults + `,
"summary":{"sent":10,"confirmed":10,"delivered":10,"processed_unique":10,"acked":10,"dup_business":0,
"processed_rate":1.0,"dup_rate":0.0,"loss_rate":0.0,"avg_delivery_latency_s":3.2,"recovery_time_s":null,
"verdict":"PASS","details":[]},
"reconciliation":{"dup_business_ids":[],"sent_not_confirmed":[],"confirmed_not_delivered":[],
"delivered_not_processed":[],"processed_not_acked":[],"total_events":50},"artifacts":[]}`)

	if err := svc.Result(agent, eid, raw); err != nil {
		t.Fatalf("Result 首落: %v", err)
	}
	if err := svc.Result(agent, eid, raw); err != nil {
		t.Fatalf("Result 重放: %v", err)
	}
	if len(repo.faultRows) != 1 {
		t.Fatalf("重放后应仍为 1 行，得到 %d", len(repo.faultRows))
	}
}

// StartedAt 锚点缺失 → 拒收（day53 契约；正常 claim 必写锚点）。
func TestBuildFaultRowsRejectsMissingStartedAt(t *testing.T) {
	task := auditTask(`{"fault":{"strategy":"consumer_kill","inject_at_s":1,"duration_s":1}}`)
	exec := auditExec(mustTime(t, "2026-12-04T10:00:00Z"))
	exec.StartedAt = nil

	_, _, _, err := buildFaultAudit(exec, task, json.RawMessage(wireFaults))
	if err == nil || !strings.Contains(err.Error(), "StartedAt") {
		t.Fatalf("缺锚点应拒收：%v", err)
	}
}

// I1 回归钉子：确定性拒收发生在任何持久化之前——坏 faults 不落 test_result 行。
func TestResultRejectsBadFaultsBeforePersisting(t *testing.T) {
	repo := newFakeTaskRepo()
	gate := &fakeEventGate{seen: map[string]bool{}, cancelSet: map[string]bool{}, removedCancel: map[string]bool{}}
	started := mustTime(t, "2026-12-04T10:00:00Z")
	repo.tasks = append(repo.tasks, &model.TestTask{
		ID: 7, ScenarioID: 1, Status: string(StateRunning),
		ParamsSnapshot: `{"message_count":100}`, // 无 fault 键 → 与结果不一致
	})
	repo.execRows = []model.TestExecution{{
		ID: 1, TaskID: 7, ExecutionID: "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0",
		Attempt: 1, Status: "DONE", AgentID: 9, StartedAt: &started,
	}}
	agent := &model.AgentInstance{ID: 9, AgentID: "audit-agent", Status: "online"}
	svc := NewService(repo, ServiceDeps{Result: newTestResultValidator(t), Gate: gate, Hub: NewHub()})

	raw := []byte(`{"attempt":1,"status":"COMPLETED","faults":` + wireFaults + `,
"summary":{"sent":10,"confirmed":10,"delivered":10,"processed_unique":10,"acked":10,"dup_business":0,
"processed_rate":1.0,"dup_rate":0.0,"loss_rate":0.0,"avg_delivery_latency_s":3.2,"recovery_time_s":null,
"verdict":"PASS","details":[]},
"reconciliation":{"dup_business_ids":[],"sent_not_confirmed":[],"confirmed_not_delivered":[],
"delivered_not_processed":[],"processed_not_acked":[],"total_events":50},"artifacts":[]}`)

	err := svc.Result(agent, "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0", raw)
	if err == nil {
		t.Fatal("快照无 fault 而结果带 faults 应 400 拒收")
	}
	if len(repo.resultRows) != 0 {
		t.Fatalf("拒收不得先落 test_result（I1）：%d 行", len(repo.resultRows))
	}
}

// fault 行写失败 → 500（已记档的中途窗口：result 已落、fault 缺失）。
func TestResultFaultRowsWriteFailureIsError(t *testing.T) {
	repo := newFakeTaskRepo()
	gate := &fakeEventGate{seen: map[string]bool{}, cancelSet: map[string]bool{}, removedCancel: map[string]bool{}}
	started := mustTime(t, "2026-12-04T10:00:00Z")
	repo.tasks = append(repo.tasks, &model.TestTask{
		ID: 7, ScenarioID: 1, Status: string(StateRunning),
		ParamsSnapshot: `{"fault":{"strategy":"consumer_kill","inject_at_s":5,"duration_s":10}}`,
	})
	repo.execRows = []model.TestExecution{{
		ID: 1, TaskID: 7, ExecutionID: "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0",
		Attempt: 1, Status: "DONE", AgentID: 9, StartedAt: &started,
	}}
	agent := &model.AgentInstance{ID: 9, AgentID: "audit-agent", Status: "online"}
	svc := NewService(repo, ServiceDeps{Result: newTestResultValidator(t), Gate: gate, Hub: NewHub()})
	repo.faultRowsErr = errors.New("db down")

	raw := []byte(`{"attempt":1,"status":"COMPLETED","faults":` + wireFaults + `,
"summary":{"sent":10,"confirmed":10,"delivered":10,"processed_unique":10,"acked":10,"dup_business":0,
"processed_rate":1.0,"dup_rate":0.0,"loss_rate":0.0,"avg_delivery_latency_s":3.2,"recovery_time_s":null,
"verdict":"PASS","details":[]},
"reconciliation":{"dup_business_ids":[],"sent_not_confirmed":[],"confirmed_not_delivered":[],
"delivered_not_processed":[],"processed_not_acked":[],"total_events":50},"artifacts":[]}`)

	err := svc.Result(agent, "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0", raw)
	if err == nil || !strings.Contains(err.Error(), "save fault injections") {
		t.Fatalf("写失败应上抛 500 语义：%v", err)
	}
}
