// cleanupdebt_test.go 清理债务对账端点单测（M3 第 52 天，协议 v1.2 §2.7——第 7 端点）。
package task

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"github.com/saaatori/broker-resilience-platform/backend/internal/model"
)

type debtFixture struct {
	repo  *fakeTaskRepo
	queue *fakeCleanupQueue
	svc   *Service
}

func newDebtFixture(t *testing.T) *debtFixture {
	t.Helper()
	repo := newFakeTaskRepo()
	queue := &fakeCleanupQueue{}
	svc := NewService(repo, ServiceDeps{Hub: NewHub(), CleanupQueue: queue})
	return &debtFixture{repo: repo, queue: queue, svc: svc}
}

func (f *debtFixture) seedAgents(t *testing.T) (*model.AgentInstance, *model.AgentInstance) {
	t.Helper()
	mine := &model.AgentInstance{ID: 9, AgentID: "debt-me", Hostname: "h1", TokenHash: "t1"}
	other := &model.AgentInstance{ID: 8, AgentID: "debt-other", Hostname: "h2", TokenHash: "t2"}
	f.repo.agents["debt-me"] = mine
	f.repo.agents["debt-other"] = other
	return mine, other
}

func mustEnqueue(t *testing.T, q cleanupQueue, eids ...string) {
	t.Helper()
	for _, eid := range eids {
		if err := q.Enqueue(eid); err != nil {
			t.Fatalf("enqueue %s: %v", eid, err)
		}
	}
}

// 归属过滤 + 非 uuid 过滤 + 去重：只返回本 Agent 的合法条目。
func TestCleanupDebtsFiltersByAgentUUIDAndDedup(t *testing.T) {
	f := newDebtFixture(t)
	mine, _ := f.seedAgents(t)
	f.repo.execRows = []model.TestExecution{
		{TaskID: 1, ExecutionID: "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0", Attempt: 1, Status: "FAILED", AgentID: 9},
		{TaskID: 1, ExecutionID: "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f1", Attempt: 1, Status: "FAILED", AgentID: 9},
		{TaskID: 1, ExecutionID: "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f2", Attempt: 1, Status: "FAILED", AgentID: 8},
	}
	mustEnqueue(t, f.queue,
		"0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0", // 本 Agent
		"0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f2", // 他 Agent
		"eid-ghost",                            // 非 uuid（真实 PG 会 22P02，须前置过滤）
		"0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f9", // uuid 但无 DB 记录
		"0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f1", // 本 Agent（重复入队，应去重）
		"0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0", // 重复
	)

	debts, err := f.svc.CleanupDebts(mine)
	if err != nil {
		t.Fatalf("CleanupDebts: %v", err)
	}
	if len(debts) != 2 {
		t.Fatalf("期望 2 条债务（去重后本 Agent 的两条），得到 %v", debts)
	}
	set := map[string]bool{}
	for _, eid := range debts {
		set[eid] = true
	}
	for _, want := range []string{
		"0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0",
		"0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f1",
	} {
		if !set[want] {
			t.Fatalf("缺少本 Agent 债务 %s：%v", want, debts)
		}
	}
	if set["0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f2"] || set["eid-ghost"] ||
		set["0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f9"] {
		t.Fatalf("泄漏了非本 Agent / 非 uuid / 无记录条目：%v", debts)
	}
}

func TestCleanupDebtsEmptyAndNilQueue(t *testing.T) {
	f := newDebtFixture(t)
	mine, _ := f.seedAgents(t)

	debts, err := f.svc.CleanupDebts(mine)
	if err != nil || len(debts) != 0 {
		t.Fatalf("空队列应返回空切片无错：%v %v", debts, err)
	}

	nilQueueSvc := NewService(f.repo, ServiceDeps{Hub: NewHub()})
	debts, err = nilQueueSvc.CleanupDebts(mine)
	if err != nil || len(debts) != 0 {
		t.Fatalf("nil 队列（未装配）应返回空切片无错：%v %v", debts, err)
	}
}

func TestCleanupDebtsQueueError(t *testing.T) {
	f := newDebtFixture(t)
	mine, _ := f.seedAgents(t)
	mustEnqueue(t, f.queue, "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0")
	f.queue.failErr = errors.New("redis down") // 入队后再置错：只让 List 失败

	if _, err := f.svc.CleanupDebts(mine); err == nil {
		t.Fatal("队列 List 失败应返回错误（handler 500）")
	}
}

// handler：GET 200 {"executions":[...]}；未认证 401 由中间件保证（此处注入 agent）。
func TestCleanupDebtsHandler(t *testing.T) {
	f := newDebtFixture(t)
	mine, _ := f.seedAgents(t)
	f.repo.execRows = []model.TestExecution{
		{TaskID: 1, ExecutionID: "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0", Attempt: 1, Status: "FAILED", AgentID: 9},
	}
	mustEnqueue(t, f.queue, "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0")

	gin.SetMode(gin.TestMode)
	h := NewHandler(f.svc)
	w := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(w)
	c.Set(AgentRowKey, mine)
	c.Request = httptest.NewRequest(http.MethodGet, "/agent/cleanup-debts", nil)
	h.cleanupDebts(c)

	if w.Code != http.StatusOK {
		t.Fatalf("期望 200，得到 %d：%s", w.Code, w.Body.String())
	}
	body := w.Body.String()
	if !strings.Contains(body, `"executions"`) ||
		!strings.Contains(body, "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0") {
		t.Fatalf("响应体不含预期债务列表：%s", body)
	}
}

// handler：队列 List 失败 → 500（不泄内部错误细节）。
func TestCleanupDebtsHandlerQueueErrorIs500(t *testing.T) {
	f := newDebtFixture(t)
	mine, _ := f.seedAgents(t)
	mustEnqueue(t, f.queue, "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0")
	f.queue.failErr = errors.New("redis down")

	gin.SetMode(gin.TestMode)
	h := NewHandler(f.svc)
	w := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(w)
	c.Set(AgentRowKey, mine)
	c.Request = httptest.NewRequest(http.MethodGet, "/agent/cleanup-debts", nil)
	h.cleanupDebts(c)

	if w.Code != http.StatusInternalServerError {
		t.Fatalf("期望 500，得到 %d：%s", w.Code, w.Body.String())
	}
	if strings.Contains(w.Body.String(), "redis down") {
		t.Fatalf("500 响应不得泄漏内部错误细节：%s", w.Body.String())
	}
}

// 演进断言：结算闭环 = CleanupDebts 返回的债务经 CleanupAck(cleaned=true) 后从队列移除。
func TestCleanupDebtsThenAckSettles(t *testing.T) {
	f := newDebtFixture(t)
	mine, _ := f.seedAgents(t)
	f.repo.tasks = append(f.repo.tasks, &model.TestTask{ID: 1, Status: string(StateFailed), ScenarioID: 1, CreatedBy: 1})
	f.repo.execRows = []model.TestExecution{
		{TaskID: 1, ExecutionID: "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0", Attempt: 1, Status: "FAILED", AgentID: 9},
	}
	mustEnqueue(t, f.queue, "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0")

	debts, err := f.svc.CleanupDebts(mine)
	if err != nil || len(debts) != 1 {
		t.Fatalf("CleanupDebts: %v %v", debts, err)
	}
	if err := f.svc.CleanupAck(mine, debts[0], true, nil); err != nil {
		t.Fatalf("CleanupAck: %v", err)
	}
	remaining, err := f.queue.List()
	if err != nil {
		t.Fatal(err)
	}
	if len(remaining) != 0 {
		t.Fatalf("结算后队列应为空，剩余 %v", remaining)
	}
}
