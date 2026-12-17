/**
 * 有界自主探索实时 NDJSON 流式客户端与画布工作副本实时预览派生工具（Q2-04 / #379）。
 *
 * 严格使用 sessionManager.apiStreamFetch（自动携带租户令牌并响应租户切换中止），
 * 使用生成后的 Zod 契约校验每一帧 NDJSON，绝不直接修改正式画布或未保存个人草稿。
 */

import { z } from 'zod'
import type {
  AutonomousStepItem,
  AutonomousTaskItem,
  ErrorCode,
  ErrorResponse,
  NodeStatus,
  Plan,
  StreamAutonomousTaskRequest,
} from '@/api/generated/model'
import { getStreamAnalysisAutonomousTaskUrl } from '@/api/generated/react-query/analysis/analysis'
import {
  GetAnalysisAutonomousTask200Response,
  StreamAnalysisAutonomousTaskDefaultResponse,
} from '@/api/generated/zod/analysis/analysis.zod'
import { ApiError } from '@/lib/api-client'
import { sessionManager } from '@/lib/session-manager'

export const AUTONOMOUS_STREAM_MEDIA_TYPE = 'application/x-ndjson'

export type AutonomousStreamStopReason =
  | 'completed'
  | 'paused'
  | 'stopped'
  | 'budget_exhausted'
  | 'stream_step_limit'
  | 'clarification_required'
  | 'failed'
  | 'conflict'
  | 'cancelled'

export class AutonomousStreamTruncatedError extends Error {
  constructor(message = '自主探索实时流连接异常中断（未收到结束帧），请检查网络并刷新任务状态。') {
    super(message)
    this.name = 'AutonomousStreamTruncatedError'
  }
}

const stopReasonSchema = z.enum([
  'completed',
  'paused',
  'stopped',
  'budget_exhausted',
  'stream_step_limit',
  'clarification_required',
  'failed',
  'conflict',
  'cancelled',
])

const stepSchema = GetAnalysisAutonomousTask200Response.shape.steps.unwrap().element
const errorPayloadSchema = StreamAnalysisAutonomousTaskDefaultResponse.extend({
  detail: z.record(z.string(), z.json()).nullish(),
})

const autonomousFrameSchema = z.discriminatedUnion('type', [
  z.strictObject({
    type: z.literal('task_snapshot'),
    task: GetAnalysisAutonomousTask200Response,
  }),
  z.strictObject({
    type: z.literal('step_started'),
    task_id: z.string(),
    step_no: z.int().min(1),
    used_steps: z.int().min(0),
    max_steps: z.int().min(1),
    status: GetAnalysisAutonomousTask200Response.shape.status,
  }),
  z.strictObject({
    type: z.literal('step_completed'),
    task: GetAnalysisAutonomousTask200Response,
    step: stepSchema,
  }),
  z.strictObject({
    type: z.literal('done'),
    stop_reason: stopReasonSchema,
    task: GetAnalysisAutonomousTask200Response,
  }),
  z.strictObject({
    type: z.literal('error'),
    status_code: z.int().min(400).max(599),
    error: errorPayloadSchema,
    task: GetAnalysisAutonomousTask200Response.nullable().optional(),
  }),
])

export type AutonomousStreamFrame =
  | { type: 'task_snapshot'; task: AutonomousTaskItem }
  | {
      type: 'step_started'
      task_id: string
      step_no: number
      used_steps: number
      max_steps: number
      status: AutonomousTaskItem['status']
    }
  | { type: 'step_completed'; task: AutonomousTaskItem; step: AutonomousStepItem }
  | { type: 'done'; stop_reason: AutonomousStreamStopReason; task: AutonomousTaskItem }
  | { type: 'error'; status_code: number; error: ErrorResponse; task?: AutonomousTaskItem | null }

export interface AutonomousLivePreviewControls {
  startStream: () => void
  pause: () => void
  resume: () => void
  stop: () => void
  undo: () => void
  applyDraft: () => void
}

export interface AutonomousLivePreviewState {
  task: AutonomousTaskItem
  streaming: boolean
  activeStepNo: number | null
  stopReason: AutonomousStreamStopReason | null
  mutating: boolean
  canExecute: boolean
  canApplyDraft: boolean
  hasCompletedStep: boolean
  controls: AutonomousLivePreviewControls
}

