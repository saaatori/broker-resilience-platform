package task

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"github.com/saaatori/broker-resilience-platform/backend/internal/middleware"
	"github.com/saaatori/broker-resilience-platform/backend/internal/model"
)

// newListRouter 装配只读列表端点的测试路由（JWT 用户名中间件注入，同 create 测试先例）。
func newListRouter(f *fixture) *gin.Engine {
	gin.SetMode(gin.TestMode)
	r := gin.New()
	r.Use(func(c *gin.Context) { c.Set(middleware.UsernameKey, "admin"); c.Next() })
	NewHandler(f.svc).RegisterRoutes(r.Group(""))
	return r
}

func doGet(r *gin.Engine, path string) *httptest.ResponseRecorder {
	w := httptest.NewRecorder()
	r.ServeHTTP(w, httptest.NewRequest(http.MethodGet, path, nil))
	return w
}

// TestListTasksDescending 建两任务后 GET /tasks：id 降序、字段齐、scenario_key 来自 JOIN。
func TestListTasksDescending(t *testing.T) {
	f := newFixture(t)
	if _, err := f.svc.Create("normal_delivery", 3, nil, "admin"); err != nil {
		t.Fatalf("建任务①: %v", err)
	}
	if _, err := f.svc.Create("normal_delivery", 3, nil, "admin"); err != nil {
		t.Fatalf("建任务②: %v", err)
	}

	w := doGet(newListRouter(f), "/tasks")
	if w.Code != http.StatusOK {
		t.Fatalf("应 200，实际 %d: %s", w.Code, w.Body.String())
	}
	var rows []map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &rows); err != nil {
		t.Fatalf("响应应为 JSON 数组: %v\n%s", err, w.Body.String())
	}
	if len(rows) != 2 {
		t.Fatalf("应 2 行，实际 %d", len(rows))
	}
	// svc.Create 在 fake 下不回写 ID（fake 存副本），故按响应内相对顺序断言降序。
	older, newer := rows[1]["id"].(float64), rows[0]["id"].(float64)
	if newer <= older {
		t.Errorf("应 id 降序（新任务在前），实际 %v, %v", rows[0]["id"], rows[1]["id"])
	}
	first := rows[0]
	for _, key := range []string{"id", "status", "scenario_key", "instance_id", "created_at", "updated_at"} {
		if _, ok := first[key]; !ok {
			t.Errorf("列表行缺字段 %q: %v", key, first)
		}
	}
	if first["scenario_key"] != "normal_delivery" {
		t.Errorf("scenario_key 应为 JOIN 得到的 normal_delivery，实际 %v", first["scenario_key"])
	}
	if first["status"] != "PENDING" {
		t.Errorf("新建任务应为 PENDING，实际 %v", first["status"])
	}
	if first["instance_id"] != float64(3) {
		t.Errorf("instance_id 应为 3，实际 %v", first["instance_id"])
	}
}

// TestListTasksEmpty 空库 GET /tasks：200 且为 []（非 null——前端 dataSource 直接可用）。
func TestListTasksEmpty(t *testing.T) {
	f := newFixture(t)
	w := doGet(newListRouter(f), "/tasks")
	if w.Code != http.StatusOK {
		t.Fatalf("应 200，实际 %d", w.Code)
	}
	if strings.TrimSpace(w.Body.String()) != "[]" {
		t.Fatalf("空表应返回 []，实际 %s", w.Body.String())
	}
}

// TestListScenarios GET /scenarios：seed 场景在列，default_params 数值形态不变形（10000 不成 10000.0）。
func TestListScenarios(t *testing.T) {
	f := newFixture(t)
	w := doGet(newListRouter(f), "/scenarios")
	if w.Code != http.StatusOK {
		t.Fatalf("应 200，实际 %d: %s", w.Code, w.Body.String())
	}
	// UseNumber 解码：整数保形态（防 float 泄漏——前端表单初值/覆盖值都要数值）。
	dec := json.NewDecoder(strings.NewReader(w.Body.String()))
	dec.UseNumber()
	var rows []map[string]any
	if err := dec.Decode(&rows); err != nil {
		t.Fatalf("响应应为 JSON 数组: %v\n%s", err, w.Body.String())
	}
	if len(rows) != 1 {
		t.Fatalf("seed 后应 1 个场景，实际 %d", len(rows))
	}
	sc := rows[0]
	if sc["key"] != "normal_delivery" {
		t.Errorf("key 应为 normal_delivery，实际 %v", sc["key"])
	}
	if _, ok := sc["name"]; !ok {
		t.Errorf("缺 name 字段: %v", sc)
	}
	params, ok := sc["default_params"].(map[string]any)
	if !ok {
		t.Fatalf("default_params 应为对象，实际 %T", sc["default_params"])
	}
	if params["message_count"] != json.Number("10000") {
		t.Errorf("message_count 应为数值 10000，实际 %v (%T)", params["message_count"], params["message_count"])
	}
	// 线上形态直断（评审 M-2：UseNumber 解码侧的等值断言对"源头序列化成 float"不设防——
	// 10000.0 经 UseNumber 是 json.Number("10000.0")≠"10000" 本可拦截，但字符串断言钉的是 wire 契约本身）
	if !strings.Contains(w.Body.String(), `"message_count":10000`) {
		t.Errorf("响应体应含整数形态 message_count:10000: %s", w.Body.String())
	}
	if strings.Contains(w.Body.String(), "10000.0") {
		t.Errorf("响应体出现浮点形态 10000.0（float 泄漏）: %s", w.Body.String())
	}
}

// TestListScenariosExcludesDisabled 禁用场景不出现在列表（表单只给可下单场景）。
func TestListScenariosExcludesDisabled(t *testing.T) {
	f := newFixture(t)
	disabled := &model.TestScenario{ID: 99, Key: "paused_scenario", Name: "已停用", Enabled: false}
	if err := f.repo.EnsureScenario(disabled); err != nil {
		t.Fatalf("注入禁用场景: %v", err)
	}
	w := doGet(newListRouter(f), "/scenarios")
	if strings.Contains(w.Body.String(), "paused_scenario") {
		t.Fatalf("禁用场景不应出现在 /scenarios: %s", w.Body.String())
	}
}
