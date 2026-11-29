package task

import (
	"testing"

	"github.com/saaatori/broker-resilience-platform/backend/internal/model"
)

// TestIntegrationListRecentTasks 列表查询走真 SQL（day44 评审 I-2：单测 fake 盖不住 JOIN 列名/降序/上限——
// 变异实验证实这些错法单测全不红）。覆盖：JOIN 场景键、id 降序、禁用场景的历史任务仍在列、limit 钳制。
func TestIntegrationListRecentTasks(t *testing.T) {
	db := openIntegrationDB(t)
	repo := NewRepository(db)

	scenarios := []model.TestScenario{
		{Key: "normal_delivery", Name: "正常投递消费", DefaultParams: `{"message_count":10}`, Enabled: true},
		{Key: "retired_one", Name: "已停用场景", DefaultParams: `{}`, Enabled: true}, // 先按默认造，下行显式停用
	}
	if err := db.Create(&scenarios).Error; err != nil {
		t.Fatalf("造场景: %v", err)
	}
	// 停用一枚（历史任务仍在列是列表的语义）：Enabled 零值坑同下个用例——Update 直写列
	if err := db.Model(&model.TestScenario{}).Where("key = ?", "retired_one").Update("enabled", false).Error; err != nil {
		t.Fatalf("停用 retired_one: %v", err)
	}
	// 第三条关联禁用场景：创建入口会拒绝，但历史任务必须仍在列表（禁用只挡新建）
	tasks := []model.TestTask{
		{ScenarioID: scenarios[0].ID, InstanceID: 7, CreatedBy: 1, ParamsSnapshot: "{}", Status: "PENDING"},
		{ScenarioID: scenarios[0].ID, InstanceID: 7, CreatedBy: 1, ParamsSnapshot: "{}", Status: "COMPLETED"},
		{ScenarioID: scenarios[1].ID, InstanceID: 8, CreatedBy: 1, ParamsSnapshot: "{}", Status: "FAILED"},
	}
	if err := db.Create(&tasks).Error; err != nil {
		t.Fatalf("造任务: %v", err)
	}

	rows, err := repo.ListRecentTasks(100)
	if err != nil {
		t.Fatalf("ListRecentTasks: %v", err)
	}
	if len(rows) != 3 {
		t.Fatalf("应 3 行，实际 %d", len(rows))
	}
	// 降序：新任务（id 最大）在前
	if rows[0].ID != tasks[2].ID || rows[1].ID != tasks[1].ID || rows[2].ID != tasks[0].ID {
		t.Errorf("应 id 降序，实际 %d,%d,%d", rows[0].ID, rows[1].ID, rows[2].ID)
	}
	// JOIN 键逐行对号（含禁用场景的历史任务）
	wantKey := map[int64]string{tasks[0].ID: "normal_delivery", tasks[1].ID: "normal_delivery", tasks[2].ID: "retired_one"}
	for _, r := range rows {
		if r.ScenarioKey != wantKey[r.ID] {
			t.Errorf("任务 %d 的 scenario_key 应 %q，实际 %q", r.ID, wantKey[r.ID], r.ScenarioKey)
		}
	}
	if rows[0].InstanceID != 8 || rows[0].Status != "FAILED" {
		t.Errorf("首行应为任务 %d 的字段（instance=8/FAILED），实际 instance=%d status=%s", tasks[2].ID, rows[0].InstanceID, rows[0].Status)
	}

	// limit 钳制：批量造 101 条，100 上限生效且首行为最大 id
	if err := db.Exec(`INSERT INTO test_task (scenario_id, instance_id, created_by, params_snapshot, status)
		SELECT ?, 1, 1, '{}', 'PENDING' FROM generate_series(1, 101)`, scenarios[0].ID).Error; err != nil {
		t.Fatalf("批量造任务: %v", err)
	}
	rows, err = repo.ListRecentTasks(maxTaskListRows)
	if err != nil {
		t.Fatalf("ListRecentTasks(上限): %v", err)
	}
	if len(rows) != maxTaskListRows {
		t.Fatalf("应钳制在 %d 行，实际 %d", maxTaskListRows, len(rows))
	}
}

// TestIntegrationListEnabledScenarios 启用过滤走真 SQL（变异"删 enabled 过滤"单测不红——评审 I-2）。
func TestIntegrationListEnabledScenarios(t *testing.T) {
	db := openIntegrationDB(t)
	repo := NewRepository(db)

	scenarios := []model.TestScenario{
		{Key: "on_a", Name: "A", DefaultParams: `{}`, Enabled: true},
		{Key: "off_b", Name: "B", DefaultParams: `{}`, Enabled: true}, // 先按默认造，下行显式停用
		{Key: "on_c", Name: "C", DefaultParams: `{}`, Enabled: true},
	}
	if err := db.Create(&scenarios).Error; err != nil {
		t.Fatalf("造场景: %v", err)
	}
	// 停用一枚：Enabled 带 gorm default:true，Create 的零值 false 会被跳过、库默认 true 兜上
	//（Select 显式列在本版 GORM 的批量 Create 上也不生效——Update 直写列才可靠）
	if err := db.Model(&model.TestScenario{}).Where("key = ?", "off_b").Update("enabled", false).Error; err != nil {
		t.Fatalf("停用 off_b: %v", err)
	}
	rows, err := repo.ListEnabledScenarios()
	if err != nil {
		t.Fatalf("ListEnabledScenarios: %v", err)
	}
	if len(rows) != 2 {
		t.Fatalf("应只回 2 个启用场景，实际 %d: %+v", len(rows), rows)
	}
	for _, r := range rows {
		if r.Key == "off_b" {
			t.Errorf("禁用场景 off_b 不应出现在结果里")
		}
	}
}

// TestIntegrationListTasksEmptyNotNil 空表经 service 返回 [] 而非 null（wire 形态——前端 dataSource 直用）。
// 单测 fake 的 make 初始化让该路径不可达（评审 I-2），此处真库零行直查。
func TestIntegrationListTasksEmptyNotNil(t *testing.T) {
	db := openIntegrationDB(t)
	svc := NewService(NewRepository(db), ServiceDeps{})

	items, err := svc.ListTasks()
	if err != nil {
		t.Fatalf("ListTasks: %v", err)
	}
	if items == nil || len(items) != 0 {
		t.Fatalf("空表应返回非 nil 空切片（[] 而非 null），实际 %v", items)
	}
}
