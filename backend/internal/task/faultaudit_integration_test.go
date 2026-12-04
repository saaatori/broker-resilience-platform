package task

import (
	"testing"
	"time"

	"github.com/google/uuid"

	"github.com/saaatori/broker-resilience-platform/backend/internal/model"
)

// TestIntegrationFaultAuditFlow 集成（day53）：真库全链路——建任务（快照带 fault）→ claim
// （写 StartedAt 锚点）→ 回传带 faults 的结果 → fault_injection 行与 wire 时间线一致 +
// test_metric_summary 落 fault_recovery_time_s；重放零新增。
func TestIntegrationFaultAuditFlow(t *testing.T) {
	db := openIntegrationDB(t)
	repo := NewRepository(db)
	gate := openTestEventGate(t)
	svc := NewService(repo, ServiceDeps{Result: newTestResultValidator(t), Gate: gate, Hub: NewHub()})

	agent := &model.AgentInstance{AgentID: uuid.NewString(), Hostname: "fault-audit-it",
		Version: "0.0.1", TokenHash: "fault-audit-it", Status: "online"}
	if err := db.Create(agent).Error; err != nil {
		t.Fatalf("造 agent: %v", err)
	}
	sc := &model.TestScenario{Key: "fault_it_" + uuid.NewString()[:8], Name: "FI",
		DefaultParams: `{"message_count":1}`, Enabled: true}
	if err := db.Create(sc).Error; err != nil {
		t.Fatalf("造 scenario: %v", err)
	}
	task := &model.TestTask{ScenarioID: sc.ID, InstanceID: 1, CreatedBy: 1,
		ParamsSnapshot: `{"message_count":100,"fault":{"strategy":"consumer_kill","inject_at_s":5,"duration_s":10}}`,
		Status:         string(StatePending)}
	if err := db.Create(task).Error; err != nil {
		t.Fatalf("造 task: %v", err)
	}

	_, exec, _, err := repo.ClaimNextTask(agent.ID)
	if err != nil {
		t.Fatalf("claim: %v", err)
	}
	if exec.StartedAt == nil {
		t.Fatal("claim 应写 StartedAt 锚点")
	}
	eid := exec.ExecutionID

	injected := "2026-12-04T10:00:10.500+00:00"
	recovered := "2026-12-04T10:00:25.100+00:00"
	verified := "2026-12-04T10:00:33.400+00:00"
	raw := []byte(`{"attempt":1,"status":"COMPLETED",
"faults":[{"strategy":"consumer_kill","target":"brp_42_consumer",
 "injected_at":"` + injected + `","recovered_at":"` + recovered + `","verified_at":"` + verified + `",
 "status":"recovered","recovery_status":"ok","error":null}],
"summary":{"sent":10,"confirmed":10,"delivered":10,"processed_unique":10,"acked":10,"dup_business":0,
 "processed_rate":1.0,"dup_rate":0.0,"loss_rate":0.0,"avg_delivery_latency_s":3.2,"recovery_time_s":14.6,
 "verdict":"PASS","details":[]},
"reconciliation":{"dup_business_ids":[],"sent_not_confirmed":[],"confirmed_not_delivered":[],
 "delivered_not_processed":[],"processed_not_acked":[],"total_events":50},"artifacts":[]}`)

	if err := svc.Result(agent, eid, raw); err != nil {
		t.Fatalf("Result: %v", err)
	}

	var rows []model.FaultInjection
	if err := db.Where("execution_id = ?", eid).Find(&rows).Error; err != nil {
		t.Fatalf("查 fault_injection: %v", err)
	}
	if len(rows) != 1 {
		t.Fatalf("期望 1 行，得到 %d", len(rows))
	}
	row := rows[0]

	wantStart, _ := time.Parse(time.RFC3339, injected)
	wantEnd, _ := time.Parse(time.RFC3339, recovered)
	if row.ActualStartAt == nil || !row.ActualStartAt.Equal(wantStart) {
		t.Fatalf("actual_start 与时间线不一致：%v", row.ActualStartAt)
	}
	if row.ActualEndAt == nil || !row.ActualEndAt.Equal(wantEnd) {
		t.Fatalf("actual_end 与时间线不一致：%v", row.ActualEndAt)
	}
	plannedStart := exec.StartedAt.Add(5 * time.Second).Round(0) // Round(0) 剥单调读数（DB 往返后无 m= 标记）
	plannedEnd := exec.StartedAt.Add(15 * time.Second).Round(0)
	// PG timestamptz 微秒精度 vs Go 纳秒：毫秒级容差比较
	if row.PlannedStartAt.Sub(plannedStart).Abs() > time.Millisecond ||
		row.PlannedEndAt.Sub(plannedEnd).Abs() > time.Millisecond {
		t.Fatalf("planned 推算不一致：%v~%v（期望 %v~%v）",
			row.PlannedStartAt, row.PlannedEndAt, plannedStart, plannedEnd)
	}
	if row.Status != "recovered" || row.RecoveryStatus == nil || *row.RecoveryStatus != "ok" {
		t.Fatalf("status 映射不一致：%s/%v", row.Status, row.RecoveryStatus)
	}

	var summary model.TestMetricSummary
	if err := db.Where("execution_id = ? AND metric_key = ?", eid, "fault_recovery_time_s").
		First(&summary).Error; err != nil {
		t.Fatalf("查 fault_recovery_time_s: %v", err)
	}
	if summary.Unit != "s" || summary.Value < 8.29 || summary.Value > 8.31 {
		t.Fatalf("指标=%v%s，期望 ≈8.3s", summary.Value, summary.Unit)
	}

	// 重放零新增（first-wins）
	if err := svc.Result(agent, eid, raw); err != nil {
		t.Fatalf("Result 重放: %v", err)
	}
	var count int64
	if err := db.Model(&model.FaultInjection{}).Where("execution_id = ?", eid).Count(&count).Error; err != nil {
		t.Fatalf("count fault rows: %v", err)
	}
	if count != 1 {
		t.Fatalf("重放后应仍 1 行，得到 %d", count)
	}
}
