import { act, renderHook } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { AnalysisResult, Plan } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { cancelAnalysisRun, getAnalysisRun } from '@/api/generated/react-query/analysis/analysis'
import { ApiError } from '@/lib/api-client'
import { sessionManager } from '@/lib/session-manager'
import { catalogue } from './schema'
import { useCanvasRun } from './run'

vi.mock('@/api/generated/react-query/analysis/analysis', async (original) => ({
  ...(await original<typeof import('@/api/generated/react-query/analysis/analysis')>()),
  getAnalysisRun: vi.fn(),
  cancelAnalysisRun: vi.fn(),
}))

const plan: Plan = {
  schema_version: 2,
  nodes: [...responseExamples.getAnalysisCanvas['200'].definition.nodes],
  edges: [],
}
afterEach(() => {
  vi.useRealTimers()
  vi.resetAllMocks()
  vi.restoreAllMocks()
  sessionManager.store.getState().reset()
})

it('轮询展示节点状态，取消立即解除锁定，迟到结果不会覆盖新一轮', async () => {
  vi.useFakeTimers()
  const { result } = renderHook(() => useCanvasRun(plan))
  let resolve!: (value: AnalysisResult) => void
  const delayed = new Promise<AnalysisResult>((done) => {
    resolve = done
  })
  let first = ''
  let old: Promise<AnalysisResult | undefined> | undefined
  act(() => {
    old = result.current.start(plan, undefined, (id) => {
      first = id
      return delayed
    })
  })
  expect(result.current.nodes[0]?.state).toBe('queued')
  const running = {
    run_id: first,
    state: 'running' as const,
    nodes: [{ node_id: 'root', state: 'running' as const, duration_ms: 5 }],
  }
  vi.mocked(getAnalysisRun).mockResolvedValue({ status: 200, data: running, headers: new Headers() })
  vi.mocked(cancelAnalysisRun).mockResolvedValue({ status: 200, data: running, headers: new Headers() })
  await act(async () => {
    await vi.advanceTimersByTimeAsync(150)
  })
  expect(result.current.nodes[0]?.state).toBe('running')
  await act(async () => {
    await result.current.cancel()
  })
  expect(result.current.running).toBe(false)
  expect(vi.mocked(cancelAnalysisRun).mock.calls.map(([id]) => id)).toEqual([first])
  expect(vi.mocked(cancelAnalysisRun).mock.calls[0]?.[1]?.signal).toBeInstanceOf(AbortSignal)
  await act(async () => {
    await result.current.start(plan, undefined, (run_id) =>
      Promise.resolve({
        nodes: [],
        status: { run_id, state: 'succeeded', nodes: [{ node_id: 'root', state: 'succeeded', duration_ms: 90 }] },
      }),
    )
    resolve({ nodes: [], status: { run_id: first, state: 'succeeded', nodes: [] } })
    expect(await old).toBeUndefined()
  })
  expect(result.current.nodes[0]?.duration_ms).toBe(90)
  expect(vi.mocked(getAnalysisRun)).toHaveBeenCalledTimes(1)
})

it('按运行号核对超时节点，换图清除旧状态', async () => {
  const { result, rerender } = renderHook((current: Plan) => useCanvasRun(current), { initialProps: plan })
  await act(async () => {
    await expect(
      result.current.start(plan, undefined, (run_id) =>
        Promise.reject(
          new ApiError(422, {
            code: 'ANALYSIS_TIMEOUT',
            message: '运行超时',
            detail: {
              status: {
                run_id,
                state: 'failed',
                error_code: 'ANALYSIS_TIMEOUT',
                nodes: [{ node_id: 'root', state: 'failed', duration_ms: 1000, error_code: 'ANALYSIS_TIMEOUT' }],
              },
            },
          }),
        ),
      ),
    ).rejects.toThrow('运行超时')
  })
  expect(result.current.nodes[0]?.error_code).toBe('ANALYSIS_TIMEOUT')
  rerender({ ...plan })
  expect(result.current.nodes).toHaveLength(0)
})

