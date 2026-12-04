package task

import (
	"testing"

	"github.com/google/uuid"

	"github.com/saaatori/broker-resilience-platform/backend/internal/model"
)

// TestIntegrationCleanupDebtsFlow 集成（day52）：真 PG/Redis 上验证债务对账——
// 归属过滤（本 Agent / 他 Agent / 非 uuid / 无记录）、去重、经 ack 结算出队闭环。
func TestIntegrationCleanupDebtsFlow(t *testing.T) {
	db := openIntegrationDB(t)
	repo := NewRepository(db)
	rdb := openTestRedis(t)
	queue := NewRedisCleanupQueue(rdb)
	svc := NewService(repo, ServiceDeps{Hub: NewHub(), CleanupQueue: queue})

	mine := &model.AgentInstance{AgentID: uuid.NewString(), Hostname: "debt-me",
		Version: "0.0.1", TokenHash: "debt-me", Status: "online"}
	other := &model.AgentInstance{AgentID: uuid.NewString(), Hostname: "debt-other",
		Version: "0.0.1", TokenHash: "debt-other", Status: "online"}
	if err := db.Create(mine).Error; err != nil {
		t.Fatalf("造 mine: %v", err)
	}
	if err := db.Create(other).Error; err != nil {
		t.Fatalf("造 other: %v", err)
	}

	sc := &model.TestScenario{Key: "debt_it_" + uuid.NewString()[:8], Name: "DI",
		DefaultParams: `{"message_count":1}`, Enabled: true}
	if err := db.Create(sc).Error; err != nil {
		t.Fatalf("造 scenario: %v", err)
	}

	newExec := func(agentID int64, status string) string {
		row := &model.TestTask{ScenarioID: sc.ID, InstanceID: 1, CreatedBy: 1,
			ParamsSnapshot: `{"message_count":1}`, Status: status}
		if err := db.Create(row).Error; err != nil {
			t.Fatalf("造 task: %v", err)
		}
		exec := &model.TestExecution{TaskID: row.ID, ExecutionID: uuid.NewString(),
			Attempt: 1, Status: "ABORTED", AgentID: agentID}
		if err := db.Create(exec).Error; err != nil {
			t.Fatalf("造 exec: %v", err)
		}
		return exec.ExecutionID
	}
	eidMine := newExec(mine.ID, string(StateFailed))
	eidOther := newExec(other.ID, string(StateFailed))

	// 入队：本 Agent×2（含重复）、他 Agent、非 uuid、uuid 但无 DB 记录
	for _, e := range []string{eidMine, eidOther, "eid-ghost", uuid.NewString(), eidMine} {
		if err := queue.Enqueue(e); err != nil {
			t.Fatalf("enqueue: %v", err)
		}
	}

	debts, err := svc.CleanupDebts(mine)
	if err != nil {
		t.Fatalf("CleanupDebts: %v", err)
	}
	if len(debts) != 1 || debts[0] != eidMine {
		t.Fatalf("期望仅本 Agent 债务 %s（去重），得到 %v", eidMine, debts)
	}

	// 他 Agent 视角对称
	otherDebts, err := svc.CleanupDebts(other)
	if err != nil {
		t.Fatalf("CleanupDebts(other): %v", err)
	}
	if len(otherDebts) != 1 || otherDebts[0] != eidOther {
		t.Fatalf("他 Agent 应只见自己的债务，得到 %v", otherDebts)
	}

	// 结算闭环：物理已清 → ack(cleaned=true) → 队列无该 eid，他 Agent 条目保留
	if err := svc.CleanupAck(mine, eidMine, true, nil); err != nil {
		t.Fatalf("ack(cleaned): %v", err)
	}
	if queueLen(t, rdb, eidMine) != 0 {
		t.Fatal("结算后本 Agent 债务应出队")
	}
	if queueLen(t, rdb, eidOther) == 0 {
		t.Fatal("他 Agent 债务不得被误出队")
	}
}
