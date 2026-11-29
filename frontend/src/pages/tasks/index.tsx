import { useEffect, useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Alert,
  Button,
  Card,
  Drawer,
  Form,
  InputNumber,
  Modal,
  Popconfirm,
  Select,
  Space,
  Steps,
  Table,
  Tag,
  message,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import type { FormInstance } from 'antd'

import { apiError } from '../../api/client'
import { listInstances } from '../../api/instances'
import {
  type ScenarioRow,
  type SseConnState,
  type TaskEvent,
  type TaskRow,
  cancelTask,
  createTask,
  listScenarios,
  listTasks,
  subscribeTaskEvents,
} from '../../api/tasks'

// 任务七态（协议 §4）→ Tag 色。
const statusColor: Record<string, string> = {
  PENDING: 'default',
  DISPATCHED: 'blue',
  RUNNING: 'processing',
  CANCELLING: 'warning',
  COMPLETED: 'success',
  FAILED: 'error',
  CANCELLED: 'default',
}

const TERMINAL_STATUSES = ['COMPLETED', 'FAILED', 'CANCELLED']
const isTerminal = (s: string) => TERMINAL_STATUSES.includes(s)

// 执行子状态推进序列（协议 §5 正常路径；day40 e2e 实测序列）——Steps 进度条的骨架。
const SUBSTATES = ['CLAIMED', 'PREPARING', 'BASELINE', 'UPLOADING', 'DONE']

// 任务中心页（day44）：列表轮询兜底 + 创建表单 + SSE 实时进度抽屉。
export default function TasksPage() {
  const queryClient = useQueryClient()
  const { data: rows, isPending } = useQuery({
    queryKey: ['tasks'],
    queryFn: listTasks,
    // 有在途任务时 5s 轮询兜底（SSE 断线也不瞎）；全终态后降到 30s（Review Focus 2）
    refetchInterval: (query) =>
      query.state.data?.some((t) => !isTerminal(t.status)) ? 5000 : 30000,
  })
  const { data: scenarios } = useQuery({ queryKey: ['scenarios'], queryFn: listScenarios })
  const { data: instances } = useQuery({ queryKey: ['instances'], queryFn: listInstances })

  const instanceName = useMemo(() => {
    const m = new Map<number, string>()
    instances?.forEach((i) => m.set(i.id, i.name))
    return m
  }, [instances])

  const [createOpen, setCreateOpen] = useState(false)
  const [progressRow, setProgressRow] = useState<TaskRow | null>(null)
  const [form] = Form.useForm()

  const createMut = useMutation({
    mutationFn: createTask,
    onSuccess: async (created) => {
      message.success(`任务 #${created.id} 已创建`)
      setCreateOpen(false)
      form.resetFields()
      // 下单即看进度（spec：下单到完成的可视全流程）：拉新鲜列表取该行打开抽屉；
      // 拉取失败不吞"已创建"事实——失效缓存交给轮询刷新（评审 M-3）
      try {
        const fresh = await queryClient.fetchQuery({ queryKey: ['tasks'], queryFn: listTasks })
        setProgressRow(fresh.find((t) => t.id === created.id) ?? null)
      } catch {
        void queryClient.invalidateQueries({ queryKey: ['tasks'] })
      }
    },
    onError: (e) => message.error(apiError(e)),
  })

  // 取消（day41 端点）：PENDING 直收口；DISPATCHED/RUNNING 转 CANCELLING 等 Agent 闭环；
  // 抽屉开着时经 SSE task 事件/5s 对账自然到 CANCELLED（暂缓 Minor 落地，用户拍板）
  const cancelMut = useMutation({
    mutationFn: cancelTask,
    onSuccess: async () => {
      message.success('已请求取消')
      await queryClient.invalidateQueries({ queryKey: ['tasks'] })
    },
    onError: (e) => message.error(apiError(e)),
  })

  const columns: ColumnsType<TaskRow> = [
    { title: 'ID', dataIndex: 'id', width: 70 },
    { title: '场景', dataIndex: 'scenario_key' },
    {
      title: '实例',
      dataIndex: 'instance_id',
      width: 140,
      render: (id: number) => instanceName.get(id) ?? `#${id}`,
    },
    {
      title: '状态',
      dataIndex: 'status',
      width: 120,
      render: (s: string) => <Tag color={statusColor[s] ?? 'default'}>{s}</Tag>,
    },
    {
      title: '创建时间',
      dataIndex: 'created_at',
      width: 180,
      render: (s: string) => (s ? new Date(s).toLocaleString() : '-'),
    },
    {
      title: '操作',
      key: 'ops',
      width: 140,
      render: (_, r) => (
        <Space size={0}>
          <Button size="small" type="link" onClick={() => setProgressRow(r)}>
            进度
          </Button>
          {/* 非终态且未在取消中才可点（CANCELLING 再点是端点幂等 200，但按钮无意义） */}
          {!isTerminal(r.status) && r.status !== 'CANCELLING' ? (
            <Popconfirm title="确认取消该任务？" onConfirm={() => cancelMut.mutate(r.id)}>
              <Button size="small" type="link" danger loading={cancelMut.isPending && cancelMut.variables === r.id}>
                取消
              </Button>
            </Popconfirm>
          ) : null}
        </Space>
      ),
    },
  ]

  return (
    <Card
      title="任务中心"
      extra={
        <Button type="primary" onClick={() => setCreateOpen(true)}>
          新建任务
        </Button>
      }
    >
      <Table<TaskRow>
        rowKey="id"
        size="middle"
        loading={isPending}
        columns={columns}
        dataSource={rows ?? []}
        pagination={false}
      />

      <CreateTaskModal
        open={createOpen}
        onCancel={() => setCreateOpen(false)}
        form={form}
        scenarios={scenarios ?? []}
        instances={instances ?? []}
        submitting={createMut.isPending}
        onSubmit={(v) => createMut.mutate(v)}
      />

      {/* key 经 row.id 重挂载：换任务/重开同任务都从零初始化，规避 effect 内同步重置 */}
      <ProgressDrawer key={progressRow?.id ?? 'none'} row={progressRow} onClose={() => setProgressRow(null)} />
    </Card>
  )
}

// —— 创建弹窗：实例/场景下拉 + 数值参数覆盖（改动才提交，其余继承场景默认——浅合并语义）——
interface CreateTaskModalProps {
  open: boolean
  onCancel: () => void
  form: FormInstance
  scenarios: ScenarioRow[]
  instances: { id: number; name: string; host: string; amqp_port: number }[]
  submitting: boolean
  onSubmit: (v: { scenario_key: string; instance_id: number; params?: Record<string, number> }) => void
}

function CreateTaskModal({ open, onCancel, form, scenarios, instances, submitting, onSubmit }: CreateTaskModalProps) {
  const scenarioKey = Form.useWatch('scenario_key', form)
  const scenario = scenarios.find((s) => s.key === scenarioKey)
  // 只开放数值型简单参数（message_count/publish_rate/idle_timeout_s）；assertions 等复杂结构不在表单面
  const numericDefaults = useMemo(() => {
    const m: Record<string, number> = {}
    if (scenario) {
      for (const [k, v] of Object.entries(scenario.default_params)) {
        if (typeof v === 'number') m[k] = v
      }
    }
    return m
  }, [scenario])

  return (
    <Modal
      title="新建测试任务"
      open={open}
      onCancel={onCancel}
      onOk={() => form.submit()}
      confirmLoading={submitting}
      destroyOnHidden
    >
      <Form
        form={form}
        layout="vertical"
        onFinish={(values: Record<string, unknown>) => {
          // 只挑当前场景的数值键且用户有输入的——未改字段不传，后端浅合并继承默认
          const params: Record<string, number> = {}
          for (const k of Object.keys(numericDefaults)) {
            const v = values[k]
            if (typeof v === 'number') params[k] = v
          }
          onSubmit({
            scenario_key: String(values.scenario_key),
            instance_id: Number(values.instance_id),
            params: Object.keys(params).length ? params : undefined,
          })
        }}
      >
        <Form.Item name="instance_id" label="被测实例" rules={[{ required: true, message: '请选择实例' }]}>
          <Select
            placeholder="选择中间件实例"
            options={instances.map((i) => ({ value: i.id, label: `${i.name}（${i.host}:${i.amqp_port}）` }))}
          />
        </Form.Item>
        <Form.Item name="scenario_key" label="测试场景" rules={[{ required: true, message: '请选择场景' }]}>
          <Select
            placeholder="选择场景"
            options={scenarios.map((s) => ({ value: s.key, label: s.name }))}
            onChange={(value: string) => {
              // 切场景重置参数初值（新字段随挂载取 initialValue，这里兜住已挂载字段的换值）
              const next = scenarios.find((s) => s.key === value)
              const reset: Record<string, number> = {}
              if (next) {
                for (const [k, v] of Object.entries(next.default_params)) {
                  if (typeof v === 'number') reset[k] = v
                }
              }
              form.setFieldsValue(reset)
            }}
          />
        </Form.Item>
        {Object.entries(numericDefaults).map(([k, v]) => (
          <Form.Item key={k} name={k} label={k} initialValue={v} rules={[{ type: 'number', min: 1 }]}>
            <InputNumber style={{ width: 180 }} min={1} />
          </Form.Item>
        ))}
        {scenario?.description ? (
          <Alert type="info" showIcon message={scenario.description} />
        ) : null}
      </Form>
    </Modal>
  )
}

// —— 进度抽屉：SSE 驱动的子状态 Steps + 任务态 + 事件日志 ——
// 父组件以 key={row.id} 重挂载本组件——换任务/重开同任务均从下列 useState 初始值从零开始。
function ProgressDrawer({ row, onClose }: { row: TaskRow | null; onClose: () => void }) {
  const queryClient = useQueryClient()
  const [connState, setConnState] = useState<SseConnState>('connecting')
  const [substate, setSubstate] = useState('')
  // 终态任务不订阅（协议无回放，连上也收不到事件）——直接以行内状态示终局
  const [taskStatus, setTaskStatus] = useState(row && isTerminal(row.status) ? row.status : '')
  const [events, setEvents] = useState<TaskEvent[]>([])

  useEffect(() => {
    if (!row || isTerminal(row.status)) return
    let finished = false
    // 终态兜底（评审 I-1，v1.0.5 M-3"任务状态查询兜底"）：断线窗口跨终态、或 hub 缓冲满
    //（sse.go 16 条即丢）丢掉终态事件时，SSE 永远等不来——借列表轮询的缓存每 5s 对账，
    // 行到终态即收口并断订阅（轮询本身因任务非终态而处于 5s 档，缓存是新鲜的）。
    const reconcileFromList = () => {
      if (finished) return
      const fresh = queryClient.getQueryData<TaskRow[]>(['tasks'])?.find((t) => t.id === row.id)
      if (fresh && isTerminal(fresh.status)) {
        finished = true
        setTaskStatus(fresh.status)
        cancelSub()
      }
    }
    const cancelSub = subscribeTaskEvents(
      row.id,
      (ev) => {
        setEvents((prev) => [ev, ...prev].slice(0, 200))
        if (ev.name === 'status') {
          const sub = (ev.data.payload as { substate?: string } | undefined)?.substate
          if (sub) setSubstate(sub)
        } else if (ev.name === 'task') {
          const s = String(ev.data.status)
          setTaskStatus(s)
          if (isTerminal(s)) {
            finished = true
            void queryClient.invalidateQueries({ queryKey: ['tasks'] })
          }
        }
      },
      setConnState,
    )
    const timer = setInterval(reconcileFromList, 5000)
    reconcileFromList() // 打开即对账一次：row 是打开瞬间的快照，可能已终态
    return () => {
      clearInterval(timer)
      cancelSub()
    }
  }, [row, queryClient])

  if (!row) return null

  const current = SUBSTATES.indexOf(substate)
  const aborted = substate === 'ABORTED'

  return (
    <Drawer title={`任务 #${row.id} 进度`} open={!!row} onClose={onClose} width={560}>
      {isTerminal(row.status) && !events.length ? (
        <Alert type="info" showIcon message={`任务已结束：${row.status}`} style={{ marginBottom: 16 }} />
      ) : connState === 'reconnecting' ? (
        <Alert type="warning" showIcon message="连接中断，自动重连中…" style={{ marginBottom: 16 }} />
      ) : null}

      <Steps
        size="small"
        current={current}
        status={aborted ? 'error' : undefined}
        items={SUBSTATES.map((s) => ({ title: s }))}
        style={{ marginBottom: 24 }}
      />
      {aborted ? (
        <Alert type="warning" showIcon message="执行已中止（ABORTED）" style={{ marginBottom: 16 }} />
      ) : null}

      <p>
        任务状态：
        <Tag color={statusColor[taskStatus || row.status] ?? 'default'}>{taskStatus || row.status}</Tag>
        {connState === 'open' && !isTerminal(taskStatus) ? <Tag color="green">实时</Tag> : null}
      </p>

      <div style={{ maxHeight: 360, overflow: 'auto', background: '#fafafa', padding: 8 }}>
        {events.length === 0 ? (
          <span style={{ color: '#999' }}>等待事件…（Agent 领取后开始上报）</span>
        ) : (
          events.map((ev, i) => (
            <div key={i} style={{ fontFamily: 'monospace', fontSize: 12, lineHeight: '20px', wordBreak: 'break-all' }}>
              <Tag style={{ marginRight: 4 }}>{ev.name}</Tag>
              {JSON.stringify(ev.data)}
            </div>
          ))
        )}
      </div>
    </Drawer>
  )
}
