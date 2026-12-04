// faultaudit.go 故障审计落库（M3 第 53 天，协议 v1.1 §2.5.2 → 表 21 fault_injection）。
// result.faults 自 day43 起只校验不落库，本文件接入持久化：
//   - 行映射：injected_at→actual_start_at、recovered_at→actual_end_at（表 21 无 verified_at 列，
//     验证时刻经指标与 recovery_status 体现——裁决记档）；
//   - planned_*：由任务 params_snapshot.fault 的 inject_at_s / duration_s 以执行 StartedAt
//     （领取时刻，claim 写入）为锚推算；快照无 fault 键而结果带 faults = 快照与结果不一致 → 拒收；
//   - 「故障恢复时间」指标（表 27：verified_at − recovered_at，键 fault_recovery_time_s——
//     docx 表 27 该行未定英文键名，本日裁决；无故障/时间不全不落行）：多故障取 verified_at 最晚者。
package task

import (
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/saaatori/broker-resilience-platform/backend/internal/model"
)

// faultRecoveryMetricKey 「故障恢复时间」汇总键（表 27 口径；区别于 recovery_time_s=故障持续时间）。
const faultRecoveryMetricKey = "fault_recovery_time_s"

// wireFault result.faults 单条（八键显式，schema+checkFaults 已校验）。
type wireFault struct {
	Strategy       string  `json:"strategy"`
	Target         string  `json:"target"`
	InjectedAt     *string `json:"injected_at"`
	RecoveredAt    *string `json:"recovered_at"`
	VerifiedAt     *string `json:"verified_at"`
	Status         string  `json:"status"`
	RecoveryStatus *string `json:"recovery_status"`
	Error          *string `json:"error"`
}

// snapshotFault params_snapshot.fault（协议 §6.1：strategy / inject_at_s / duration_s）。
type snapshotFault struct {
	Strategy  string  `json:"strategy"`
	InjectAtS float64 `json:"inject_at_s"`
	DurationS float64 `json:"duration_s"`
}

// buildFaultAudit 把 wire faults 解析为表 21 行 + 「故障恢复时间」指标。
// hasMetric=false 表示无完整 (recovered_at, verified_at) 时间对（不落该指标行）。
func buildFaultAudit(exec *model.TestExecution, task *model.TestTask, faults json.RawMessage,
) (rows []*model.FaultInjection, metric float64, hasMetric bool, err error) {
	if len(faults) == 0 {
		return nil, 0, false, nil
	}
	var items []wireFault
	if err := json.Unmarshal(faults, &items); err != nil {
		return nil, 0, false, fmt.Errorf("解码 faults: %w", err)
	}
	if len(items) == 0 {
		return nil, 0, false, nil
	}

	var snapshot struct {
		Fault *snapshotFault `json:"fault"`
	}
	if err := json.Unmarshal([]byte(task.ParamsSnapshot), &snapshot); err != nil {
		return nil, 0, false, fmt.Errorf("解码 params_snapshot: %w", err)
	}
	if snapshot.Fault == nil {
		return nil, 0, false, errors.New("快照无 fault 配置而结果携带 faults（快照与结果不一致，拒收）")
	}
	if exec.StartedAt == nil {
		return nil, 0, false, errors.New("执行缺 StartedAt 锚点（领取时未写入），无法推算 planned_*")
	}

	parse := func(s *string) (*time.Time, error) {
		if s == nil {
			return nil, nil
		}
		t, err := time.Parse(time.RFC3339, *s) // checkFaults 已保证格式，此处防御
		if err != nil {
			return nil, fmt.Errorf("解析时间戳 %q: %w", *s, err)
		}
		return &t, nil
	}

	plannedStart := exec.StartedAt.Add(time.Duration(snapshot.Fault.InjectAtS * float64(time.Second)))
	plannedEnd := plannedStart.Add(time.Duration(snapshot.Fault.DurationS * float64(time.Second)))

	rows = make([]*model.FaultInjection, 0, len(items))
	var latestVerified, latestRecovered *time.Time
	for i, item := range items {
		start, err := parse(item.InjectedAt)
		if err != nil {
			return nil, 0, false, fmt.Errorf("faults[%d].injected_at: %w", i, err)
		}
		end, err := parse(item.RecoveredAt)
		if err != nil {
			return nil, 0, false, fmt.Errorf("faults[%d].recovered_at: %w", i, err)
		}
		verified, err := parse(item.VerifiedAt)
		if err != nil {
			return nil, 0, false, fmt.Errorf("faults[%d].verified_at: %w", i, err)
		}
		if end != nil && verified != nil &&
			(latestVerified == nil || verified.After(*latestVerified)) {
			latestVerified, latestRecovered = verified, end
		}
		rows = append(rows, &model.FaultInjection{
			ExecutionID:    exec.ExecutionID,
			Strategy:       item.Strategy,
			Target:         item.Target,
			PlannedStartAt: plannedStart,
			PlannedEndAt:   plannedEnd,
			ActualStartAt:  start,
			ActualEndAt:    end,
			Status:         item.Status,
			RecoveryStatus: item.RecoveryStatus,
			Error:          item.Error,
		})
	}

	if latestVerified != nil && latestRecovered != nil {
		metric = latestVerified.Sub(*latestRecovered).Seconds()
		hasMetric = true
	}
	return rows, metric, hasMetric, nil
}
