// cleanup_queue.go 清理任务队列（M2 第 37 天）：
// Redis LIST `cleanup:queue`（RPUSH eid）。清理债务账本：入队=租约清扫器（day37）/
// leftovers 上报（day43）；出队=Agent cleanup-ack(cleaned=true) 驱动的 LREM（day43 裁决，
// 不做 RPOP 盲弹）；对账=List 快照供 day52 债务端点归属过滤。
// 表 26 增补键记档（协议 §2.6 "Go 侧记入清理任务队列兜底"的落地形态；无 TTL——队列常驻，
// 消费端负责移除；入队失败仅告警，不阻断清扫状态收口）。
package task

import (
	"context"
	"fmt"
	"time"

	"github.com/redis/go-redis/v9"
)

// cleanupQueueKey 队列键名。
const cleanupQueueKey = "cleanup:queue"

// cleanupQueue 清理队列抽象（单测 fake 可替）。
type cleanupQueue interface {
	Enqueue(eid string) error
	// Remove LREM 全部同名条目（day43：Agent 确认清完出队；幂等——重复入队一并移除）。
	Remove(eid string) error
	// List LRANGE 全量快照（day52 债务对账：归属过滤前的只读账本视图）。
	List() ([]string, error)
}

// RedisCleanupQueue go-redis 实现。
type RedisCleanupQueue struct{ client *redis.Client }

// NewRedisCleanupQueue 构造。
func NewRedisCleanupQueue(client *redis.Client) *RedisCleanupQueue {
	return &RedisCleanupQueue{client: client}
}

// Enqueue RPUSH cleanup:queue eid。
func (q *RedisCleanupQueue) Enqueue(eid string) error {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err := q.client.RPush(ctx, cleanupQueueKey, eid).Err(); err != nil {
		return fmt.Errorf("redis RPUSH %s: %w", cleanupQueueKey, err)
	}
	return nil
}

// Remove LREM cleanup:queue eid（全部出现——重复入队一并移除，幂等）。
func (q *RedisCleanupQueue) Remove(eid string) error {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err := q.client.LRem(ctx, cleanupQueueKey, 0, eid).Err(); err != nil {
		return fmt.Errorf("redis LREM %s: %w", cleanupQueueKey, err)
	}
	return nil
}

// List LRANGE cleanup:queue 全量（day52 债务对账）。
func (q *RedisCleanupQueue) List() ([]string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	items, err := q.client.LRange(ctx, cleanupQueueKey, 0, -1).Result()
	if err != nil {
		return nil, fmt.Errorf("redis LRANGE %s: %w", cleanupQueueKey, err)
	}
	return items, nil
}
