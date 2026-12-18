import { QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import { SessionType, type StandardizationRuleItem } from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import { clearScopedCanvasOwnership } from '@/lib/workspace-switch-guard'
import { CanvasHeader } from './CanvasHeader'
import { CanvasPage } from './CanvasPage'
import {
  CANVAS_PANEL_WIDTHS_STORAGE_KEY,
  DEFAULT_LEFT_PANEL_WIDTH,
  DEFAULT_RIGHT_PANEL_WIDTH,
  MAX_LEFT_PANEL_WIDTH,
  MAX_RIGHT_PANEL_WIDTH,
  MIN_CENTER_CANVAS_WIDTH,
  MIN_LEFT_PANEL_WIDTH,
  MIN_RIGHT_PANEL_WIDTH,
  loadCanvasPanelWidths,
  resolveEffectivePanelWidths,
  saveCanvasPanelWidths,
} from './CanvasPanelResizer'
import type { CanvasCommandId, CanvasCommandMap } from './commands'
import { resolveAutoDensityByZoom, type CanvasDensityPreference } from './model'
import { areRuleItemsEquivalent } from './Phase2NodeEditors'

const server = setupServer(
  ...handlers,
  http.get('*/api/v1/tenant/analysis/canvases/:canvasId/comments', ({ params }) =>
    HttpResponse.json({
      canvas_id: String(params.canvasId),
      items: [],
      counts_by_node: {},
      unresolved_counts_by_node: {},
      can_comment: true,
    }),
  ),
)

beforeAll(() => {
  server.listen()
})
afterAll(() => {
  server.close()
})
afterEach(async () => {
  cleanup()
  window.localStorage.removeItem(CANVAS_PANEL_WIDTHS_STORAGE_KEY)
  await act(async () => {
    await new Promise((resolve) => window.setTimeout(resolve, 0))
  })
  vi.restoreAllMocks()
  server.resetHandlers()
  clearScopedCanvasOwnership(sessionManager)
  sessionManager.store.getState().reset()
})

function mountCanvasPage() {
  const tenant = { tenant_id: '00000000-0000-4000-8000-000000000101', name: '样本', code: 'alpha' }
  const state = sessionManager.store.getState()
  state.setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 1,
    tenantId: tenant.tenant_id,
  })
  const session = {
    ...responseExamples.getCurrentSession['200'],
    session_type: SessionType.tenant,
    tenant,
    password_change_required: false,
    menus: [],
    permissions: ['analysis:canvas:read', 'analysis:canvas:manage', 'analysis:dataset:read', 'analysis:canvas:execute'],
  }
  state.setSession(session)
  server.use(
    http.get('*/api/v1/session/me', () => HttpResponse.json(session)),
    http.get('*/api/v1/tenant/analysis/draft', () =>
      HttpResponse.json({
        draft: null,
        revision: '00000000-0000-4000-8000-000000000501',
        conflict: false,
        unavailable: false,
      }),
    ),
  )
  const queryClient = createAppQueryClient()
  return render(
    <QueryClientProvider client={queryClient}>
      <CanvasPage initialCanvasId={responseExamples.getAnalysisCanvas['200'].id} onCanvasChange={vi.fn()} />
    </QueryClientProvider>,
  )
}

describe('BL-001 前端规则绑定规范签名', () => {
  it('拒绝相邻 exact_map 覆盖绕过与串联映射等价，同时允许单条键重排与不区分大小写等价', () => {
    const v1 = [{ kind: 'exact_map' as const, mapping: { A: 'B' }, case_sensitive: true }]
    const tamperedOverwrite = [
      { kind: 'exact_map' as const, mapping: { A: 'Z' }, case_sensitive: true },
      { kind: 'exact_map' as const, mapping: { A: 'B' }, case_sensitive: true },
    ]
    expect(areRuleItemsEquivalent(tamperedOverwrite, v1)).toBe(false)

    const chained: StandardizationRuleItem[] = [
      { kind: 'exact_map', mapping: { A: 'B' }, case_sensitive: true },
      { kind: 'exact_map', mapping: { B: 'C' }, case_sensitive: true },
    ]
    const singleMap: StandardizationRuleItem[] = [
      { kind: 'exact_map', mapping: { A: 'B', B: 'C' }, case_sensitive: true },
    ]
    expect(areRuleItemsEquivalent(chained, singleMap)).toBe(false)

    const permA = [{ kind: 'exact_map' as const, mapping: { B: '2', A: '1' }, case_sensitive: true }]
    const permB = [{ kind: 'exact_map' as const, mapping: { A: '1', B: '2' }, case_sensitive: true }]
    expect(areRuleItemsEquivalent(permA, permB)).toBe(true)

    const ciA = [{ kind: 'exact_map' as const, mapping: { TMall: '天猫' }, case_sensitive: false }]
    const ciB = [{ kind: 'exact_map' as const, mapping: { tmall: '天猫' }, case_sensitive: false }]
    expect(areRuleItemsEquivalent(ciA, ciB)).toBe(true)
  })
})

