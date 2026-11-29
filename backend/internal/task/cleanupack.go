// cleanupack.go 清理确认端点（M2 第 43 天，协议 §2.6——六端点最后一个）。
// 分派经决策表 EventCleanupAck 行：CANCELLING → CANCELLED（表行 7 正规路径，CAS+SSE 终态广播）；
// 其余任何状态收到 = 记录、200、不改状态（v1.0.4 ⑦ 兜底）。
// 队列语义（自洽闭环）：cleaned=false 或 leftovers 非空 → Enqueue 兜底（重复入队无害，出队 LREM 全部）；
// cleaned=true 且无 leftovers → Remove 出队（Agent 确认清完）。完全失联的条目留队列作审计（day52 双保险）。
package task

import (
	"errors"

	"fmt"
	"github.com/saaatori/broker-resilience-platform/backend/internal/model"
	"log"

	"gorm.io/gorm"
)

// ErrInvalidCleanupAck 请求体不合法（handler 400）。
var ErrInvalidCleanupAck = errors.New("invalid cleanup-ack body")

// CleanupAck 处理一次清理确认。归属：非本 Agent 名下视同不存在（§3 v1.0.5）。
func (s *Service) CleanupAck(agent *model.AgentInstance, eid string, cleaned bool, leftovers []string) error {
	exec, err := s.repo.FindExecutionByEID(eid)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return err // handler 404
	}
	if err != nil {
		return fmt.Errorf("find execution: %w", err)
	}
	if exec.AgentID != agent.ID {
		return gorm.ErrRecordNotFound // 非本 Agent 视同不存在
	}

	task, err := s.repo.FindTaskByID(exec.TaskID)
	if err != nil {
		return fmt.Errorf("find task: %w", err)
	}

	// 决策表分派（唯一事实源）：仅 CANCELLING 有转移
	tj := transition(TaskState(task.Status), EventCleanupAck)
	if tj.OK && tj.To != "" {
		moved, err := s.repo.TransitionTaskStatus(task.ID, task.Status, string(tj.To))
		if err != nil {
			return fmt.Errorf("cleanup-ack transition: %w", err)
		}
		if moved { // ActionBroadcastFinal
			s.deps.Hub.Publish(task.ID, SSEEvent{Name: "task",
				Data: map[string]any{"task_id": task.ID, "status": string(tj.To)}})
		}
	} else {
		log.Printf("task: cleanup-ack 于非取消态（%s）记录不改态（eid=%s cleaned=%t leftovers=%d）",
			task.Status, eid, cleaned, len(leftovers))
	}

	// 队列进出（失败告警不阻断——状态收口优先；day42 评审 M-4：LREM 幂等天然容双清并发）
		if s.deps.CleanupQueue != nil {
		if !cleaned || len(leftovers) > 0 {
			if err := s.deps.CleanupQueue.Enqueue(eid); err != nil {
				log.Printf("task: 清理队列入队失败（不阻断，day52 双保险兜底）：eid=%s：%v", eid, err)
			}
		} else {
			if err := s.deps.CleanupQueue.Remove(eid); err != nil {
				log.Printf("task: 清理队列出队失败（不阻断）：eid=%s：%v", eid, err)
			}
		}
	}
	return nil
}
