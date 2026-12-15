import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { z } from 'zod'
import type {
  AnalysisResult,
  DraftPreview,
  ErrorResponse,
  NodeResult,
  NodeStatus,
  Plan,
  Run,
} from '@/api/generated/model'
import {
  cancelAnalysisRun,
  getAnalysisRun,
  getExecuteAnalysisCanvasUrl,
  getPreviewAnalysisDraftUrl,
} from '@/api/generated/react-query/analysis/analysis'
import {
  ExecuteAnalysisCanvas200Response,
  ExecuteAnalysisCanvasDefaultResponse,
  GetAnalysisRun200Response,
} from '@/api/generated/zod/analysis/analysis.zod'
import { ApiError } from '@/lib/api-client'
import { sessionManager } from '@/lib/session-manager'
import { address, safeAncestors } from './model'
import type { Catalogue } from './schema'

export const stateLabels = {
  queued: '等待中',
  running: '运行中',
  succeeded: '已完成',
  failed: '失败',
  cancelled: '已取消',
  skipped: '已跳过',
}

interface Flight {
  id: string
  session: number
  controller: AbortController
  plan: Plan
  finished: boolean
  timer?: number
  stream?: Promise<unknown>
}

export type ExecuteCanvasBody = Run

export const DEFAULT_USE_CACHE = true

export function buildExecuteCanvasBody(
  body: ExecuteCanvasBody,
  useCache: boolean = DEFAULT_USE_CACHE,
): ExecuteCanvasBody {
  return {
    ...body,
    use_cache: body.use_cache ?? useCache,
  }
}

interface RunTransport {
  execute: (canvasId: string, body: ExecuteCanvasBody) => Promise<AnalysisResult>
  preview: (body: DraftPreview) => Promise<AnalysisResult>
}

type OnNode = (runId: string, node: NodeResult) => void

const mediaType = 'application/x-ndjson'
const frameSchema = z.discriminatedUnion('type', [
  z.strictObject({
    type: z.literal('port'),
    run_id: z.uuid(),
    node: ExecuteAnalysisCanvas200Response.shape.nodes.element,
  }),
  z.strictObject({
    type: z.literal('done'),
    run_id: z.uuid(),
    status: GetAnalysisRun200Response,
    candidate: z.boolean(),
    ports: z.array(z.strictObject({ node_id: z.string(), port: z.string(), evidence: z.string().nullable() })),
  }),
  z.strictObject({
    type: z.literal('error'),
    run_id: z.uuid(),
    status_code: z.int(),
    error: ExecuteAnalysisCanvasDefaultResponse.extend({ detail: z.record(z.string(), z.json()).nullish() }),
  }),
])

async function* lines(body: ReadableStream<Uint8Array>, signal: AbortSignal) {
  const reader = body.getReader()
  const decoder = new TextDecoder('utf-8', { fatal: true })
  let pending = ''
  const aborted = new Promise<never>((_, reject) => {
    const onAbort = () => {
      const reason: unknown = signal.reason
      reject(reason instanceof Error ? reason : new DOMException('已取消运行', 'AbortError'))
    }
    if (signal.aborted) onAbort()
    else signal.addEventListener('abort', onAbort, { once: true })
  })
  // 防止无人捕获的 abort rejection 触发未处理异常
  aborted.catch(() => undefined)
  try {
    for (;;) {
      signal.throwIfAborted()
      const { done, value } = await Promise.race([reader.read(), aborted])
      if (done) break
      const chunk = decoder.decode(value, { stream: true })
      let start = 0
      for (let end = chunk.indexOf('\n'); end >= 0; end = chunk.indexOf('\n', start)) {
        yield pending + chunk.slice(start, end)
        pending = ''
        start = end + 1
      }
      pending += chunk.slice(start)
    }
    if (pending + decoder.decode()) throw new Error('运行结果传输不完整')
  } finally {
    reader.releaseLock()
  }
}