const sample = {
  node_id: 'root',
  port: 'output',
  columns: { name: 'String' },
  rows: [{ name: '部门' }],
  suppressed: false,
  small_groups: 0,
  min_group_size: 5,
  dimensions: ['name'],
  schema_only: false,
  protected_display: null,
  row_count: 1,
  truncated: false,
  cache_hit: false,
}
const line = (value: unknown) => new TextEncoder().encode(JSON.stringify(value) + '\n')
const success = (run_id: string, candidate: boolean) => ({
  type: 'done',
  run_id,
  candidate,
  status: { run_id, state: 'succeeded', nodes: [{ node_id: 'root', state: 'succeeded', duration_ms: 20 }] },
  ports: [{ node_id: 'root', port: 'output', evidence: null }],
})
function openStream() {
  let controller!: ReadableStreamDefaultController<Uint8Array>
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      controller = c
    },
  })
  vi.spyOn(sessionManager, 'apiStreamFetch').mockResolvedValueOnce(
    new Response(body, { headers: { 'Content-Type': 'application/x-ndjson' } }),
  )
  return controller
}

it('预检编号贯穿正式 POST、轮询、逐端口回调和终态，分块中文可提前显示', async () => {
  vi.useFakeTimers()
  const { result } = renderHook(() => useCanvasRun(plan))
  const run_id = crypto.randomUUID()
  const received = vi.fn()
  const channel = openStream()
  const done = success(run_id, false)
  let work!: Promise<AnalysisResult | undefined>
  vi.mocked(getAnalysisRun).mockResolvedValue({
    status: 200,
    data: { run_id, state: 'running', nodes: [] },
    headers: new Headers(),
  })
  await act(async () => {
    work = result.current.start(
      plan,
      undefined,
      (id, transport) => {
        expect(id).toBe(run_id)
        return transport.execute('canvas', { version: 1, run_id: id })
      },
      received,
      run_id,
    )
    const data = line({ type: 'port', run_id, node: sample })
    const split = data.indexOf(0xe9) + 1
    channel.enqueue(data.slice(0, split))
    channel.enqueue(data.slice(split))
    await vi.advanceTimersByTimeAsync(150)
  })
  expect(sessionManager.apiStreamFetch).toHaveBeenCalledTimes(1)
  expect(sessionManager.apiStreamFetch).toHaveBeenCalledWith(
    '/api/v1/tenant/analysis/canvases/canvas/execute',
    expect.objectContaining({
      body: JSON.stringify({ version: 1, run_id }),
      method: 'POST',
      headers: { Accept: 'application/x-ndjson', 'Content-Type': 'application/json' },
    }),
  )
  expect(vi.mocked(getAnalysisRun).mock.calls.map(([id]) => id)).toEqual([run_id])
  expect(vi.mocked(getAnalysisRun).mock.calls[0]?.[1]?.signal).toBeInstanceOf(AbortSignal)
  expect(received).toHaveBeenCalledWith(run_id, sample)
  expect(result.current.running).toBe(true)
  await act(async () => {
    channel.enqueue(line(done))
    channel.close()
    expect(await work).toEqual({ status: done.status, nodes: [{ ...sample, evidence: null }] })
  })
  expect(received).toHaveBeenCalledTimes(1)
})

