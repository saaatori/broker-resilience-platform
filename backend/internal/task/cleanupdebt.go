// cleanupdebt.go 清理债务对账端点（M3 第 52 天，协议 v1.2 §2.7——第 7 端点）。
// cleanup:queue 是清理债务账本（day43 裁决，不做 RPOP 盲弹）；本端点让 Agent 在
// 启动孤儿清扫后对账：返回归属本 Agent 的未结算条目，物理已清者由 Agent 走
// §2.6 cleanup-ack(cleaned=true) 结算出队（LREM）。
package task

import (
	"fmt"
	"log"
	"net/http"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"

	"github.com/saaatori/broker-resilience-platform/backend/internal/model"
)

// CleanupDebts 返回 cleanup:queue 中归属本 Agent 的未结算债务（去重；只读对账）。
// 非 uuid 条目前置过滤（uuid 列 IN 非 uuid 串会 22P02）；无 DB 记录的条目不返回
// （无法经 cleanup-ack 结算，人工清理——已知限制记档）。
func (s *Service) CleanupDebts(agent *model.AgentInstance) ([]string, error) {
	if s.deps.CleanupQueue == nil {
		return []string{}, nil
	}
	eids, err := s.deps.CleanupQueue.List()
	if err != nil {
		return nil, fmt.Errorf("list cleanup queue: %w", err)
	}

	valid := make([]string, 0, len(eids))
	seen := map[string]bool{}
	for _, eid := range eids {
		if seen[eid] {
			continue
		}
		seen[eid] = true
		if _, err := uuid.Parse(eid); err == nil {
			valid = append(valid, eid)
		}
	}
	if len(valid) == 0 {
		return []string{}, nil
	}

	owners, err := s.repo.ExecutionAgentOwners(valid)
	if err != nil {
		return nil, fmt.Errorf("execution owners: %w", err)
	}
	debts := make([]string, 0, len(valid))
	for _, eid := range valid {
		if owners[eid] == agent.ID {
			debts = append(debts, eid)
		}
	}
	return debts, nil
}

// cleanupDebts GET /agent/cleanup-debts（协议 v1.2 §2.7）。
func (h *Handler) cleanupDebts(c *gin.Context) {
	agent, ok := agentFromContext(c)
	if !ok {
		c.AbortWithStatusJSON(http.StatusUnauthorized, gin.H{"error": "agent token 无效"})
		return
	}
	debts, err := h.svc.CleanupDebts(agent)
	if err != nil {
		log.Printf("task: 清理债务对账失败：agent=%d：%v", agent.ID, err)
		c.JSON(http.StatusInternalServerError, gin.H{"error": "清理债务对账失败"})
		return
	}
	c.JSON(http.StatusOK, gin.H{"executions": debts})
}