async function receive(
  flight: Flight,
  url: string,
  body: ExecuteCanvasBody | DraftPreview,
  candidate: boolean,
  target: string | undefined,
  onNode: OnNode,
  specs?: Catalogue,
): Promise<AnalysisResult> {
  if ((body.run_id !== undefined && body.run_id !== flight.id) || (body.node_id ?? undefined) !== target)
    throw new Error('运行请求与当前目标不一致')
  const response = await sessionManager.apiStreamFetch(url, {
    method: 'POST',
    signal: flight.controller.signal,
    headers: { 'Content-Type': 'application/json', Accept: mediaType },
    body: JSON.stringify({ ...body, run_id: flight.id }),
  })
  if (response.headers.get('Content-Type')?.split(';')[0] !== mediaType || !response.body)
    throw new Error('运行结果响应类型无效')
  const plan = flight.plan
  const scope = target ? safeAncestors(plan, target) : plan.nodes
  const expected = new Set<string>()
  for (const node of scope) {
    if (target && node.id !== target) {
      for (const edge of plan.edges)
        if (edge.source === node.id && scope.some((n) => n.id === edge.target))
          expected.add(address(node.id, edge.source_port))
    } else {
      const catalogOutputs = specs?.[node.type]?.outputs.map((p) => p.name)
      const fallbackOutputs = node.type === 'split' ? ['matched', 'unmatched'] : ['output']
      const ports = body.port ? [body.port] : catalogOutputs?.length ? catalogOutputs : fallbackOutputs
      for (const port of ports) expected.add(address(node.id, port))
    }
  }
  const ports = new Map<string, NodeResult>()
  let result: AnalysisResult | undefined
  for await (const line of lines(response.body, flight.controller.signal)) {
    flight.controller.signal.throwIfAborted()
    const parsed = frameSchema.safeParse(JSON.parse(line))
    if (!parsed.success || result || parsed.data.run_id !== flight.id) throw new Error('运行帧与本次请求不一致')
    const frame = parsed.data
    if (frame.type === 'error') throw new ApiError(frame.status_code, frame.error as ErrorResponse)
    if (frame.type === 'port') {
      const node = frame.node
      const key = address(node.node_id, node.port)
      if (node.evidence != null || !expected.delete(key)) throw new Error('运行端口无效或重复')
      ports.set(key, node)
      onNode(flight.id, node)
      continue
    }
    if (
      expected.size ||
      frame.status.run_id !== flight.id ||
      frame.status.state !== 'succeeded' ||
      frame.candidate !== candidate
    )
      throw new Error('运行终态与本次请求不一致')
    const nodes = frame.ports.map(({ node_id, port, evidence }) => {
      const key = address(node_id, port)
      const node = ports.get(key)
      if (!node || (candidate && evidence !== null)) throw new Error('运行端口凭据无效')
      ports.delete(key)
      return { ...node, evidence }
    })
    if (ports.size) throw new Error('运行端口清单不完整')
    result = { nodes, status: frame.status }
  }
  if (!result) throw new Error('运行结果缺少终态')
  return result
}

