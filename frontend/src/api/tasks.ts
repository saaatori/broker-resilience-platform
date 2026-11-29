import { client } from './client'
import { useAuthStore } from '../stores/authStore'

// 后端契约：GET /tasks（day44，id 降序 ≤100；scenario_key 由 Go JOIN 得到）
export interface TaskRow {
  id: number
  status: string
  scenario_key: string
  instance_id: number
  created_at: string
  updated_at: string
}

// GET /scenarios：default_params 为对象（整数保形态，后端 UseNumber）
export interface ScenarioRow {
  key: string
  name: string
  description?: string
  default_params: Record<string, unknown>
}

export interface CreateTaskPayload {
  scenario_key: string
  instance_id: number
  params?: Record<string, number>
}

export interface CreatedTask {
  id: number
  status: string
}

export async function listTasks(): Promise<TaskRow[]> {
  const { data } = await client.get<TaskRow[]>('/tasks')
  return data
}

export async function listScenarios(): Promise<ScenarioRow[]> {
  const { data } = await client.get<ScenarioRow[]>('/scenarios')
  return data
}

export async function createTask(payload: CreateTaskPayload): Promise<CreatedTask> {
  const { data } = await client.post<CreatedTask>('/tasks', payload)
  return data
}

// 用户取消（day41 端点）：200 {status: 动作后任务态}；终态 409 文案透出
export async function cancelTask(id: number): Promise<void> {
  await client.post(`/tasks/${id}/cancel`)
}

// —— SSE 订阅（协议 §2.4 前端面）——
// 不用 EventSource：它无法带 Authorization 头，把 JWT 塞 query 会进 nginx 访问日志。
// fetch + ReadableStream 手写解析：按空行分帧（跨 chunk 缓冲），`:` 注释行（15s ping）忽略。
// 断线自动重连（2s）直至取消或任务终态——协议无回放，重连后靠最新事件对齐（v1.0.5 M-3）。
export type SseEventName = 'status' | 'log' | 'progress' | 'task'
export type SseConnState = 'connecting' | 'open' | 'reconnecting'

export interface TaskEvent {
  name: string
  data: Record<string, unknown>
}

const TERMINAL_STATUSES = ['COMPLETED', 'FAILED', 'CANCELLED']
const RECONNECT_DELAY_MS = 2000

export function subscribeTaskEvents(
  taskId: number,
  onEvent: (ev: TaskEvent) => void,
  onState: (s: SseConnState) => void,
): () => void {
  const controller = new AbortController()
  let stopped = false // 用户取消或终态后不再重连

  const isTerminal = (ev: TaskEvent) =>
    ev.name === 'task' && TERMINAL_STATUSES.includes(String(ev.data.status))

  const loop = async () => {
    while (!stopped) {
      onState('connecting')
      try {
        const token = useAuthStore.getState().token
        const resp = await fetch(`/api/v1/tasks/${taskId}/events`, {
          headers: { Accept: 'text/event-stream', ...(token ? { Authorization: `Bearer ${token}` } : {}) },
          signal: controller.signal,
        })
        if (resp.status === 401) {
          stopped = true // 会话失效重连无意义；登出/跳转由 axios 通道统一处理（评审 M-1）
          return
        }
        if (!resp.ok || !resp.body) throw new Error(`SSE HTTP ${resp.status}`)
        onState('open')

        const reader = resp.body.getReader()
        const decoder = new TextDecoder()
        let buf = ''
        for (;;) {
          const { done, value } = await reader.read()
          if (done) break // 服务端关流（如任务终态后）；未终态则外层重连
          buf += decoder.decode(value, { stream: true })
          // SSE 帧以空行分隔；保留残尾进下一轮（chunk 边界切断半帧）
          const frames = buf.split('\n\n')
          buf = frames.pop() ?? ''
          for (const frame of frames) {
            const ev = parseFrame(frame)
            if (!ev) continue
            onEvent(ev)
            if (isTerminal(ev)) {
              stopped = true
              controller.abort() // 终态即停：不留长连接（Review Focus 2）
              return
            }
          }
        }
      } catch {
        // abort 走这里；其余（网络断/后端重启）落到重连分支
      }
      if (!stopped) {
        onState('reconnecting')
        await new Promise((r) => setTimeout(r, RECONNECT_DELAY_MS))
      }
    }
  }
  void loop()

  return () => {
    stopped = true
    controller.abort()
  }
}

// parseFrame 解析一帧：event:/data: 行（`: ping` 注释行返回 null）。
function parseFrame(frame: string): TaskEvent | null {
  let name = 'message'
  const dataLines: string[] = []
  for (const line of frame.split('\n')) {
    if (!line || line.startsWith(':')) continue
    if (line.startsWith('event:')) name = line.slice(6).trim()
    else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim())
  }
  if (dataLines.length === 0) return null
  try {
    return { name, data: JSON.parse(dataLines.join('\n')) as Record<string, unknown> }
  } catch {
    return null // 非 JSON data（不该出现）：丢弃而非崩掉整条流
  }
}
