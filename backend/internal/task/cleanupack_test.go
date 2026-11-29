// cleanupack_test.go cleanup-ack 端点单测（M2 第 43 天，协议 §2.6 / §4 表行 7）。
package task

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"gorm.io/gorm"

	"github.com/saaatori/broker-resilience-platform/backend/internal/model"
)

type ackFixture struct {
	repo  *fakeTaskRepo
	queue *fakeCleanupQueue
	svc   *Service
}

func newAckFixture(t *testing.T) *ackFixture {
	t.Helper()
	repo := newFakeTaskRepo()
	queue := &fakeCleanupQueue{}
	svc := NewService(repo, ServiceDeps{Hub: NewHub(), CleanupQueue: queue})
	return &ackFixture{repo: repo, queue: queue, svc: svc}
}

func (f *ackFixture) task(t *testing.T, id int64, status TaskState) *model.TestTask {
	t.Helper()
	row := &model.TestTask{ID: id, Status: string(status), ScenarioID: 1, CreatedBy: 1}
	f.repo.tasks = append(f.repo.tasks, row)
	return row
}

func (f *ackFixture) execution(t *testing.T, taskID int64, eid string) *model.AgentInstance {
	t.Helper()
	agent := &model.AgentInstance{ID: 9, AgentID: "ack-agent", Hostname: "ack", TokenHash: "ack"}
	f.repo.agents["ack-agent"] = agent
	f.repo.execRows = append(f.repo.execRows, model.TestExecution{
		TaskID: taskID, ExecutionID: eid, Attempt: 1, Status: "ABORTED", AgentID: 9,
	})
	return agent
}

// ---------- Service.CleanupAck 分派 ----------

func TestCleanupAckCancellingTransitionsToCancelled(t *testing.T) {
	f := newAckFixture(t)
	f.task(t, 1, StateCancelling)
	agent := f.execution(t, 1, "eid-ack1")

	hub := NewHub()
	f.svc.deps.Hub = hub
	ch, cancel := hub.Subscribe(1)
	defer cancel()
	var statuses []string
	done := make(chan []string, 1)
	go func() {
		for ev := range ch {
			if m, ok := ev.Data.(map[string]any); ok {
				if s, ok := m["status"].(string); ok {
					statuses = append(statuses, s)
				}
			}
		}
		done <- statuses
	}()

	if err := f.svc.CleanupAck(agent, "eid-ack1", true, nil); err != nil {
		t.Fatalf("CleanupAck: %v", err)
	}
	cancel()
	got := <-done

	if f.repo.tasks[0].Status != string(StateCancelled) {
		t.Fatalf("CANCELLING+ack 后 = %q, want CANCELLED", f.repo.tasks[0].Status)
	}
	if len(got) != 1 || got[0] != "CANCELLED" {
		t.Fatalf("SSE 终态广播 = %v, want [CANCELLED]", got)
	}
	if len(f.queue.removed) != 1 || f.queue.removed[0] != "eid-ack1" {
		t.Fatalf("cleaned=true 应出队: %v", f.queue.removed)
	}
}

func TestCleanupAckNonCancellingRecordsWithoutTransition(t *testing.T) {
	for _, status := range []TaskState{StatePending, StateDispatched, StateRunning, StateCompleted, StateCancelled} {
		f := newAckFixture(t)
		f.task(t, 2, status)
		agent := f.execution(t, 2, "eid-ack2")

		if err := f.svc.CleanupAck(agent, "eid-ack2", true, nil); err != nil {
			t.Fatalf("%s 态 ack 应 200 记录: %v", status, err)
		}
		if f.repo.tasks[0].Status != string(status) {
			t.Fatalf("%s 态被意外改为 %q", status, f.repo.tasks[0].Status)
		}
	}
}

func TestCleanupAckOwnershipNotFound(t *testing.T) {
	f := newAckFixture(t)
	f.task(t, 3, StateCancelling)
	agent := f.execution(t, 3, "eid-other") // 属于本 agent 但 eid 不存在

	if err := f.svc.CleanupAck(agent, "eid-missing", true, nil); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatalf("应 404, got %v", err)
	}
}

func TestCleanupAckForeignExecutionNotFound(t *testing.T) {
	// §3 v1.0.5：他人名下的执行视同不存在——ack 他人执行 → 404（评审 I-2：归属两路都要钉）
	f := newAckFixture(t)
	f.task(t, 8, StateCancelling)
	owner := f.execution(t, 8, "eid-owned") // 属于 ack-agent

	stranger := &model.AgentInstance{ID: 99, AgentID: "stranger-agent", Hostname: "stranger", TokenHash: "s"}
	f.repo.agents["stranger-agent"] = stranger

	if err := f.svc.CleanupAck(stranger, "eid-owned", true, nil); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatalf("陌生人 ack 应 404, got %v", err)
	}
	_ = owner
}