// 浏览器只提交一次运算。轮询只读状态，逐端口数据和成功凭据均来自同一执行请求。
export function useCanvasRun(plan: Plan, specs?: Catalogue) {
  const active = useRef<Flight | null>(null)
  const cancelling = useRef(new Set<Flight>())
  const specsRef = useRef(specs)
  useLayoutEffect(() => {
    specsRef.current = specs
  }, [specs])
  const last = useRef<string | null>(null)
  const [progress, setProgress] = useState<{ plan: Plan; nodes: NodeStatus[] }>()
  const [running, setRunning] = useState(false)
  const [isCancelling, setIsCancelling] = useState(false)
  const [warning, setWarning] = useState('')
  useEffect(() => {
    const flight = active.current
    if (flight && flight.plan !== plan) {
      active.current = null
      window.clearTimeout(flight.timer)
      flight.controller.abort()
      setRunning(false)
      setWarning('')
      setProgress(undefined)
    }
  }, [plan])
  useEffect(
    () => () => {
      window.clearTimeout(active.current?.timer)
      active.current?.controller.abort()
      active.current = null
      for (const flight of cancelling.current) flight.controller.abort()
      cancelling.current.clear()
      last.current = null
    },
    [],
  )

  async function start(
    snapshot: Plan,
    target: string | undefined,
    request: (id: string, stream: RunTransport) => Promise<AnalysisResult>,
    onNode?: OnNode,
    preparedRunId?: string,
  ) {
    if (cancelling.current.size > 0) {
      throw new Error('正在取消上一次运行，请稍候再试')
    }
    const flight: Flight = {
      id: preparedRunId ?? crypto.randomUUID(),
      session: sessionManager.store.getState().sessionVersion,
      controller: new AbortController(),
      plan: snapshot,
      finished: false,
    }
    const scope = target ? safeAncestors(snapshot, target) : snapshot.nodes
    window.clearTimeout(active.current?.timer)
    active.current?.controller.abort()
    active.current = flight
    last.current = flight.id
    setRunning(true)
    setWarning('')
    setProgress({ plan: snapshot, nodes: scope.map((n) => ({ node_id: n.id, state: 'queued', duration_ms: 0 })) })
    const current = () => active.current === flight && flight.session === sessionManager.store.getState().sessionVersion
    const publish: OnNode = (id, node) => {
      if (current()) onNode?.(id, node)
    }
    async function poll() {
      if (!current()) return
      try {
        const response = await getAnalysisRun(flight.id, { signal: flight.controller.signal })
        if (!current()) return
        if (response.status !== 200 || response.data.run_id !== flight.id) throw new Error('运行状态无效')
        if (response.data.nodes.length) setProgress({ plan: snapshot, nodes: response.data.nodes })
        if (!['running', 'queued'].includes(response.data.state)) return
      } catch (error) {
        if (!current()) return
        // 执行请求可能仍在登记运行编号。
        if (!(error instanceof ApiError && error.code === 'NOT_FOUND')) {
          setWarning('无法读取节点状态，请等待运行结果。')
          return
        }
      }
      flight.timer = window.setTimeout(() => void poll(), 200)
    }
    flight.timer = window.setTimeout(() => void poll(), 120)
    try {
      const result = await request(flight.id, {
        execute: (id, body) => {
          const p = receive(flight, getExecuteAnalysisCanvasUrl(id), body, false, target, publish, specsRef.current)
          flight.stream = p
          return p
        },
        preview: (body) => {
          const p = receive(flight, getPreviewAnalysisDraftUrl(), body, true, target, publish, specsRef.current)
          flight.stream = p
          return p
        },
      })
      if (!current()) return
      if (result.status?.run_id !== flight.id || result.status.state !== 'succeeded') throw new Error('运行终态不一致')
      setProgress({ plan: snapshot, nodes: result.status.nodes })
      return result
    } catch (error) {
      if (!current()) return
      const parsed = GetAnalysisRun200Response.safeParse(error instanceof ApiError && error.detail?.status)
      setProgress(
        parsed.success && parsed.data.run_id === flight.id ? { plan: snapshot, nodes: parsed.data.nodes } : undefined,
      )
      throw error
    } finally {
      flight.finished = true
      window.clearTimeout(flight.timer)
      flight.controller.abort()
      if (active.current === flight) {
        active.current = null
        setRunning(false)
        setWarning('')
      }
    }
  }

  async function cancel() {
    const flight = active.current
    if (!flight) return
    active.current = null
    window.clearTimeout(flight.timer)
    setRunning(false)
    setProgress(undefined)
    setWarning('')
    cancelling.current.add(flight)
    setIsCancelling(true)
    const sameSession = () => flight.session === sessionManager.store.getState().sessionVersion
    try {
      // 取消请求可能先于运行登记到达。短暂重试，避免未送达的执行请求导致无限轮询。
      for (let attempt = 0; attempt < 30; attempt++) {
        if (flight.finished || flight.controller.signal.aborted || !sameSession()) return
        try {
          await cancelAnalysisRun(flight.id, { signal: flight.controller.signal })
          return
        } catch (error) {
          if (!(error instanceof ApiError && error.code === 'NOT_FOUND')) break
          await new Promise((resolve) => window.setTimeout(resolve, 100))
        }
      }
      if (!flight.finished && last.current === flight.id && sameSession())
        setWarning('取消请求未送达，分析可能仍在运行。')
    } finally {
      flight.controller.abort()
      if (flight.stream) {
        await flight.stream.catch(() => undefined)
      }
      cancelling.current.delete(flight)
      if (cancelling.current.size === 0) setIsCancelling(false)
    }
  }
  return {
    start,
    running,
    cancelling: isCancelling,
    cancel,
    warning,
    nodes: progress?.plan === plan ? progress.nodes : [],
  }
}
