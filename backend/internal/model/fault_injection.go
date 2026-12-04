package model

import "time"

// FaultInjection 故障注入记录表（总体设计表 21）：一次执行 1:n 故障时间线。
// 列映射（协议 v1.1 §2.5.2 → 表 21）：injected_at→ActualStartAt、recovered_at→ActualEndAt；
// verified_at 表 21 无列——验证时刻经 test_metric_summary 的 fault_recovery_time_s
// （verified_at − recovered_at）与 recovery_status=ok 体现（day53 裁决记档）。
// RecoveryStatus 可空：wire 允许 null（未发生恢复步骤），冻结协议优先于旧表 NOT NULL 口径（记档）。
type FaultInjection struct {
	ID             int64      `gorm:"primaryKey" json:"id"`
	ExecutionID    string     `gorm:"type:uuid;not null;index:idx_fault_execution" json:"execution_id"` // 表 21：idx(execution_id)
	Strategy       string     `gorm:"size:32;not null" json:"strategy"`
	Target         string     `gorm:"size:255;not null" json:"target"`
	PlannedStartAt time.Time  `gorm:"not null" json:"planned_start_at"` // StartedAt + inject_at_s
	PlannedEndAt   time.Time  `gorm:"not null" json:"planned_end_at"`   // PlannedStartAt + duration_s
	ActualStartAt  *time.Time `json:"actual_start_at,omitempty"`
	ActualEndAt    *time.Time `json:"actual_end_at,omitempty"`
	Status         string     `gorm:"size:16;not null" json:"status"` // injected / recovered / failed（planned 不出现在结果里）
	RecoveryStatus *string    `gorm:"size:16" json:"recovery_status,omitempty"`
	Error          *string    `gorm:"type:text" json:"error,omitempty"`
}

// TableName 显式指定表名，避免 GORM 复数推断歧义。
func (FaultInjection) TableName() string { return "fault_injection" }