func TestCleanupAckLeftoversEnqueued(t *testing.T) {
	f := newAckFixture(t)
	f.task(t, 4, StateRunning)
	agent := f.execution(t, 4, "eid-lo")

	if err := f.svc.CleanupAck(agent, "eid-lo", false, []string{"brp_4_*"}); err != nil {
		t.Fatalf("CleanupAck: %v", err)
	}

	if len(f.queue.enqueued) != 1 || f.queue.enqueued[0] != "eid-lo" {
		t.Fatalf("leftovers 应入队: %v", f.queue.enqueued)
	}
	if len(f.queue.removed) != 0 {
		t.Fatalf("有残留不得出队: %v", f.queue.removed)
	}
}

func TestCleanupAckCleanedTrueWithLeftoversStillEnqueues(t *testing.T) {
	// 矛盾态（cleaned=true 却带 leftovers）：按有残留处理——宁入队勿漏
	f := newAckFixture(t)
	f.task(t, 5, StateRunning)
	agent := f.execution(t, 5, "eid-contradict")

	if err := f.svc.CleanupAck(agent, "eid-contradict", true, []string{"brp_5_proxy"}); err != nil {
		t.Fatalf("CleanupAck: %v", err)
	}

	if len(f.queue.enqueued) != 1 {
		t.Fatalf("矛盾态应入队: %v", f.queue.enqueued)
	}
}

func TestCleanupAckQueueFailureDoesNotBlock(t *testing.T) {
	f := newAckFixture(t)
	f.task(t, 6, StateCancelling)
	agent := f.execution(t, 6, "eid-qfail")
	f.queue.failErr = errors.New("redis down")

	if err := f.svc.CleanupAck(agent, "eid-qfail", true, nil); err != nil {
		t.Fatalf("队列故障不应阻断（状态收口优先）: %v", err)
	}
	if f.repo.tasks[0].Status != string(StateCancelled) {
		t.Fatalf("转移应已发生: %q", f.repo.tasks[0].Status)
	}
}

// ---------- handler ----------

func TestCleanupAckHandlerShapes(t *testing.T) {
	gin.SetMode(gin.TestMode)

	post := func(f *ackFixture, body string) *httptest.ResponseRecorder {
		w := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(w)
		c.Params = gin.Params{{Key: "eid", Value: "eid-h1"}}
		c.Request = httptest.NewRequest(http.MethodPost, "/executions/eid-h1/cleanup-ack", strings.NewReader(body))
		c.Set(AgentRowKey, f.repo.agents["ack-agent"]) // 鉴权层 401 先于 400——身份必须注入
		NewHandler(f.svc).cleanupAck(c)
		return w
	}

	t.Run("坏体 400", func(t *testing.T) {
		f := newAckFixture(t)
		f.execution(t, 7, "eid-h1")
		w := post(f, `{"cleaned": "yes"}`)
		if w.Code != http.StatusBadRequest {
			t.Fatalf("code = %d, want 400", w.Code)
		}
	})

	t.Run("leftovers 超限 400", func(t *testing.T) {
		f := newAckFixture(t)
		f.execution(t, 7, "eid-h1")
		w := post(f, `{"cleaned": false, "leftovers": [`+bigLeftovers(65)+`]}`)
		if w.Code != http.StatusBadRequest {
			t.Fatalf("code = %d, want 400", w.Code)
		}
	})

	t.Run("leftover 单条超长 400", func(t *testing.T) {
		f := newAckFixture(t)
		f.execution(t, 7, "eid-h1")
		w := post(f, `{"cleaned": false, "leftovers": ["`+strings.Repeat("x", 256)+`"]}`)
		if w.Code != http.StatusBadRequest {
			t.Fatalf("code = %d, want 400", w.Code)
		}
	})

	t.Run("正常 200 空 JSON 体", func(t *testing.T) {
		f := newAckFixture(t)
		f.task(t, 7, StateRunning)
		f.execution(t, 7, "eid-h1")
		w := post(f, `{"cleaned": true}`)
		if w.Code != http.StatusOK {
			t.Fatalf("code = %d, want 200（body=%s）", w.Code, w.Body.String())
		}
	})
}

func bigLeftovers(n int) string {
	items := make([]string, n)
	for i := range items {
		items[i] = `"x"`
	}
	return strings.Join(items, ",")
}
