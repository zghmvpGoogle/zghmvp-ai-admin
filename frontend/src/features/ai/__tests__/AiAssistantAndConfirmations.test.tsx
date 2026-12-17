import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  AiConfirmationDecision,
  AiConfirmationOutcome,
  AiConfirmationState,
  AiContextRouteName,
  ErrorCode,
  SaveAiConfirmationDecisionRequestDecision,
  SessionType,
  type AiConfirmationCardPayload,
  type CurrentSessionResponse,
  type SaveAiConfirmationDecisionResponse,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { getListAnalysisConversationsQueryKey } from '@/api/generated/react-query/ai/ai'
import { AiAssistantSidebar } from '@/features/ai/components/AiAssistantSidebar'
import AnalysisChatPanel from '@/features/ai/components/AnalysisChatPanel'
import { analysisBinding } from '@/features/ai/analysis-context'
import { AiAssistantToggleButton } from '@/features/ai/components/AiAssistantToggleButton'
import {
  confirmationCardsReducer,
  executeConfirmationDecisionFlow,
  hasBlockingPendingConfirmations,
} from '@/features/ai/confirmation-state'
import { AI_CONTEXT_ROUTE_LABELS, AI_CONTEXT_ROUTES, AI_PERMISSIONS } from '@/features/ai/constants'
import { createAiPageContextStore } from '@/features/ai/context-store'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { createSessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

function makeTenantSession(
  permissions: string[],
  tenantId = '00000000-0000-4000-8000-000000000101',
  version = 1,
): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: version,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000011',
      username: 'zhangming',
      display_name: '张明',
      email: 'zhangming@alpha.example.com',
    },
    tenant: { tenant_id: tenantId, code: tenantId.endsWith('101') ? 'alpha' : 'beta', name: '华东示范单位' },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000201',
      employee_no: 'EMP001',
      display_name: '张明',
      primary_department: { department_id: '00000000-0000-4000-8000-000000000300', name: '销售一部' },
    },
    menus: [{ key: 'tenant.users.employees', title: '用户管理', path: '/system/users' }],
    permissions,
  }
}

function makeCardPayload(overrides: Partial<AiConfirmationCardPayload> = {}): AiConfirmationCardPayload {
  return {
    confirmation_id: '00000000-0000-4000-8000-00000000c001',
    tool_call_id: 'call_update_1',
    tool_name: 'announcement_update_draft',
    tool_title: '修改公告草稿',
    description: '更新草稿标题与正文内容（不自动发布）',
    target_display_name: '季度例会通知',
    fields: [
      { label: '目标草稿', value: '季度例会通知' },
      { label: '新标题', value: '季度例会通知（更新版）' },
    ],
    state: AiConfirmationState.open,
    decision: AiConfirmationDecision.pending,
    outcome: null,
    void_reason: null,
    expires_at: new Date(Date.now() + 5 * 60_000).toISOString(),
    ...overrides,
  }
}

function encodeUiStream(chunks: readonly Record<string, unknown>[]): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder()
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(`data: ${JSON.stringify(chunk)}\n\n`))
      }
      controller.enqueue(encoder.encode('data: [DONE]\n\n'))
      controller.close()
    },
  })
}

function renderWithRouter(ui: React.ReactNode, initialPath = '/system/users') {
  const rootRoute = createRootRoute({
    component: () => <>{ui}</>,
  })
  const catchAllRoute = createRoute({
    getParentRoute: () => rootRoute,
    path: '$',
    component: () => null,
  })
  const indexRoute = createRoute({
    getParentRoute: () => rootRoute,
    path: '/',
    component: () => null,
  })
  const routeTree = rootRoute.addChildren([indexRoute, catchAllRoute])
  const router = createRouter({
    routeTree,
    history: createMemoryHistory({ initialEntries: [initialPath] }),
  })
  return render(<RouterProvider router={router} />)
}