export interface StreamAutonomousTaskOptions {
  taskId: string
  body?: StreamAutonomousTaskRequest
  signal?: AbortSignal
  fetchStream?: typeof sessionManager.apiStreamFetch
  onSnapshot?: (task: AutonomousTaskItem) => void
  onStepStarted?: (frame: Extract<AutonomousStreamFrame, { type: 'step_started' }>) => void
  onStepCompleted?: (task: AutonomousTaskItem, step: AutonomousStepItem) => void
  onDone?: (stopReason: AutonomousStreamStopReason, task: AutonomousTaskItem) => void
  onErrorFrame?: (statusCode: number, error: ErrorResponse, task?: AutonomousTaskItem | null) => void
}

async function* readNdjsonLines(body: ReadableStream<Uint8Array>, signal?: AbortSignal): AsyncGenerator<string> {
  const reader = body.getReader()
  const decoder = new TextDecoder('utf-8', { fatal: true })
  let pending = ''
  const aborted = signal
    ? new Promise<never>((_, reject) => {
        const onAbort = () => {
          const reason: unknown = signal.reason
          reject(reason instanceof Error ? reason : new DOMException('已中断流式探索', 'AbortError'))
        }
        if (signal.aborted) onAbort()
        else signal.addEventListener('abort', onAbort, { once: true })
      })
    : null
  aborted?.catch(() => undefined)
  try {
    for (;;) {
      signal?.throwIfAborted()
      const readPromise = reader.read()
      const { done, value } = aborted ? await Promise.race([readPromise, aborted]) : await readPromise
      if (done) break
      const chunk = decoder.decode(value, { stream: true })
      let start = 0
      for (let end = chunk.indexOf('\n'); end >= 0; end = chunk.indexOf('\n', start)) {
        const line = (pending + chunk.slice(start, end)).trim()
        pending = ''
        start = end + 1
        if (line) yield line
      }
      pending += chunk.slice(start)
    }
    const tail = (pending + decoder.decode()).trim()
    if (tail) yield tail
  } finally {
    reader.releaseLock()
  }
}

function toApiError(status: number, raw: unknown): ApiError {
  if (raw && typeof raw === 'object') {
    const obj = raw as Record<string, unknown>
    const code: ErrorCode = typeof obj.code === 'string' ? (obj.code as ErrorCode) : 'INTERNAL_ERROR'
    const message = typeof obj.message === 'string' && obj.message.trim() ? obj.message : '自主探索流式请求失败'
    const detail = obj.detail && typeof obj.detail === 'object' ? (obj.detail as ErrorResponse['detail']) : null
    return new ApiError(status, { code, message, detail })
  }
  return new ApiError(status, {
    code: 'INTERNAL_ERROR',
    message: '自主探索流式请求失败',
    detail: null,
  })
}

export async function streamAutonomousTaskSteps(options: StreamAutonomousTaskOptions): Promise<{
  lastTask: AutonomousTaskItem | null
  stopReason: AutonomousStreamStopReason | null
}> {
  const fetcher = options.fetchStream ?? sessionManager.apiStreamFetch.bind(sessionManager)
  const url = getStreamAnalysisAutonomousTaskUrl(options.taskId)
  const response = await fetcher(url, {
    method: 'POST',
    signal: options.signal,
    headers: {
      'Content-Type': 'application/json',
      Accept: AUTONOMOUS_STREAM_MEDIA_TYPE,
    },
    body: JSON.stringify(options.body ?? {}),
  })

  if (!response.ok) {
    let parsed: unknown
    try {
      parsed = await response.json()
    } catch {
      parsed = undefined
    }
    throw toApiError(response.status, parsed)
  }

  if (!response.body) {
    throw new Error('服务端未返回自主探索实时流')
  }

  let lastTask: AutonomousTaskItem | null = null
  let stopReason: AutonomousStreamStopReason | null = null
  let receivedTerminalFrame = false

  for await (const rawLine of readNdjsonLines(response.body, options.signal)) {
    let jsonObj: unknown
    try {
      jsonObj = JSON.parse(rawLine)
    } catch {
      throw new Error('自主探索实时流帧解析失败')
    }
    const frame = autonomousFrameSchema.parse(jsonObj) as AutonomousStreamFrame
    switch (frame.type) {
      case 'task_snapshot':
        lastTask = frame.task
        options.onSnapshot?.(frame.task)
        break
      case 'step_started':
        options.onStepStarted?.(frame)
        break
      case 'step_completed':
        lastTask = frame.task
        options.onStepCompleted?.(frame.task, frame.step)
        break
      case 'done':
        receivedTerminalFrame = true
        lastTask = frame.task
        stopReason = frame.stop_reason
        options.onDone?.(frame.stop_reason, frame.task)
        break
      case 'error':
        receivedTerminalFrame = true
        if (frame.task) lastTask = frame.task
        options.onErrorFrame?.(frame.status_code, frame.error, frame.task)
        break
    }
  }

  if (!receivedTerminalFrame && !options.signal?.aborted) {
    throw new AutonomousStreamTruncatedError()
  }

  return { lastTask, stopReason }
}

