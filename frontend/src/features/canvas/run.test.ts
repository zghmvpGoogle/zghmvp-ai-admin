import { act, renderHook } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { AnalysisResult, Plan } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { cancelAnalysisRun, getAnalysisRun } from '@/api/generated/react-query/analysis/analysis'
import { ApiError } from '@/lib/api-client'
import { useCanvasRun } from './run'

vi.mock('@/api/generated/react-query/analysis/analysis', () => ({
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
  expect(cancelAnalysisRun).toHaveBeenCalledWith(first)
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