beforeAll(() => {
  server.listen({ onUnhandledFrame: 'error' })
})

afterEach(() => {
  server.resetHandlers()
})

afterAll(() => {
  server.close()
})

it('分析问答只提交本轮问题和选中汇总的凭据，换画布清空对话', async () => {
  const tenant = '00000000-0000-4000-8000-000000000101'
  const canvasId = '00000000-0000-4000-8000-000000000503'
  const queryClient = createAppQueryClient()
  const store = createSessionStore()
  const manager = createSessionManager({
    store,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  store.getState().setAccessToken('test-token', 3600)
  store
    .getState()
    .setSession(
      makeTenantSession([
        AI_PERMISSIONS.assistantUse,
        'analysis:canvas:read',
        'analysis:dataset:read',
        'analysis:canvas:execute',
      ]),
    )
  store.getState().setInitialized(true)
  setDefaultApiRuntime(manager.apiRuntime)
  analysisBinding.setState({ tenant, canvasId, evidence: 'evidence-token' }, true)
  const requests: unknown[] = []
  const path = '/api/v1/tenant/ai/analysis/conversations'
  server.use(
    http.post(path, async ({ request }) => {
      requests.push(await request.json())
      return HttpResponse.json(
        { conversation_id: '00000000-0000-4000-8000-000000000504', created_at: '2026-12-12T10:00:00Z' },
        { status: 201 },
      )
    }),
    http.post(`${path}/:id/chat`, async ({ request }) => {
      requests.push(await request.json())
      return new HttpResponse(
        encodeUiStream([
          { type: 'start', messageId: 'answer' },
          { type: 'text-start', id: 't' },
          { type: 'text-delta', id: 't', delta: '节点汇总受保护' },
          { type: 'text-end', id: 't' },
          { type: 'data-analysis-answer', data: { text: '节点汇总受保护', node_code: 'N2', suppressed: true } },
          { type: 'finish' },
        ]),
        { headers: { 'Content-Type': 'text/event-stream', 'x-vercel-ai-ui-message-stream': 'v1' } },
      )
    }),
  )
  const view = render(
    <QueryClientProvider client={queryClient}>
      <AnalysisChatPanel sessionManager={manager} tenant={tenant} />
    </QueryClientProvider>,
  )
  try {
    fireEvent.click(screen.getByRole('button', { name: '解读本次汇总结果' }))
    fireEvent.keyDown(screen.getByTestId('ai-sender-input'), { key: 'Enter' })
    expect(await screen.findByText('节点汇总受保护')).toBeInTheDocument()
    expect(requests).toEqual([
      { canvas_id: canvasId },
      { question: '解读本次汇总结果', work_mode: 'collaborative', evidence: 'evidence-token' },
    ])
    act(() => {
      analysisBinding.setState({ evidence: 'new-token' })
    })
    expect(screen.queryByText('节点汇总受保护')).not.toBeInTheDocument()
    act(() => {
      analysisBinding.setState({ evidence: 'evidence-token' })
    })
    expect(screen.queryByText('节点汇总受保护')).not.toBeInTheDocument()
    let started = false
    let cancelled = false
    server.use(
      http.post(`${path}/:id/chat`, async ({ request }) => {
        started = true
        await new Promise<void>((resolve) => {
          request.signal.addEventListener('abort', () => {
            cancelled = true
            resolve()
          })
        })
        return new HttpResponse(null, { status: 204 })
      }),
    )
    const input = screen.getByTestId('ai-sender-input')
    fireEvent.change(input, { target: { value: '画布结构' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => {
      expect(started).toBe(true)
    })
    fireEvent.click(screen.getByTestId('ai-sender-stop-btn'))
    await waitFor(() => {
      expect(cancelled).toBe(true)
      expect(screen.queryByTestId('ai-sender-stop-btn')).not.toBeInTheDocument()
    })
    const cleanup = getListAnalysisConversationsQueryKey({ cleanup: true, page: 1, page_size: 10 })
    queryClient.setQueryData(cleanup, { total: 1 })
    server.use(http.delete(`${path}/:id`, () => new HttpResponse(null, { status: 204 })))
    fireEvent.click(screen.getByRole('button', { name: /删除分析会话 当前对话/ }))
    fireEvent.click(await screen.findByRole('button', { name: '确认删除' }))
    await waitFor(() => {
      expect(queryClient.getQueryState(cleanup)?.isInvalidated).toBe(true)
    })
    act(() => {
      analysisBinding.setState({ tenant }, true)
    })
    expect(screen.queryByText('节点汇总受保护')).not.toBeInTheDocument()
    expect(screen.queryByText('解读本次汇总结果')).not.toBeInTheDocument()
  } finally {
    view.unmount()
    analysisBinding.setState({ tenant: null }, true)
    manager.dispose()
  }
})

describe('AI_CONTEXT_ROUTES 1:1 OpenAPI 契约一致性', () => {
  it('与 backend/openapi.json 中 AiContextRouteName 枚举 1:1 严格一致且全部有中文名', () => {
    const openapiPath = resolve(process.cwd(), '../backend/openapi.json')
    const raw = JSON.parse(readFileSync(openapiPath, 'utf-8')) as {
      components: { schemas: { AiContextRouteName: { enum: string[] } } }
    }
    const backendEnum = [...raw.components.schemas.AiContextRouteName.enum].sort()
    const frontendRoutes = [...AI_CONTEXT_ROUTES].sort()
    expect(frontendRoutes).toEqual(backendEnum)

    for (const routeName of AI_CONTEXT_ROUTES) {
      expect(AI_CONTEXT_ROUTE_LABELS[routeName]).toBeTruthy()
    }
  })
})

describe('确认卡片状态机与 Save-Before-Approve 硬不变量 (F2)', () => {
  it('正常点击确认执行：严格先 saveAiConfirmationDecision HTTP 200，再调用 addToolApprovalResponse', async () => {
    const events: string[] = []
    const payload = makeCardPayload()
    let state = confirmationCardsReducer({}, { type: 'UPSERT_FROM_SERVER', payload })
    const dispatch = (action: Parameters<typeof confirmationCardsReducer>[1]) => {
      events.push(`dispatch:${action.type}`)
      state = confirmationCardsReducer(state, action)
    }

    let resolveSave!: (value: SaveAiConfirmationDecisionResponse) => void
    const savePromise = new Promise<SaveAiConfirmationDecisionResponse>((resolveFn) => {
      resolveSave = resolveFn
    })

    const initialCard = state[payload.confirmation_id]
    if (!initialCard) {
      throw new Error('确认卡片未写入状态')
    }
    const flowPromise = executeConfirmationDecisionFlow({
      card: initialCard,
      decision: 'approve',
      saveDecision: async () => {
        events.push('save:start')
        const res = await savePromise
        events.push('save:resolved')
        return res
      },
      addToolApprovalResponse: ({ id, approved }) => {
        events.push(`addToolApprovalResponse:${id}:${String(approved)}`)
        return Promise.resolve()
      },
      dispatch,
      isStaleSession: () => false,
    })

    // 在 save 落库返回前：状态为 submitting，绝不提前调用 addToolApprovalResponse
    expect(state[payload.confirmation_id]?.uiStatus).toBe('submitting')
    expect(events).toEqual(['dispatch:START_SUBMIT', 'save:start'])

    resolveSave({
      confirmation_id: payload.confirmation_id,
      decision: AiConfirmationDecision.approved,
      void_reason: null,
      batch_complete: true,
    })
    await flowPromise

    expect(state[payload.confirmation_id]?.uiStatus).toBe('approved_saved')
    expect(state[payload.confirmation_id]?.approvalResponded).toBe(true)
    expect(events).toEqual([
      'dispatch:START_SUBMIT',
      'save:start',
      'save:resolved',
      'dispatch:SAVE_SUCCEEDED',
      'dispatch:MARK_APPROVAL_RESPONDED',
      'addToolApprovalResponse:call_update_1:true',
    ])
  })

  it('save 发生网络/5xx 错误时：退回待确认并提示重试，绝不调用 addToolApprovalResponse', async () => {
    let approvalCalled = false
    const payload = makeCardPayload()
    let state = confirmationCardsReducer({}, { type: 'UPSERT_FROM_SERVER', payload })
    const dispatch = (action: Parameters<typeof confirmationCardsReducer>[1]) => {
      state = confirmationCardsReducer(state, action)
    }

    const initialCard = state[payload.confirmation_id]
    if (!initialCard) {
      throw new Error('确认卡片未写入状态')
    }
    await executeConfirmationDecisionFlow({
      card: initialCard,
      decision: 'approve',
      saveDecision: () => Promise.reject(new Error('网络断开')),
      addToolApprovalResponse: () => {
        approvalCalled = true
        return Promise.resolve()
      },
      dispatch,
      isStaleSession: () => false,
    })

    expect(approvalCalled).toBe(false)
    expect(state[payload.confirmation_id]?.uiStatus).toBe('pending')
    expect(state[payload.confirmation_id]?.submitError).toContain('重试')
    expect(hasBlockingPendingConfirmations(state)).toBe(true)
  })

  it('服务端返回 void_reason 时：置为已失效并自动以 approved=false 回答审批防止同批次卡死', async () => {
    const responses: Array<{ id: string; approved: boolean; reason?: string }> = []
    const payload = makeCardPayload()
    let state = confirmationCardsReducer({}, { type: 'UPSERT_FROM_SERVER', payload })
    const dispatch = (action: Parameters<typeof confirmationCardsReducer>[1]) => {
      state = confirmationCardsReducer(state, action)
    }

    const initialCard = state[payload.confirmation_id]
    if (!initialCard) {
      throw new Error('确认卡片未写入状态')
    }
    await executeConfirmationDecisionFlow({
      card: initialCard,
      decision: 'approve',
      saveDecision: () =>
        Promise.resolve({
          confirmation_id: payload.confirmation_id,
          decision: AiConfirmationDecision.rejected,
          void_reason: 'version_conflict',
          batch_complete: true,
        }),
      addToolApprovalResponse: (resp) => {
        responses.push(resp)
        return Promise.resolve()
      },
      dispatch,
      isStaleSession: () => false,
    })

    expect(state[payload.confirmation_id]?.uiStatus).toBe('invalid')
    expect(state[payload.confirmation_id]?.voidReason).toBe('version_conflict')
    expect(responses).toHaveLength(1)
    expect(responses[0]?.id).toBe('call_update_1')
    expect(responses[0]?.approved).toBe(false)
    expect(hasBlockingPendingConfirmations(state)).toBe(false)
  })

  it('本地倒计时归零与租户切换状态迁移正确', () => {
    const payload = makeCardPayload()
    let state = confirmationCardsReducer({}, { type: 'UPSERT_FROM_SERVER', payload })
    state = confirmationCardsReducer(state, { type: 'MARK_LOCAL_EXPIRED', confirmationId: payload.confirmation_id })
    expect(state[payload.confirmation_id]?.uiStatus).toBe('expired')
    expect(hasBlockingPendingConfirmations(state)).toBe(true)

    state = confirmationCardsReducer(state, { type: 'INVALIDATE_ALL_FOR_SESSION_CHANGE' })
    expect(state[payload.confirmation_id]?.uiStatus).toBe('invalid')
    expect(state[payload.confirmation_id]?.voidReason).toBe('session_changed')
    expect(hasBlockingPendingConfirmations(state)).toBe(false)
  })
})

describe('AiAssistantSidebar 完整流式对话、双卡并发恢复、IME 守卫与切租户清理 (F2)', () => {
  it('双确认卡场景：卡片 1 批准 + 卡片 2 延迟保存期间不提前续跑，落库后仅触发 1 次 resume 并更新卡片终态', async () => {
    const user = userEvent.setup()
    const convId = '00000000-0000-4000-8000-00000000e001'
    const card1 = makeCardPayload({
      confirmation_id: '00000000-0000-4000-8000-00000000c101',
      tool_call_id: 'call_draft_1',
      fields: [{ label: '目标草稿', value: '草稿一' }],
    })
    const card2 = makeCardPayload({
      confirmation_id: '00000000-0000-4000-8000-00000000c102',
      tool_call_id: 'call_draft_2',
      fields: [{ label: '目标草稿', value: '草稿二' }],
    })

    const chatBodies: Array<Record<string, unknown>> = []
    let resolveCard2Save!: () => void
    const card2SaveGate = new Promise<void>((resolveFn) => {
      resolveCard2Save = resolveFn
    })

    server.use(
      http.get('/api/v1/tenant/ai/conversations', () =>
        HttpResponse.json({
          items: [
            {
              conversation_id: convId,
              title: '双草稿测试会话',
              route_name: AiContextRouteName.tenantusers,
              last_message_at: '2026-12-06T10:00:00Z',
              created_at: '2026-12-06T10:00:00Z',
              has_pending_confirmation: false,
            },
          ],
          total: 1,
          page: 1,
          page_size: 20,
        }),
      ),
      http.post('/api/v1/tenant/ai/conversations', () =>
        HttpResponse.json({ conversation_id: convId, created_at: '2026-12-06T10:00:00Z' }, { status: 201 }),
      ),
      http.delete('/api/v1/tenant/ai/conversations/:id', () => new HttpResponse(null, { status: 204 })),
      http.post('/api/v1/tenant/ai/conversations/:id/chat', async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>
        chatBodies.push(body)

        if (chatBodies.length === 1) {
          // 首轮：返回 1 个只读工具 ThoughtChain + 2 张待确认卡片
          return new HttpResponse(
            encodeUiStream([
              { type: 'start', messageId: 'msg-assist-1' },
              {
                type: 'tool-input-available',
                toolCallId: 'call_ro_1',
                toolName: 'employee_search',
                input: { keyword: '销售' },
              },
              {
                type: 'tool-output-available',
                toolCallId: 'call_ro_1',
                output: { total: 1, items: [{ employee_no: 'R1', display_name: '员工甲', member_status: 'active' }] },
              },
              {
                type: 'tool-input-available',
                toolCallId: card1.tool_call_id,
                toolName: card1.tool_name,
                input: { title: '草稿一' },
              },
              { type: 'tool-approval-request', approvalId: card1.tool_call_id, toolCallId: card1.tool_call_id },
              { type: 'data-ai-confirmation', id: card1.confirmation_id, data: card1 },
              {
                type: 'tool-input-available',
                toolCallId: card2.tool_call_id,
                toolName: card2.tool_name,
                input: { title: '草稿二' },
              },
              { type: 'tool-approval-request', approvalId: card2.tool_call_id, toolCallId: card2.tool_call_id },
              { type: 'data-ai-confirmation', id: card2.confirmation_id, data: card2 },
              { type: 'finish', finishReason: 'stop' },
            ]),
            {
              status: 200,
              headers: {
                'Content-Type': 'text/event-stream',
                'x-vercel-ai-ui-message-stream': 'v1',
              },
            },
          )
        }

        // 第二轮 resume：回传工具执行/拒绝结果、终态确认卡 + Markdown 总结
        return new HttpResponse(
          encodeUiStream([
            { type: 'start', messageId: 'msg-assist-1' },
            {
              type: 'tool-output-available',
              toolCallId: card1.tool_call_id,
              output: { ok: true, announcement_id: '00000000-0000-4000-8000-00000000d001', version: 2 },
            },
            {
              type: 'tool-output-denied',
              toolCallId: card2.tool_call_id,
            },
            {
              type: 'data-ai-confirmation',
              id: card1.confirmation_id,
              data: {
                ...card1,
                state: AiConfirmationState.consumed,
                decision: AiConfirmationDecision.approved,
                outcome: AiConfirmationOutcome.executed,
              },
            },
            {
              type: 'data-ai-confirmation',
              id: card2.confirmation_id,
              data: {
                ...card2,
                state: AiConfirmationState.consumed,
                decision: AiConfirmationDecision.rejected,
                outcome: AiConfirmationOutcome.rejected,
              },
            },
            { type: 'start-step' },
            { type: 'text-start', id: 'txt-1' },
            { type: 'text-delta', id: 'txt-1', delta: '已完成：草稿一已保存更新，草稿二已按您的决定取消。' },
            { type: 'text-end', id: 'txt-1' },
            { type: 'finish-step' },
            { type: 'finish', finishReason: 'stop' },
          ]),
          {
            status: 200,
            headers: {
              'Content-Type': 'text/event-stream',
              'x-vercel-ai-ui-message-stream': 'v1',
            },
          },
        )
      }),
      http.post('/api/v1/tenant/ai/confirmations/:id/decision', async ({ params, request }) => {
        const body = (await request.json()) as { decision: SaveAiConfirmationDecisionRequestDecision }
        if (params.id === card2.confirmation_id) {
          await card2SaveGate
        }
        return HttpResponse.json({
          confirmation_id: params.id,
          decision:
            body.decision === SaveAiConfirmationDecisionRequestDecision.approve
              ? AiConfirmationDecision.approved
              : AiConfirmationDecision.rejected,
          void_reason: null,
          batch_complete: params.id === card2.confirmation_id,
        })
      }),
    )

    const queryClient = createAppQueryClient()
    const store = createSessionStore()
    const manager = createSessionManager({
      store,
      queryClient,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
    })
    store.getState().setAccessToken('test-token', 3600)
    store.getState().setSession(makeTenantSession([AI_PERMISSIONS.assistantUse]))
    store.getState().setInitialized(true)
    setDefaultApiRuntime(manager.apiRuntime)

    const contextStore = createAiPageContextStore()
    contextStore.getState().setPageContext('test-owner', {
      routeName: AiContextRouteName.tenantusers,
      selected: { type: 'employee', ids: ['emp-1', 'emp-2'] },
      filter: { keyword: '销售' },
    })
    contextStore.getState().setSidebarOpen(true)

    renderWithRouter(
      <QueryClientProvider client={queryClient}>
        <AiAssistantToggleButton sessionManager={manager} contextStore={contextStore} />
        <AiAssistantSidebar sessionManager={manager} contextStore={contextStore} />
      </QueryClientProvider>,
      '/system/users',
    )

    // 顶部语境与脱敏条
    const ctxBar = await screen.findByTestId('ai-context-bar')
    expect(ctxBar).toHaveTextContent('用户管理')
    expect(ctxBar).toHaveTextContent('已选 2 项')
    expect(ctxBar).toHaveTextContent('已按可外发字段清单自动脱敏')

    // IME 拼音组合中按 Enter 绝不提交
    const senderInput = screen.getByTestId('ai-sender-input')
    await user.type(senderInput, '测试双草稿修改')
    fireEvent.compositionStart(senderInput)
    fireEvent.keyDown(senderInput, { key: 'Enter' })
    expect(chatBodies).toHaveLength(0)

    // 组合结束后按 Enter 提交
    fireEvent.compositionEnd(senderInput)
    fireEvent.keyDown(senderInput, { key: 'Enter' })

    // 等待 ThoughtChain（查询员工列表）与两张待确认卡片渲染
    await waitFor(() => {
      expect(screen.getAllByTestId('ai-confirmation-card')).toHaveLength(2)
    })
    const getCardById = (confirmationId: string) => {
      const card = screen
        .getAllByTestId('ai-confirmation-card')
        .find((el) => el.getAttribute('data-confirmation-id') === confirmationId)
      if (!card) {
        throw new Error(`未找到确认卡片 ${confirmationId}`)
      }
      return card
    }

    expect(screen.getByTestId('ai-thought-chain')).toHaveTextContent('查询员工列表')
    // 存在待确认操作时 Sender 禁用并显示提示
    expect(screen.getByTestId('ai-sender-disabled-hint')).toHaveTextContent('请先处理待确认操作')
    expect(screen.getByTestId('ai-sender-input')).toBeDisabled()

    // 仅发送最新一条消息 + context
    expect(chatBodies).toHaveLength(1)
    expect(Array.isArray(chatBodies[0]?.messages)).toBe(true)
    expect((chatBodies[0]?.messages as unknown[]).length).toBe(1)

    // 先批准卡片 1 -> 此时卡片 2 尚未回答，绝不发起 resume
    await user.click(within(getCardById(card1.confirmation_id)).getByTestId('ai-confirmation-approve-btn'))
    await waitFor(() => {
      expect(getCardById(card1.confirmation_id)).toHaveTextContent('已确认，等待执行')
    })
    expect(chatBodies).toHaveLength(1)

    // 点击卡片 2 取消（save 处于人为延迟中）-> 此时仍绝不发起 resume
    await user.click(within(getCardById(card2.confirmation_id)).getByTestId('ai-confirmation-reject-btn'))
    await waitFor(() => {
      expect(getCardById(card2.confirmation_id)).toHaveTextContent('提交中')
    })
    expect(chatBodies).toHaveLength(1)

    // 放行卡片 2 save -> 仅触发 1 次 resume-approval 并更新终态
    resolveCard2Save()
    await waitFor(() => {
      expect(chatBodies).toHaveLength(2)
    })
    expect(chatBodies[1]?.trigger).toBe('resume-approval')
    await waitFor(() => {
      expect(getCardById(card1.confirmation_id)).toHaveTextContent('已执行')
      expect(getCardById(card2.confirmation_id)).toHaveTextContent('已取消')
    })
    expect(await screen.findByText(/草稿一已保存更新/)).toBeInTheDocument()

    // 即使没有画布权限，也可通过助手管理仅含时间和编号的本人分析会话。
    const analysisPath = '/api/v1/tenant/ai/analysis/conversations'
    const analysisId = '00000000-0000-4000-8000-00000000a321'
    let deleted = false
    server.use(
      http.get(analysisPath, ({ request }) => {
        expect(new URL(request.url).searchParams.get('cleanup')).toBe('true')
        return HttpResponse.json({
          items: deleted
            ? []
            : [
                {
                  conversation_id: analysisId,
                  created_at: '2026-12-12T12:00:00Z',
                  last_message_at: null,
                  has_pending_confirmation: false,
                  title: null,
                },
              ],
          total: deleted ? 0 : 1,
          page: 1,
          page_size: 10,
        })
      }),
      http.delete(`${analysisPath}/${analysisId}`, () => {
        deleted = true
        return new HttpResponse(null, { status: 204 })
      }),
    )
    await user.click(screen.getByTestId('ai-history-toggle-btn'))
    await user.click(screen.getByRole('button', { name: '管理我的分析会话' }))
    await user.click(await screen.findByRole('button', { name: /删除分析会话 .*0000a321/ }))
    expect(deleted).toBe(false)
    await user.click(await screen.findByRole('button', { name: '确认删除' }))
    expect(await screen.findByText('暂无分析会话')).toBeInTheDocument()
    expect(deleted).toBe(true)
    // 通用会话删除仍使用原来的独立接口。
    await user.click(await screen.findByTestId(`ai-delete-conv-${convId}`))
    expect(await screen.findByText(/正文立即清除、保留计量与工具审计/)).toBeInTheDocument()
    await user.click(screen.getByTestId('ai-delete-conv-confirm-btn'))
    await waitFor(() => {
      expect(screen.queryByTestId('ai-delete-conv-confirm-btn')).not.toBeInTheDocument()
    })
  })

  it('403 ANNOUNCEMENT_ACK_REQUIRED 触发强制公告拦截回调；切租户同步清理语境并置卡片失效', async () => {
    const user = userEvent.setup()
    const convId = '00000000-0000-4000-8000-00000000e002'
    let ackTriggered = false

    server.use(
      http.get('/api/v1/tenant/ai/conversations', () =>
        HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 }),
      ),
      http.post('/api/v1/tenant/ai/conversations', () =>
        HttpResponse.json({ conversation_id: convId, created_at: '2026-12-06T10:00:00Z' }, { status: 201 }),
      ),
      http.post('/api/v1/tenant/ai/conversations/:id/chat', () =>
        HttpResponse.json(
          {
            code: ErrorCode.ANNOUNCEMENT_ACK_REQUIRED,
            message: '请先确认强制公告',
            detail: { announcement_id: '00000000-0000-4000-8000-00000000f001' },
          },
          { status: 403 },
        ),
      ),
    )

    const queryClient = createAppQueryClient()
    const store = createSessionStore()
    const manager = createSessionManager({
      store,
      queryClient,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
    })
    manager.subscribeAnnouncementAckRequired(() => {
      ackTriggered = true
    })
    store.getState().setAccessToken('test-token', 3600)
    store.getState().setSession(makeTenantSession([AI_PERMISSIONS.assistantUse]))
    store.getState().setInitialized(true)
    setDefaultApiRuntime(manager.apiRuntime)

    const contextStore = createAiPageContextStore()
    contextStore.getState().setPageContext('owner-a', {
      routeName: AiContextRouteName.tenantusers,
      selected: { type: 'employee', ids: ['emp-1'] },
      filter: {},
    })
    contextStore.getState().setSidebarOpen(true)

    renderWithRouter(
      <QueryClientProvider client={queryClient}>
        <AiAssistantSidebar sessionManager={manager} contextStore={contextStore} />
      </QueryClientProvider>,
      '/system/users',
    )

    const input = await screen.findByTestId('ai-sender-input')
    await user.type(input, '触发公告拦截')
    fireEvent.keyDown(input, { key: 'Enter' })

    await waitFor(() => {
      expect(ackTriggered).toBe(true)
    })

    // 模拟切租户触发 clearAndResetSession（同步回调 subscribeSessionReset）
    await act(async () => {
      await manager.clearAndResetSession()
    })
    expect(contextStore.getState().pageContext).toBeNull()
  })

  it('缺少 ai:assistant:use 权限时不渲染全局 AI 助手入口与侧栏', async () => {
    const queryClient = createAppQueryClient()
    const store = createSessionStore()
    const manager = createSessionManager({
      store,
      queryClient,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
    })
    store.getState().setAccessToken('test-token', 3600)
    store.getState().setSession(makeTenantSession(['user:employee:read']))
    store.getState().setInitialized(true)

    const contextStore = createAiPageContextStore()
    contextStore.getState().setSidebarOpen(true)

    renderWithRouter(
      <QueryClientProvider client={queryClient}>
        <AiAssistantToggleButton sessionManager={manager} contextStore={contextStore} />
        <AiAssistantSidebar sessionManager={manager} contextStore={contextStore} />
      </QueryClientProvider>,
    )

    await waitFor(() => {
      expect(screen.queryByTestId('ai-assistant-toggle-btn')).not.toBeInTheDocument()
      expect(screen.queryByTestId('ai-assistant-sidebar')).not.toBeInTheDocument()
    })
  })
})