export function extractWorkingPlan(task: AutonomousTaskItem | null | undefined): Plan | null {
  if (!task || typeof task.working_plan_json !== 'object') return null
  const raw = task.working_plan_json as Record<string, unknown>
  if (!Array.isArray(raw.nodes) || !Array.isArray(raw.edges)) return null
  return {
    schema_version: 2,
    nodes: raw.nodes as Plan['nodes'],
    edges: raw.edges as Plan['edges'],
    ...(raw.positions && typeof raw.positions === 'object' ? { positions: raw.positions as Plan['positions'] } : {}),
    ...(Array.isArray(raw.groups) ? { groups: raw.groups as Plan['groups'] } : {}),
  }
}

export function buildAutonomousNodeProgress(
  task: AutonomousTaskItem | null | undefined,
  options: { streaming: boolean; activeStepNo: number | null },
): NodeStatus[] {
  if (!task) return []
  const byNode = new Map<string, NodeStatus>()
  const steps = task.steps ?? []

  for (const step of steps) {
    if (step.status !== 'completed') continue
    const ev: Record<string, unknown> = step.evidence_json
    const addedNodeId = typeof ev.added_node_id === 'string' && ev.added_node_id.trim() ? ev.added_node_id.trim() : null
    if (!addedNodeId) continue
    if (step.nodes_executed === true) {
      byNode.set(addedNodeId, { node_id: addedNodeId, state: 'succeeded', duration_ms: 0 })
    } else if (step.execution_status === 'failed') {
      byNode.set(addedNodeId, { node_id: addedNodeId, state: 'failed', duration_ms: 0 })
    } else if (step.execution_status === 'cancelled') {
      byNode.set(addedNodeId, { node_id: addedNodeId, state: 'cancelled', duration_ms: 0 })
    }
  }

  if (options.streaming && task.status === 'running') {
    const workingPlan = extractWorkingPlan(task)
    const frontierNode = workingPlan?.nodes.at(-1)
    if (frontierNode && !byNode.has(frontierNode.id)) {
      byNode.set(frontierNode.id, { node_id: frontierNode.id, state: 'running', duration_ms: 0 })
    } else if (frontierNode) {
      // 当流正在为下游推演下一步时，高亮前沿节点为运行中以给画布提供即时动态反馈
      byNode.set(frontierNode.id, { node_id: frontierNode.id, state: 'running', duration_ms: 0 })
    }
  }

  return Array.from(byNode.values())
}

export const STREAM_STOP_REASON_LABELS: Readonly<Record<AutonomousStreamStopReason, string>> = {
  completed: '模型已完成本轮自主探索',
  paused: '已响应人工暂停，后续步骤已冻结',
  stopped: '已响应人工终止，工作副本与轨迹已保留',
  budget_exhausted: '步数或 Token 预算已用尽，已自动停止',
  stream_step_limit: '已达到本次流式推进步数上限',
  clarification_required: '需补充明确字段或条件后再继续',
  failed: '自主探索执行失败，已停止后续步骤',
  conflict: '任务状态发生并发变更，已停止当前流推进',
  cancelled: '流式推进已中止',
}
