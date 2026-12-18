import { QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import {
  SessionType,
  type AutonomousBudgetSummaryResponse,
  type AutonomousStepItem,
  type AutonomousTaskItem,
  type ProactiveInsightsResponse,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import { clearScopedCanvasOwnership } from '@/lib/workspace-switch-guard'
import { AutonomousExploreDrawer } from './AutonomousExploreDrawer'
import {
  AutonomousStreamTruncatedError,
  STREAM_STOP_REASON_LABELS,
  streamAutonomousTaskSteps,
} from './autonomousStream'
import { CanvasPage } from './CanvasPage'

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
  await act(async () => {
    await new Promise((resolve) => window.setTimeout(resolve, 0))
  })
  vi.restoreAllMocks()
  server.resetHandlers()
  clearScopedCanvasOwnership(sessionManager)
  sessionManager.store.getState().reset()
})

const CANVAS_ID = responseExamples.getAnalysisCanvas['200'].id
const TASK_ID = '00000000-0000-4000-8000-00000000b301'
const OWNER_ID = '00000000-0000-4000-8000-00000000b302'

const BASE_PLAN = {
  schema_version: 2,
  nodes: [
    {
      id: 'src',
      type: 'dataset',
      label: '市场数据集',
      config_version: 1,
      config: { dataset_id: '00000000-0000-4000-8000-000000000301' },
    },
  ],
  edges: [],
}

function makeStep(overrides: Partial<AutonomousStepItem> = {}): AutonomousStepItem {
  return {
    id: '00000000-0000-4000-8000-00000000b311',
    task_id: TASK_ID,
    step_no: 1,
    action_kind: 'add_summary',
    status: 'completed',
    summary: '按区域计算均价',
    plan_before_json: BASE_PLAN,
    plan_after_json: BASE_PLAN,
    evidence_json: {
      tokens_accounting_mode: 'actual',
      gateway_input_tokens: 320,
      gateway_output_tokens: 180,
      gateway_cost_cny: '0.002080',
    },
    tokens_used: 500,
    tokens_is_estimated: false,
    actual_cost_cny: '0.002080',
    created_at: '2026-12-17T01:01:00Z',
    ...overrides,
  }
}

function makeTask(overrides: Partial<AutonomousTaskItem> = {}): AutonomousTaskItem {
  return {
    id: TASK_ID,
    canvas_id: CANVAS_ID,
    project_id: null,
    goal: '按区域分析均价并完成结论',
    mode: 'autonomous',
    status: 'running',
    max_steps: 6,
    used_steps: 1,
    remaining_steps: 5,
    token_budget: 24000,
    used_tokens: 500,
    remaining_tokens: 23500,
    estimated_cost_micro_usd: 0,
    actual_cost_cny: '0.002080',
    tokens_is_estimated: false,
    model_access_level_ceiling: 'summary',
    working_plan_json: BASE_PLAN,
    base_canvas_version: 1,
    findings: [],
    applied_to_draft: false,
    owner_employee_id: OWNER_ID,
    version: 2,
    created_at: '2026-12-17T01:00:00Z',
    updated_at: '2026-12-17T01:01:00Z',
    finished_at: null,
    steps: [makeStep()],
    ...overrides,
  }
}

function makeBudget(): AutonomousBudgetSummaryResponse {
  return {
    max_steps_limit: 8,
    token_budget_limit: 40000,
    proactive_insights_disabled: false,
    canvas_id: CANVAS_ID,
    project_id: null,
    total_tasks: 1,
    running_tasks: 1,
    paused_tasks: 0,
    completed_tasks: 0,
    stopped_tasks: 0,
    budget_exhausted_tasks: 0,
    failed_tasks: 0,
    total_used_steps: 1,
    total_used_tokens: 500,
    total_actual_tokens: 500,
    total_legacy_estimated_tokens: 0,
    total_estimated_cost_micro_usd: 0,
    total_actual_cost_cny: '0.002080',
    personal_used_steps: 1,
    personal_used_tokens: 500,
    personal_actual_tokens: 500,
    personal_legacy_estimated_tokens: 0,
    personal_actual_cost_cny: '0.002080',
    personal_estimated_cost_micro_usd: 0,
    personal_running_tasks: 1,
    personal_completed_tasks: 0,
    actual_metered_tasks: 1,
    legacy_estimated_tasks: 0,
    tokens_is_estimated: false,
  }
}

function makeEmptyProactive(): ProactiveInsightsResponse {
  return {
    canvas_id: CANVAS_ID,
    disabled: false,
    task_id: null,
    findings: [],
  }
}

function ndjsonResponse(frames: unknown[]): Response {
  const encoder = new TextEncoder()
  const payload = frames.map((item) => JSON.stringify(item)).join('\n') + '\n'
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(encoder.encode(payload))
      controller.close()
    },
  })
  return new Response(stream, {
    status: 200,
    headers: { 'Content-Type': 'application/x-ndjson' },
  })
}