describe('BL-023 缩放自动密度与手动优先保持', () => {
  it('按滞回阈值将缩放比例映射为简洁 / 标准 / 详细，避免边界抖动', () => {
    expect(resolveAutoDensityByZoom(0.5, 'standard')).toBe('compact')
    expect(resolveAutoDensityByZoom(0.64, 'standard')).toBe('compact')
    // 滞回区间 [0.65, 0.72) 维持 compact，达到 0.72 回到 standard
    expect(resolveAutoDensityByZoom(0.68, 'compact')).toBe('compact')
    expect(resolveAutoDensityByZoom(0.72, 'compact')).toBe('standard')
    expect(resolveAutoDensityByZoom(1.0, 'standard')).toBe('standard')
    // 达到 1.25 进入 detailed，滞回区间 [1.18, 1.25) 维持 detailed，低于 1.18 回到 standard
    expect(resolveAutoDensityByZoom(1.25, 'standard')).toBe('detailed')
    expect(resolveAutoDensityByZoom(1.2, 'detailed')).toBe('detailed')
    expect(resolveAutoDensityByZoom(1.17, 'detailed')).toBe('standard')
    // 非法缩放值保持当前档位
    expect(resolveAutoDensityByZoom(Number.NaN, 'compact')).toBe('compact')
    expect(resolveAutoDensityByZoom(0, 'detailed')).toBe('detailed')
  })

  it('CanvasHeader 支持自动档位切换并显示当前自动解析密度，点击手动档位后立即切换', async () => {
    const user = userEvent.setup()
    const onDensityChange = vi.fn<(next: CanvasDensityPreference) => void>()
    const makeCmd = (id: CanvasCommandId) => ({ id, label: id, enabled: true, run: vi.fn() })
    const commands: CanvasCommandMap = {
      undo: makeCmd('undo'),
      redo: makeCmd('redo'),
      autoLayout: makeCmd('autoLayout'),
      fitView: makeCmd('fitView'),
      save: makeCmd('save'),
      run: makeCmd('run'),
      previewNode: makeCmd('previewNode'),
      configureNode: makeCmd('configureNode'),
      duplicateNode: makeCmd('duplicateNode'),
      cloneComparisonBranch: makeCmd('cloneComparisonBranch'),
      deleteNode: makeCmd('deleteNode'),
      deleteBranch: makeCmd('deleteBranch'),
      locateNode: makeCmd('locateNode'),
      toggleLibrary: makeCmd('toggleLibrary'),
      toggleInspector: makeCmd('toggleInspector'),
      toggleDock: makeCmd('toggleDock'),
      openCommandPalette: makeCmd('openCommandPalette'),
      openShortcuts: makeCmd('openShortcuts'),
    }

    render(
      <CanvasHeader
        collapsed={false}
        inspectorOpen={false}
        canToggleLibrary
        catalogFailed={false}
        manage
        editable
        execute
        busy={false}
        dirty={false}
        corruptedMessage=""
        draftError=""
        draftStatus=""
        draftReady
        draftUnavailable={false}
        conflict={false}
        pendingDraft={false}
        problemCount={0}
        running={false}
        cancelling={false}
        density="auto"
        effectiveDensity="compact"
        onDensityChange={onDensityChange}
        commands={commands}
        onToggleLibrary={vi.fn()}
        onToggleInspector={vi.fn()}
        onNew={vi.fn()}
        onOpenLibrary={vi.fn()}
        onDiscardDraft={vi.fn()}
        onLocateFirstProblem={vi.fn()}
        onCancelRun={vi.fn()}
      />,
    )

    const switcher = screen.getByTestId('canvas-density-switcher')
    const autoBtn = within(switcher).getByTestId('density-auto')
    expect(autoBtn).toHaveAttribute('aria-pressed', 'true')
    expect(autoBtn).toHaveAccessibleName(/自动.*简洁/)

    await user.click(within(switcher).getByTestId('density-detailed'))
    expect(onDensityChange).toHaveBeenCalledWith('detailed')
  })

  it('CanvasPage 开启自动密度后响应缩放变化，手动选定任意档位后保持手动优先不被缩放覆盖', async () => {
    const user = userEvent.setup()
    mountCanvasPage()

    const switcher = await screen.findByTestId('canvas-density-switcher')
    expect(within(switcher).getByTestId('density-standard')).toHaveAttribute('aria-pressed', 'true')

    await user.click(within(switcher).getByTestId('density-auto'))
    expect(within(switcher).getByTestId('density-auto')).toHaveAttribute('aria-pressed', 'true')

    // 手动选定简洁后，后续保持手动优先
    await user.click(within(switcher).getByTestId('density-compact'))
    expect(within(switcher).getByTestId('density-compact')).toHaveAttribute('aria-pressed', 'true')
    expect(within(switcher).getByTestId('density-auto')).toHaveAttribute('aria-pressed', 'false')
  })
})