it('未预检时生成一次编号，候选端口沿用此编号，取消后丢弃旧请求的后续帧', async () => {
  const { result } = renderHook(() => useCanvasRun(plan))
  const old = openStream()
  const receive = vi.fn()
  let previous!: Promise<AnalysisResult | undefined>
  let first = ''
  act(() => {
    previous = result.current.start(
      plan,
      undefined,
      (run_id, stream) => {
        first = run_id
        return stream.execute('canvas', { version: 1 })
      },
      receive,
    )
  })
  await act(async () => {
    await result.current.cancel()
  })
  expect(vi.mocked(cancelAnalysisRun).mock.calls.map(([id]) => id)).toEqual([first])
  expect(vi.mocked(cancelAnalysisRun).mock.calls[0]?.[1]?.signal).toBeInstanceOf(AbortSignal)
  const next = openStream()
  await act(async () => {
    const current = result.current.start(
      plan,
      'root',
      (run_id, stream) => {
        expect(run_id).not.toBe(first)
        next.enqueue(line({ type: 'port', run_id, node: sample }))
        next.enqueue(line(success(run_id, true)))
        next.close()
        return stream.preview({
          run_id,
          node_id: 'root',
          port: 'output',
          dataset_versions: {},
          definition: { ...plan, nodes: plan.nodes.map((n) => ({ ...n, config: { ...n.config } })) },
        })
      },
      receive,
    )
    old.enqueue(line({ type: 'port', run_id: first, node: sample }))
    old.enqueue(line(success(first, false)))
    old.close()
    expect(await previous).toBeUndefined()
    const finished = await current
    expect(receive).toHaveBeenCalledTimes(1)
    expect(receive).toHaveBeenCalledWith(finished?.status?.run_id, sample)
    const [url, init] = vi.mocked(sessionManager.apiStreamFetch).mock.calls.at(-1) ?? []
    expect(url).toBe('/api/v1/tenant/analysis/draft/preview')
    expect(init?.body).toContain(String(finished?.status?.run_id))
  })
})

it('切换会话后忽略旧流的端口和终帧，不以新会话轮询或取消旧运行', async () => {
  vi.useFakeTimers()
  const { result } = renderHook(() => useCanvasRun(plan))
  const channel = openStream()
  const run_id = crypto.randomUUID()
  const receive = vi.fn()
  await act(async () => {
    const work = result.current.start(
      plan,
      undefined,
      (id, stream) => stream.execute('canvas', { version: 1, run_id: id }),
      receive,
      run_id,
    )
    sessionManager.store.getState().bumpSessionVersion()
    await vi.advanceTimersByTimeAsync(150)
    channel.enqueue(line({ type: 'port', run_id, node: sample }))
    channel.enqueue(line(success(run_id, false)))
    channel.close()
    expect(await work).toBeUndefined()
  })
  expect(receive).not.toHaveBeenCalled()
  expect(getAnalysisRun).not.toHaveBeenCalled()
  expect(cancelAnalysisRun).not.toHaveBeenCalled()
  expect(result.current.running).toBe(false)
})

it('定点运行只接收连向目标的分流端口，成功终帧的凭据不会回写进度回调', async () => {
  const graph: Plan = {
    ...plan,
    nodes: [
      ...plan.nodes,
      { id: 'split', type: 'split', config_version: 1, config: { column: 'name', parameter: 'choice' } },
      {
        id: 'agg',
        type: 'aggregate',
        config_version: 1,
        config: { groups: [], measures: [{ op: 'count', alias: 'total' }] },
      },
    ],
    edges: [
      { id: 'a', source: 'root', target: 'split', source_port: 'output', target_port: 'main', ordinal: 0 },
      { id: 'b', source: 'split', target: 'agg', source_port: 'matched', target_port: 'main', ordinal: 0 },
    ],
  }
  const { result } = renderHook(() => useCanvasRun(graph))
  const received = vi.fn()
  const channel = openStream()
  await act(async () => {
    const done = await result.current.start(
      graph,
      'agg',
      (run_id, stream) => {
        const nodes = [
          sample,
          { ...sample, node_id: 'split', port: 'matched' },
          { ...sample, node_id: 'agg', row_count: null, truncated: null },
        ]
        for (const node of nodes) channel.enqueue(line({ type: 'port', run_id, node }))
        channel.enqueue(
          line({
            ...success(run_id, false),
            status: {
              run_id,
              state: 'succeeded',
              nodes: nodes.map(({ node_id }) => ({ node_id, state: 'succeeded', duration_ms: 42 })),
            },
            ports: nodes.map(({ node_id, port }) => ({
              node_id,
              port,
              evidence: node_id === 'agg' ? 'receipt' : null,
            })),
          }),
        )
        channel.close()
        return stream.execute('canvas', { version: 1, node_id: 'agg', port: 'output', run_id })
      },
      received,
    )
    expect(received).toHaveBeenCalledTimes(3)
    expect(received.mock.calls.at(-1)?.[1]).not.toHaveProperty('evidence')
    expect(done?.nodes.map((n) => n.evidence)).toEqual([null, null, 'receipt'])
  })
})