describe('第 3 批交付整改前端控制与流式保护回归', () => {
  it('BL-035A：streamAutonomousTaskSteps 在缺少 done/error 终帧断流时抛出 AutonomousStreamTruncatedError，并支持 failed/conflict 终帧', async () => {
    const task = makeTask()

    // 1. 截断流（仅收到 task_snapshot 与 step_started 就关闭，无 done/error）必须显式报错
    await expect(
      streamAutonomousTaskSteps({
        taskId: task.id,
        fetchStream: () =>
          Promise.resolve(
            ndjsonResponse([
              { type: 'task_snapshot', task },
              {
                type: 'step_started',
                task_id: task.id,
                step_no: 2,
                used_steps: 1,
                max_steps: 6,
                status: 'running',
              },
            ]),
          ),
      }),
    ).rejects.toBeInstanceOf(AutonomousStreamTruncatedError)

    // 2. failed 与 conflict 终帧正常通过 Zod 校验并映射到明确中文文案
    const failedDone = vi.fn()
    const failedRes = await streamAutonomousTaskSteps({
      taskId: task.id,
      onDone: failedDone,
      fetchStream: () =>
        Promise.resolve(
          ndjsonResponse([
            {
              type: 'done',
              stop_reason: 'failed',
              task: makeTask({ status: 'failed', version: 3 }),
            },
          ]),
        ),
    })
    expect(failedRes.stopReason).toBe('failed')
    expect(failedDone).toHaveBeenCalledTimes(1)
    expect(STREAM_STOP_REASON_LABELS.failed).toContain('失败')

    const conflictRes = await streamAutonomousTaskSteps({
      taskId: task.id,
      fetchStream: () =>
        Promise.resolve(
          ndjsonResponse([
            {
              type: 'done',
              stop_reason: 'conflict',
              task: makeTask({ status: 'running', version: 4 }),
            },
          ]),
        ),
    })
    expect(conflictRes.stopReason).toBe('conflict')
    expect(STREAM_STOP_REASON_LABELS.conflict).toContain('并发')
  })

  it('BL-006 + BL-035A + BL-010：撤销 completed 任务回退 paused 显示恢复按钮；截断断流显式告警并刷新状态；侧栏可切回手动/协作模式', async () => {
    const user = userEvent.setup()
    let currentTask = makeTask({
      status: 'completed',
      used_steps: 2,
      remaining_steps: 4,
      finished_at: '2026-12-17T01:02:00Z',
      version: 3,
      steps: [
        makeStep(),
        makeStep({
          id: '00000000-0000-4000-8000-00000000b312',
          step_no: 2,
          action_kind: 'complete',
          status: 'completed',
          summary: '完成探索结论',
          tokens_used: 200,
          created_at: '2026-12-17T01:02:00Z',
        }),
      ],
    })
    let detailFetchCount = 0
    server.use(
      http.get('*/api/v1/tenant/analysis/autonomous/tasks', () =>
        HttpResponse.json({ items: [currentTask], total: 1 }),
      ),
      http.get('*/api/v1/tenant/analysis/autonomous/tasks/:taskId', () => {
        detailFetchCount += 1
        return HttpResponse.json(currentTask)
      }),
      http.get('*/api/v1/tenant/analysis/autonomous/budget', () => HttpResponse.json(makeBudget())),
      http.get('*/api/v1/tenant/analysis/canvases/:canvasId/proactive-insights', () =>
        HttpResponse.json(makeEmptyProactive()),
      ),
      http.post('*/api/v1/tenant/analysis/autonomous/tasks/:taskId/undo', () => {
        currentTask = {
          ...currentTask,
          status: 'paused',
          finished_at: null,
          version: 4,
          steps: (currentTask.steps ?? []).map((s, idx) => (idx === 1 ? { ...s, status: 'undone' } : s)),
        }
        return HttpResponse.json(currentTask)
      }),
      http.post('*/api/v1/tenant/analysis/autonomous/tasks/:taskId/resume', () => {
        currentTask = {
          ...currentTask,
          status: 'running',
          version: 5,
        }
        return HttpResponse.json(currentTask)
      }),
    )

    const onSwitchToChatMode = vi.fn()
    const queryClient = createAppQueryClient()
    render(
      <QueryClientProvider client={queryClient}>
        <AutonomousExploreDrawer
          isOpen
          presentation="side"
          onClose={vi.fn()}
          canvasId={CANVAS_ID}
          canvasName="测试画布"
          tenant="tenant-alpha"
          canExecute
          canApplyDraft
          onSwitchToChatMode={onSwitchToChatMode}
          streamFetcher={() =>
            Promise.resolve(
              ndjsonResponse([
                { type: 'task_snapshot', task: currentTask },
                {
                  type: 'step_started',
                  task_id: currentTask.id,
                  step_no: 3,
                  used_steps: 2,
                  max_steps: 6,
                  status: 'running',
                },
              ]),
            )
          }
        />
      </QueryClientProvider>,
    )

    expect(await screen.findByTestId('autonomous-task-status-chip')).toHaveTextContent('已完成')

    // 1. BL-006：撤销已完成任务 -> 状态回退为 paused，提示明确说明已撤销完成步骤，且出现「恢复」按钮
    await user.click(screen.getByTestId('undo-autonomous-step-btn'))
    await waitFor(() => {
      expect(screen.getByTestId('autonomous-task-status-chip')).toHaveTextContent('已暂停')
    })
    expect(screen.getByText(/已撤销完成步骤，任务已回退至暂停态/)).toBeVisible()
    expect(screen.getByTestId('resume-autonomous-task-btn')).toBeVisible()

    // 恢复为运行中
    await user.click(screen.getByTestId('resume-autonomous-task-btn'))
    await waitFor(() => {
      expect(screen.getByTestId('autonomous-task-status-chip')).toHaveTextContent('探索中')
    })

    // 2. BL-035A：流式推送遇到缺少终帧的异常断流 -> 显示可见告警并刷新任务查询
    const fetchesBeforeStream = detailFetchCount
    await user.click(screen.getByTestId('stream-autonomous-task-btn'))
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('未收到结束帧')
    await waitFor(() => {
      expect(detailFetchCount).toBeGreaterThan(fetchesBeforeStream)
    })

    // 3. BL-010：侧栏三态切换器可切回手动或协作模式
    expect(screen.getByTestId('autonomous-work-mode-switcher')).toBeVisible()
    await user.click(screen.getByTestId('autonomous-switch-manual-btn'))
    expect(onSwitchToChatMode).toHaveBeenCalledWith('manual')
    await user.click(screen.getByTestId('autonomous-switch-collaborative-btn'))
    expect(onSwitchToChatMode).toHaveBeenCalledWith('collaborative')
  })

  it('BL-035A（REV-005）：CanvasPage 预览顶栏与流式悬浮条暂停/终止按钮在暂停变更在途时同步禁用防重复点击', async () => {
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
      permissions: [
        'analysis:canvas:read',
        'analysis:canvas:manage',
        'analysis:dataset:read',
        'analysis:canvas:execute',
        'ai:assistant:use',
      ],
    }
    state.setSession(session)

    const pauseGate: { release?: () => void } = {}
    let pauseRequests = 0
    const runningTask = makeTask({ status: 'running', version: 2 })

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
      http.post('*/api/v1/tenant/analysis/canvases/:canvasId/collab/ws-ticket', () =>
        HttpResponse.json(
          { code: 'SERVICE_UNAVAILABLE', message: '当前单测不开启实时协同 WebSocket' },
          { status: 503 },
        ),
      ),
      http.get('*/api/v1/tenant/analysis/autonomous/tasks', () =>
        HttpResponse.json({ items: [runningTask], total: 1 }),
      ),
      http.get('*/api/v1/tenant/analysis/autonomous/tasks/:taskId', () => HttpResponse.json(runningTask)),
      http.get('*/api/v1/tenant/analysis/autonomous/budget', () => HttpResponse.json(makeBudget())),
      http.get('*/api/v1/tenant/analysis/canvases/:canvasId/proactive-insights', () =>
        HttpResponse.json(makeEmptyProactive()),
      ),
      http.post('*/api/v1/tenant/analysis/autonomous/tasks/:taskId/pause', async () => {
        pauseRequests += 1
        await new Promise<void>((resolve) => {
          pauseGate.release = resolve
        })
        return HttpResponse.json({ ...runningTask, status: 'paused', version: 3 })
      }),
    )

    const queryClient = createAppQueryClient()
    const { unmount } = render(
      <QueryClientProvider client={queryClient}>
        <CanvasPage initialCanvasId={CANVAS_ID} onCanvasChange={vi.fn()} />
      </QueryClientProvider>,
    )

    try {
      // 打开有界自主探索工作台（等待按钮实际出现并可交互后再点击，触发左侧工作副本实时预览顶栏）
      const openAutonomousBtn = await screen.findByRole('button', { name: /自主探索/ })
      await waitFor(() => {
        expect(openAutonomousBtn).toBeEnabled()
      })
      await user.click(openAutonomousBtn)

      const previewPauseBtn = await screen.findByTestId('canvas-preview-pause-btn')
      const previewStopBtn = await screen.findByTestId('canvas-preview-stop-btn')
      expect(previewPauseBtn).toBeEnabled()
      expect(previewStopBtn).toBeEnabled()

      // 点击暂停后在请求未返回前（mutating === true），预览顶栏的暂停与终止按钮均立即禁用，避免并发双发
      await user.click(previewPauseBtn)
      await waitFor(() => {
        expect(pauseRequests).toBe(1)
        expect(previewPauseBtn).toBeDisabled()
        expect(previewStopBtn).toBeDisabled()
      })

      // 放行暂停请求后状态进入已暂停
      pauseGate.release?.()
      await waitFor(() => {
        expect(screen.getByTestId('canvas-preview-status-chip')).toHaveTextContent('已暂停')
      })
    } finally {
      pauseGate.release?.()
      unmount()
      queryClient.clear()
    }
  })
})
