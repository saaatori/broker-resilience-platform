package task

import (
	"context"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"

	"github.com/saaatori/broker-resilience-platform/backend/internal/model"
)

// TestIntegrationCleanupAckFlow 集成（day43）：CANCELLING+ack→CANCELLED（决策表行 7 正规路径
// 首次真库验证）；leftovers → 队列真条目；cleaned 确认 → LREM 出队；非取消态记录不改态。
func TestIntegrationCleanupAckFlow(t *testing.T) {
	db := openIntegrationDB(t)
	gate := openTestEventGate(t)
	repo := NewRepository(db)
	rdb := openTestRedis(t)
	queue := NewRedisCleanupQueue(rdb)
	svc := NewService(repo, ServiceDeps{Gate: gate, Hub: NewHub(), CleanupQueue: queue})

	agent := &model.AgentInstance{AgentID: uuid.NewString(), Hostname: "ack-it", Version: "0.0.1",
		TokenHash: "ack-it", Status: "online"}
	if err := db.Create(agent).Error; err != nil {
		t.Fatalf("造 agent: %v", err)
	}
	sc := &model.TestScenario{Key: "ack_it_" + uuid.NewString()[:8], Name: "AI",
		DefaultParams: `{"message_count":1}`, Enabled: true}
	if err := db.Create(sc).Error; err != nil {
		t.Fatalf("造 scenario: %v", err)
	}
	row := &model.TestTask{ScenarioID: sc.ID, InstanceID: 1, CreatedBy: 1,
		ParamsSnapshot: `{"message_count":1}`, Status: string(StatePending)}
	if err := db.Create(row).Error; err != nil {
		t.Fatalf("造 task: %v", err)
	}
	if _, _, _, err := repo.ClaimNextTask(agent.ID); err != nil {
		t.Fatalf("claim: %v", err)
	}
	db.Model(&model.TestTask{}).Where("id = ?", row.ID).Update("status", string(StateCancelling))
	var exec model.TestExecution
	db.Where("task_id = ?", row.ID).First(&exec)
	eid := exec.ExecutionID

	// ① leftovers 上报路径：非取消态……不，当前已 CANCELLING——先测 leftovers 分支再 cleaned？
	// 时序：先发 cleaned=false + leftovers（任务此时 CANCELLING——ack 会直接转 CANCELLED！）
	// 为分离两个断言面：第一发走 leftovers（CANCELLING → CANCELLED + 入队），第二发 cleaned=true（终态记录 + 出队）。
	if err := svc.CleanupAck(agent, eid, false, []string{"brp_it_proxy"}); err != nil {
		t.Fatalf("ack(leftovers): %v", err)
	}
	var after model.TestTask
	db.First(&after, row.ID)
	if after.Status != string(StateCancelled) {
		t.Fatalf("CANCELLING+ack 后 = %q, want CANCELLED（行 7 正规路径）", after.Status)
	}
	qlen := queueLen(t, rdb, eid)
	if qlen == 0 {
		t.Fatal("leftovers 上报应入队（真 Redis）")
	}

	// ② cleaned 确认 → 出队（终态 ack 记录不改态 + LREM）
	if err := svc.CleanupAck(agent, eid, true, nil); err != nil {
		t.Fatalf("ack(cleaned): %v", err)
	}
	db.First(&after, row.ID)
	if after.Status != string(StateCancelled) {
		t.Fatalf("终态 ack 不得改态: %q", after.Status)
	}
	if queueLen(t, rdb, eid) != 0 {
		t.Fatal("cleaned=true 应出队（LREM 全部）")
	}

	// ③ 重复入队幂等：两次 leftovers 一次 cleaned 全清
	if err := svc.CleanupAck(agent, eid, false, []string{"x"}); err != nil {
		t.Fatalf("ack(re-enqueue): %v", err)
	}
	if err := svc.CleanupAck(agent, eid, false, nil); err != nil {
		t.Fatalf("ack(re-enqueue2): %v", err)
	}
	if queueLen(t, rdb, eid) != 2 {
		t.Fatalf("重复入队应有 2 条: %d", queueLen(t, rdb, eid))
	}
	if err := svc.CleanupAck(agent, eid, true, nil); err != nil {
		t.Fatalf("ack(final clean): %v", err)
	}
	if queueLen(t, rdb, eid) != 0 {
		t.Fatal("LREM 0 应清全部重复条目")
	}
}

func queueLen(t *testing.T, rdb *redis.Client, eid string) int {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	r := rdb.LRange(ctx, cleanupQueueKey, 0, -1)
	if r.Err() != nil {
		t.Fatalf("LRANGE: %v", r.Err())
	}
	n := 0
	for _, v := range r.Val() {
		if v == eid {
			n++
		}
	}
	return n
}
