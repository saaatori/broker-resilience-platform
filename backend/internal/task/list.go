// list.go 只读列表端点（day44 前端任务页）：任务列表 + 启用场景——展示面，无状态机交互。
package task

import (
	"time"
)

// TaskListItem GET /tasks 响应行：展示面字段（内部外键仅留 instance_id——前端映射实例名）。
type TaskListItem struct {
	ID          int64     `json:"id"`
	Status      string    `json:"status"`
	ScenarioKey string    `json:"scenario_key"`
	InstanceID  int64     `json:"instance_id"`
	CreatedAt   time.Time `json:"created_at"`
	UpdatedAt   time.Time `json:"updated_at"`
}

// ScenarioItem GET /scenarios 响应行：default_params 解码为对象（UseNumber 保整数形态，表单初值直用）。
type ScenarioItem struct {
	Key           string `json:"key"`
	Name          string `json:"name"`
	Description   string `json:"description,omitempty"`
	DefaultParams any    `json:"default_params"`
}

// maxTaskListRows 任务列表上限（展示面防御值，记档 day44：页面轮询 5s × 100 行，量级足够）。
const maxTaskListRows = 100

// ListTasks 任务列表（新任务在前）。
func (s *Service) ListTasks() ([]TaskListItem, error) {
	items, err := s.repo.ListRecentTasks(maxTaskListRows)
	if err != nil {
		return nil, err
	}
	if items == nil {
		items = []TaskListItem{} // 空表 [] 而非 null（前端 dataSource 直接可用）
	}
	return items, nil
}

// ListScenarios 启用场景列表（创建表单下拉 + 默认参数初值）。
func (s *Service) ListScenarios() ([]ScenarioItem, error) {
	rows, err := s.repo.ListEnabledScenarios()
	if err != nil {
		return nil, err
	}
	items := make([]ScenarioItem, 0, len(rows))
	for _, sc := range rows {
		desc := ""
		if sc.Description != nil {
			desc = *sc.Description
		}
		items = append(items, ScenarioItem{
			Key: sc.Key, Name: sc.Name, Description: desc,
			DefaultParams: decodeSnapshot(sc.DefaultParams, "场景 "+sc.Key),
		})
	}
	return items, nil
}