it.each(['异轮', '旁支', '错误端口', '重复', '提前凭据', '缺失终态', '终态后追加', '失败'])(
  '拒绝无效流或失败终态，%s',
  async (kind) => {
    const { result } = renderHook(() => useCanvasRun(plan))
    const channel = openStream()
    const received = vi.fn()
    await act(async () => {
      const pending = result.current.start(
        plan,
        undefined,
        (run_id, stream) => {
          const node = {
            ...sample,
            node_id: kind === '旁支' ? 'other' : 'root',
            port: kind === '错误端口' ? 'other' : 'output',
            evidence: kind === '提前凭据' ? 'invalid' : undefined,
          }
          const port = line({ type: 'port', run_id: kind === '异轮' ? crypto.randomUUID() : run_id, node })
          channel.enqueue(port)
          if (kind === '重复') channel.enqueue(port)
          if (kind === '失败')
            channel.enqueue(
              line({
                type: 'error',
                run_id,
                status_code: 422,
                error: { code: 'ANALYSIS_TIMEOUT', message: '运行超时' },
              }),
            )
          else if (kind !== '缺失终态') channel.enqueue(line(success(run_id, false)))
          if (kind === '终态后追加') channel.enqueue(port)
          channel.close()
          return stream.execute('canvas', { version: 1 })
        },
        received,
      )
      if (kind === '失败') await expect(pending).rejects.toMatchObject({ code: 'ANALYSIS_TIMEOUT' })
      else await expect(pending).rejects.toThrow()
    })
    expect(received).toHaveBeenCalledTimes(['异轮', '旁支', '错误端口', '提前凭据'].includes(kind) ? 0 : 1)
    expect(result.current.running).toBe(false)
  },
)

it('运行号尚未登记时取消，卸载立即终止原流并停止重试', async () => {
  vi.useFakeTimers()
  const { result, unmount } = renderHook(() => useCanvasRun(plan))
  const stream = openStream()
  vi.mocked(cancelAnalysisRun).mockRejectedValue(new ApiError(404, { code: 'NOT_FOUND', message: '尚未登记' }))
  let work!: Promise<AnalysisResult | undefined>
  act(() => {
    work = result.current.start(plan, undefined, (_id, transport) => transport.execute('canvas', { version: 1 }))
  })
  const signal = vi.mocked(sessionManager.apiStreamFetch).mock.calls[0]?.[1]?.signal
  let cancelling!: Promise<void>
  await act(async () => {
    cancelling = result.current.cancel()
    await vi.advanceTimersByTimeAsync(150)
  })
  expect(cancelAnalysisRun).toHaveBeenCalledTimes(2)
  expect(vi.mocked(cancelAnalysisRun).mock.calls[0]?.[1]?.signal).toBe(signal)
  unmount()
  expect(signal?.aborted).toBe(true)
  await vi.advanceTimersByTimeAsync(500)
  stream.close()
  await work
  await vi.advanceTimersByTimeAsync(100)
  await cancelling
  expect(signal?.aborted).toBe(true)
  expect(cancelAnalysisRun).toHaveBeenCalledTimes(2)
})