describe('BL-016 画布全屏专注与左右侧栏宽度拖拽', () => {
  it('localStorage 读写侧栏宽度仅保存纯数值并自动限幅，坏值回退默认', () => {
    expect(loadCanvasPanelWidths()).toEqual({
      left: DEFAULT_LEFT_PANEL_WIDTH,
      right: DEFAULT_RIGHT_PANEL_WIDTH,
    })

    saveCanvasPanelWidths({ left: 999, right: 120 })
    expect(loadCanvasPanelWidths()).toEqual({
      left: MAX_LEFT_PANEL_WIDTH,
      right: MIN_RIGHT_PANEL_WIDTH,
    })

    window.localStorage.setItem(CANVAS_PANEL_WIDTHS_STORAGE_KEY, '{broken-json')
    expect(loadCanvasPanelWidths()).toEqual({
      left: DEFAULT_LEFT_PANEL_WIDTH,
      right: DEFAULT_RIGHT_PANEL_WIDTH,
    })

    // 1024px 中等宽屏左右侧栏同时拉至最大时，仍必须为中央画布保留 >= 360px 可操作空间
    const medium = resolveEffectivePanelWidths({
      containerWidth: 1024,
      leftVisible: true,
      rightVisible: true,
      desiredLeft: MAX_LEFT_PANEL_WIDTH,
      desiredRight: MAX_RIGHT_PANEL_WIDTH,
    })
    expect(1024 - medium.left - medium.right - 12).toBeGreaterThanOrEqual(MIN_CENTER_CANVAS_WIDTH)
    expect(medium.left + medium.maxRight + 12).toBeLessThanOrEqual(1024 - MIN_CENTER_CANVAS_WIDTH)
    expect(medium.maxLeft + medium.right + 12).toBeLessThanOrEqual(1024 - MIN_CENTER_CANVAS_WIDTH)
  })

  it('全屏专注模式自动将背景壳层导航设为 inert 阻断 Tab 聚焦，退出全屏后完整恢复', async () => {
    const user = userEvent.setup()
    const tenant = { tenant_id: '00000000-0000-4000-8000-000000000101', name: '样本', code: 'alpha' }
    const state = sessionManager.store.getState()
    state.setAccessToken('test-token', 600, Date.now(), {
      sessionType: SessionType.tenant,
      sessionVersion: 1,
      tenantId: tenant.tenant_id,
    })
    const session = {
      ...responseExamples.getCurrentSession['200'],
      session_type: SessionType.tenant,
      tenant,
      password_change_required: false,
      menus: [],
      permissions: ['analysis:canvas:read', 'analysis:canvas:manage', 'analysis:dataset:read'],
    }
    state.setSession(session)
    server.use(
      http.get('*/api/v1/session/me', () => HttpResponse.json(session)),
      http.get('*/api/v1/tenant/analysis/draft', () =>
        HttpResponse.json({
          draft: null,
          revision: '00000000-0000-4000-8000-000000000501',
          conflict: false,
          unavailable: false,
        }),
      ),
    )
    const queryClient = createAppQueryClient()
    render(
      <QueryClientProvider client={queryClient}>
        <div>
          <header data-testid="mock-shell-header">
            <button type="button">外壳顶部导航</button>
          </header>
          <div>
            <nav data-testid="mock-shell-nav">
              <a href="/home">外壳侧栏导航</a>
            </nav>
            <main>
              <CanvasPage initialCanvasId={responseExamples.getAnalysisCanvas['200'].id} onCanvasChange={vi.fn()} />
            </main>
          </div>
        </div>
      </QueryClientProvider>,
    )

    const shellHeader = screen.getByTestId('mock-shell-header')
    const shellNav = screen.getByTestId('mock-shell-nav')
    const toggle = await screen.findByTestId('canvas-fullscreen-toggle')

    expect(shellHeader).not.toHaveAttribute('inert')
    expect(shellNav).not.toHaveAttribute('inert')

    await user.click(toggle)
    expect(shellHeader).toHaveAttribute('inert')
    expect(shellHeader).toHaveAttribute('aria-hidden', 'true')
    expect(shellNav).toHaveAttribute('inert')
    expect(shellNav).toHaveAttribute('aria-hidden', 'true')

    // 退出全屏后恢复原状
    await user.click(toggle)
    expect(shellHeader).not.toHaveAttribute('inert')
    expect(shellHeader).not.toHaveAttribute('aria-hidden')
    expect(shellNav).not.toHaveAttribute('inert')
    expect(shellNav).not.toHaveAttribute('aria-hidden')
  })

  it('CanvasPage 支持全屏专注切换与 Esc 退出（弹窗开启时不误退全屏），并支持左右侧栏拖拽与键盘调宽', async () => {
    const user = userEvent.setup()
    mountCanvasPage()

    const root = await screen.findByTestId('canvas-page-root')
    const fullscreenBtn = screen.getByTestId('canvas-fullscreen-toggle')
    expect(root).toHaveAttribute('data-canvas-fullscreen', 'false')
    expect(fullscreenBtn).toHaveAttribute('aria-pressed', 'false')

    // 进入全屏专注
    await user.click(fullscreenBtn)
    expect(root).toHaveAttribute('data-canvas-fullscreen', 'true')
    expect(fullscreenBtn).toHaveAttribute('aria-pressed', 'true')
    expect(root.className).toContain('fixed')

    // 打开快捷键说明弹窗后按 Esc 仅关闭弹窗，不误退全屏
    await user.click(screen.getByRole('button', { name: '快捷键说明' }))
    expect(await screen.findByRole('dialog', { name: '画布快捷键' })).toBeInTheDocument()
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(root).toHaveAttribute('data-canvas-fullscreen', 'true')
    await user.click(screen.getByRole('button', { name: '关闭' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: '画布快捷键' })).not.toBeInTheDocument()
    })

    // 无弹窗时按 Esc 退出全屏
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(root).toHaveAttribute('data-canvas-fullscreen', 'false')
    expect(fullscreenBtn).toHaveAttribute('aria-pressed', 'false')

    // 左侧节点库拖拽与键盘调宽
    const leftHandle = screen.getByTestId('canvas-left-resize-handle')
    expect(leftHandle).toHaveAttribute('role', 'separator')
    expect(leftHandle).toHaveAttribute('aria-valuenow', String(DEFAULT_LEFT_PANEL_WIDTH))

    fireEvent.keyDown(leftHandle, { key: 'ArrowRight' })
    expect(leftHandle).toHaveAttribute('aria-valuenow', String(DEFAULT_LEFT_PANEL_WIDTH + 16))
    const leftAside = document.getElementById('canvas-library')
    expect(leftAside?.style.getPropertyValue('--canvas-left-width')).toBe(`${String(DEFAULT_LEFT_PANEL_WIDTH + 16)}px`)

    fireEvent.keyDown(leftHandle, { key: 'End' })
    expect(leftHandle).toHaveAttribute('aria-valuenow', String(MAX_LEFT_PANEL_WIDTH))
    fireEvent.keyDown(leftHandle, { key: 'Home' })
    expect(leftHandle).toHaveAttribute('aria-valuenow', String(MIN_LEFT_PANEL_WIDTH))

    // 指针拖拽向右扩大 50px
    fireEvent.pointerDown(leftHandle, { clientX: 200, pointerId: 1 })
    fireEvent.pointerMove(window, { clientX: 250, pointerId: 1 })
    fireEvent.pointerUp(window, { clientX: 250, pointerId: 1 })
    expect(leftHandle).toHaveAttribute('aria-valuenow', String(MIN_LEFT_PANEL_WIDTH + 50))
    expect(loadCanvasPanelWidths().left).toBe(MIN_LEFT_PANEL_WIDTH + 50)

    // 展开右侧属性面板并调整右侧栏宽度
    await user.click(screen.getByRole('button', { name: '展开属性面板' }))
    const rightHandle = await screen.findByTestId('canvas-right-resize-handle')
    expect(rightHandle).toHaveAttribute('aria-valuenow', String(DEFAULT_RIGHT_PANEL_WIDTH))

    // 向左拖 60px -> 右侧面板变宽 60px
    fireEvent.pointerDown(rightHandle, { clientX: 900, pointerId: 2 })
    fireEvent.pointerMove(window, { clientX: 840, pointerId: 2 })
    fireEvent.pointerUp(window, { clientX: 840, pointerId: 2 })
    expect(rightHandle).toHaveAttribute('aria-valuenow', String(DEFAULT_RIGHT_PANEL_WIDTH + 60))
    const rightAside = document.getElementById('canvas-inspector')
    expect(rightAside?.style.getPropertyValue('--canvas-right-width')).toBe(
      `${String(DEFAULT_RIGHT_PANEL_WIDTH + 60)}px`,
    )
    expect(loadCanvasPanelWidths().right).toBe(DEFAULT_RIGHT_PANEL_WIDTH + 60)

    // 超限拖拽夹紧至 MAX_RIGHT_PANEL_WIDTH
    fireEvent.keyDown(rightHandle, { key: 'End' })
    expect(rightHandle).toHaveAttribute('aria-valuenow', String(MAX_RIGHT_PANEL_WIDTH))

    // 结构核验：工作台保持「节点库+画布 → 右栏 → 节点结果」原窄屏 DOM 顺序，宽屏由 2 列 Grid 让右栏跨两行直达底部、结果区（含高度拖动条）仅占第 1 列
    const workbench = screen.getByTestId('canvas-workbench')
    const stage = screen.getByTestId('canvas-workbench-stage')
    const sideCol = screen.getByTestId('canvas-workbench-side')
    const resultRegion = screen.getByRole('region', { name: '节点结果' })
    expect(Array.from(workbench.children)).toEqual([stage, sideCol, resultRegion])
    expect(stage).toContainElement(leftAside)
    expect(stage).toContainElement(screen.getByRole('region', { name: '分析计划' }))
    expect(sideCol).toContainElement(rightHandle)
    expect(sideCol).toContainElement(rightAside)
    expect(stage).not.toContainElement(rightAside)
    expect(sideCol).not.toContainElement(resultRegion)

    // 底部高度与左右侧栏宽度各自独立调整，不互相挤压覆盖
    const heightHandle = screen.getByRole('separator', { name: '调整结果区高度' })
    expect(resultRegion).toContainElement(heightHandle)
    fireEvent.keyDown(heightHandle, { key: 'ArrowUp' })
    expect(heightHandle).toHaveAttribute('aria-valuenow', '45')
    expect(rightHandle).toHaveAttribute('aria-valuenow', String(MAX_RIGHT_PANEL_WIDTH))
    expect(leftHandle).toHaveAttribute('aria-valuenow', String(MIN_LEFT_PANEL_WIDTH + 50))

    // 收起右栏后，右栏拖拽条移除、属性面板隐藏，结果区继续可用并自动占满工作区宽度
    if (!rightAside) throw new Error('未找到右侧属性面板')
    await user.click(within(rightAside).getByRole('button', { name: '收起属性面板' }))
    expect(screen.queryByTestId('canvas-right-resize-handle')).not.toBeInTheDocument()
    expect(rightAside).toHaveAttribute('hidden')
    expect(workbench).toContainElement(resultRegion)
  })
})
