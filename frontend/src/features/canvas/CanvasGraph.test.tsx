import { cleanup, render, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, expect, it, vi } from 'vitest'
import { CanvasGraph } from './CanvasGraph'
import { draftOf } from './model'

const { fitView, viewport, bounds } = vi.hoisted(() => ({
  fitView: vi.fn(),
  viewport: { width: 294, height: 262, transform: [12, 90, 0.5] },
  bounds: vi.fn(() => ({ x: 0, y: 0, width: 220, height: 160 })),
}))
vi.mock('@xyflow/react', async (original) => {
  const viewportStore = { getState: () => viewport }
  return {
    ...(await original<typeof import('@xyflow/react')>()),
    ReactFlow: ({ children }: { children: ReactNode }) => children,
    Background: () => null,
    useReactFlow: () => ({ fitView, getNodesBounds: bounds, zoomIn: vi.fn(), zoomOut: vi.fn(), zoomTo: vi.fn() }),
    useReactFlowStoreApi: () => ({ viewportStore }),
    useViewportStore: (selector?: (s: typeof viewport) => unknown) => (selector ? selector(viewport) : viewport.width),
  }
})

afterEach(cleanup)

it('展开节点库后按新高度核对一次，仅调整被裁切的选中节点，普通更新保留手动视图', async () => {
  const props = {
    draft: { ...draftOf(), selected: 'total' },
    specs: {},
    fitRequest: 0,
    results: {},
    progress: [],
    disabled: false,
    edit: vi.fn(),
    select: vi.fn(),
    datasets: [],
    schema: {},
    issues: [],
    drop: vi.fn(),
    configure: vi.fn(),
  }
  const { rerender } = render(<CanvasGraph {...props} />)
  await waitFor(() => {
    expect(fitView).toHaveBeenCalledTimes(1)
  })
  vi.useFakeTimers()
  try {
    fitView.mockClear()
    const request = { id: 'total' }
    rerender(<CanvasGraph {...props} revealRequest={request} />)
    vi.advanceTimersToNextFrame()
    expect(bounds).not.toHaveBeenCalled()
    viewport.height = 118
    vi.advanceTimersToNextFrame()
    expect(bounds).toHaveBeenCalledWith(['total'])
    expect(fitView).toHaveBeenCalledWith(expect.objectContaining({ nodes: [{ id: 'total' }], maxZoom: 0.5 }))
    viewport.height = 100
    rerender(<CanvasGraph {...props} revealRequest={request} results={{}} />)
    vi.advanceTimersByTime(100)
    expect(bounds).toHaveBeenCalledTimes(1)
    viewport.transform = [35, 12, 0.4]
    rerender(<CanvasGraph {...props} revealRequest={{ id: 'total' }} />)
    vi.advanceTimersByTime(100)
    expect(bounds).toHaveBeenCalledTimes(2)
    expect(fitView).toHaveBeenCalledTimes(1)
  } finally {
    vi.useRealTimers()
  }
})

it('侧栏展开或收起导致容器宽度变化时，不误触发 fitView 重置视角', async () => {
  fitView.mockClear()
  viewport.width = 640
  const props = {
    draft: { ...draftOf(), selected: 'total' },
    specs: {},
    fitRequest: 0,
    results: {},
    progress: [],
    disabled: false,
    edit: vi.fn(),
    select: vi.fn(),
    datasets: [],
    schema: {},
    issues: [],
    drop: vi.fn(),
    configure: vi.fn(),
  }
  const { rerender } = render(<CanvasGraph {...props} />)
  await waitFor(() => {
    expect(fitView).toHaveBeenCalledTimes(1)
  })
  fitView.mockClear()
  viewport.width = 960
  rerender(<CanvasGraph {...props} />)
  await new Promise((resolve) => setTimeout(resolve, 30))
  expect(fitView).not.toHaveBeenCalled()
  rerender(<CanvasGraph {...props} fitRequest={1} />)
  await waitFor(() => {
    expect(fitView).toHaveBeenCalledTimes(1)
  })
})