it('持续未登记时重试有上限，停止后提示并中止本次执行', async () => {
  vi.useFakeTimers()
  const { result } = renderHook(() => useCanvasRun(plan))
  const stream = openStream()
  vi.mocked(cancelAnalysisRun).mockRejectedValue(new ApiError(404, { code: 'NOT_FOUND', message: '尚未登记' }))
  let work!: Promise<AnalysisResult | undefined>
  act(() => {
    work = result.current.start(plan, undefined, (_id, transport) => transport.execute('canvas', { version: 1 }))
  })
  const signal = vi.mocked(sessionManager.apiStreamFetch).mock.calls[0]?.[1]?.signal
  await act(async () => {
    const cancelling = result.current.cancel()
    await vi.advanceTimersByTimeAsync(4_000)
    expect(cancelAnalysisRun).toHaveBeenCalledTimes(30)
    await cancelling
  })
  expect(result.current.warning).toContain('分析可能仍在运行')
  expect(signal?.aborted).toBe(true)
  stream.close()
  expect(await work).toBeUndefined()
})

it('取消过渡态 cancelling 完成前禁止立即重跑，服务端取消与流收尾后恢复可运行', async () => {
  const { result } = renderHook(() => useCanvasRun(plan))
  const channel = openStream()
  let resolveCancel!: () => void
  vi.mocked(cancelAnalysisRun).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        resolveCancel = () => {
          resolve({ status: 200, data: { run_id: 'x', state: 'cancelled', nodes: [] }, headers: new Headers() })
        }
      }),
  )
  let work!: Promise<AnalysisResult | undefined>
  act(() => {
    work = result.current.start(plan, undefined, (_id, transport) => transport.execute('canvas', { version: 1 }))
  })
  let cancelPromise!: Promise<void>
  act(() => {
    cancelPromise = result.current.cancel()
  })
  expect(result.current.running).toBe(false)
  expect(result.current.cancelling).toBe(true)
  await expect(
    result.current.start(plan, undefined, (_id, transport) => transport.execute('canvas', { version: 1 })),
  ).rejects.toThrow('正在取消上一次运行')

  await act(async () => {
    resolveCancel()
    channel.close()
    await cancelPromise
    await work
  })
  expect(result.current.cancelling).toBe(false)
})

it('运行流从动态节点目录读取自定义输出端口，不硬编码 output/matched/unmatched', async () => {
  const baseSpecs = catalogue(
    ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items,
  )
  const datasetSpec = baseSpecs.dataset
  if (!datasetSpec) throw new Error('缺少 dataset 规格')
  const customSpecs = {
    ...baseSpecs,
    dataset: {
      ...datasetSpec,
      primary: 'primary_branch',
      outputs: [
        { name: 'primary_branch', label: '主出口', kind: 'table' as const, required: false, multiple: true },
        { name: 'audit_branch', label: '旁路出口', kind: 'table' as const, required: false, multiple: true },
      ],
    },
  }
  const { result } = renderHook(() => useCanvasRun(plan, customSpecs))
  const channel = openStream()
  const received = vi.fn()
  await act(async () => {
    const done = await result.current.start(
      plan,
      undefined,
      (run_id, stream) => {
        const firstNode = { ...sample, port: 'primary_branch' }
        const secondNode = { ...sample, port: 'audit_branch' }
        channel.enqueue(line({ type: 'port', run_id, node: firstNode }))
        channel.enqueue(line({ type: 'port', run_id, node: secondNode }))
        channel.enqueue(
          line({
            type: 'done',
            run_id,
            candidate: false,
            status: { run_id, state: 'succeeded', nodes: [{ node_id: 'root', state: 'succeeded', duration_ms: 5 }] },
            ports: [
              { node_id: 'root', port: 'primary_branch', evidence: null },
              { node_id: 'root', port: 'audit_branch', evidence: null },
            ],
          }),
        )
        channel.close()
        return stream.execute('canvas', { version: 1, run_id })
      },
      received,
    )
    expect(done?.nodes.map((n) => n.port)).toEqual(['primary_branch', 'audit_branch'])
  })
  expect(received).toHaveBeenCalledTimes(2)
})
