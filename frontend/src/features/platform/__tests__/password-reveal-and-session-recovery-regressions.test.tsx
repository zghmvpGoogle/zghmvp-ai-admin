import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  AiConfirmationDecision,
  AiConfirmationState,
  AnnouncementSource,
  AnnouncementVersionStatus,
  ErrorCode,
  MyTenantStatus,
  NotificationLevel,
  PlatformAdminStatus,
  SessionType,
  type AiConfirmationCardPayload,
  type CurrentSessionResponse,
  type MyAnnouncementItem,
  type PlatformAdminListItem,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { AiAssistantSidebar } from '@/features/ai/components/AiAssistantSidebar'
import { AI_PERMISSIONS } from '@/features/ai/constants'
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

const SELF_ADMIN: PlatformAdminListItem = {
  account_id: '00000000-0000-4000-8000-000000000001',
  username: 'admin',
  display_name: '平台管理员',
  email: 'admin@example.com',
  status: PlatformAdminStatus.enabled,
  last_login_at: '2026-12-04T08:30:00Z',
}

function makePlatformSession(): CurrentSessionResponse {
  return {
    session_type: SessionType.platform,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: true,
    account: {
      account_id: SELF_ADMIN.account_id,
      username: SELF_ADMIN.username,
      display_name: SELF_ADMIN.display_name,
      email: SELF_ADMIN.email,
    },
    menus: [],
    permissions: [
      'platform:admin:read',
      'platform:admin:reset_password',
      'platform:admin:force_logout',
      'platform:admin:update_status',
    ],
  }
}

function makeTenantSession(): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: 3,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000011',
      username: 'zhangwei',
      display_name: '张伟',
      email: 'zhangwei@example.com',
    },
    tenant: {
      tenant_id: '00000000-0000-4000-8000-000000000101',
      code: 'acme',
      name: '华东制造',
    },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000201',
      employee_no: 'EMP001',
      display_name: '张伟',
      primary_department: {
        department_id: '00000000-0000-4000-8000-000000000301',
        name: '运营部',
      },
    },
    menus: [],
    permissions: [AI_PERMISSIONS.assistantUse],
  }
}

describe('一次性密码展示、强制公告恢复与 AI 续跑前端回归测试 (M-08 / M-10 / M-13)', () => {
  beforeAll(() => {
    server.listen({ onUnhandledFrame: 'bypass' })
  })

  afterEach(() => {
    server.resetHandlers()
    setDefaultApiRuntime(null)
  })

  afterAll(() => {
    server.close()
  })

  test('M-13 & M-20: 本人重置密码时无论撤销信号在 POST 返回前或返回后到达，均完整展示一次性密码且零写入 MutationCache，关窗后立即跳登录页', async () => {
    for (const revokeTiming of ['before_post_resolves', 'after_post_resolves'] as const) {
      const user = userEvent.setup()
      const oneTimeSecret = `Tmp#${revokeTiming === 'before_post_resolves' ? 'Before99' : 'After88'}!`
      let resolveResetPost!: () => void
      const resetPostGate = new Promise<void>((resolve) => {
        resolveResetPost = resolve
      })
      let markPostStarted!: () => void
      const postStartedGate = new Promise<void>((resolve) => {
        markPostStarted = resolve
      })

      server.use(
        http.post('*/api/v1/session/refresh', () =>
          HttpResponse.json(responseExamples.refreshSession['200'], { status: 200 }),
        ),
        http.get('*/api/v1/session/me', () => HttpResponse.json(makePlatformSession(), { status: 200 })),
        http.get('*/api/v1/platform/admins', () =>
          HttpResponse.json({ items: [SELF_ADMIN], total: 1, page: 1, page_size: 20 }, { status: 200 }),
        ),
        http.post('*/api/v1/platform/admins/:account_id/reset-password', async () => {
          markPostStarted()
          await resetPostGate
          return HttpResponse.json(
            {
              account_id: SELF_ADMIN.account_id,
              temporary_password: oneTimeSecret,
              password_change_required: true,
              revoked_session_count: 1,
            },
            { status: 200 },
          )
        }),
      )

      const store = createSessionStore()
      const queryClient = createAppQueryClient()
      const manager = createSessionManager({
        store,
        queryClient,
        lockProvider: createInMemoryLockProvider(),
        broadcastChannel: createNoopChannel(),
      })
      setDefaultApiRuntime(manager.apiRuntime)

      const router = createAppRouter({
        queryClient,
        sessionManager: manager,
        history: createMemoryHistory({ initialEntries: ['/platform/admins'] }),
      })
      const view = render(<RouterProvider router={router} />)

      try {
        const table = await screen.findByRole('grid', { name: '平台管理员列表' })
        const selfRow = within(table).getByRole('row', { name: 'admin' })
        await user.click(within(selfRow).getByRole('button', { name: '重置密码' }))

        const confirmDialog = await screen.findByRole('alertdialog')
        const clickPromise = user.click(within(confirmDialog).getByRole('button', { name: '确认重置' }))
        await postStartedGate

        const originEpoch = store.getState().sessionVersion
        if (revokeTiming === 'before_post_resolves') {
          // 模拟 SSE session_closed(revoked) 在 POST HTTP 响应到达前先行触发
          await act(async () => {
            await manager.apiRuntime.onSessionRevoked(
              Object.assign(new Error('revoked'), {
                response: { code: ErrorCode.AUTH_SESSION_REVOKED, message: '会话已撤销', detail: null },
              }) as never,
              originEpoch,
            )
          })
          // 挂起期间其他普通业务请求被硬拦截，不会误发旧令牌请求
          expect(manager.apiRuntime.isRequestBlockedByHold?.('GET', '/api/v1/platform/admins')).toBe(true)
          resolveResetPost()
        } else {
          resolveResetPost()
        }

        await clickPromise
        const codeNode = await screen.findByTestId('temporary-password-value')
        expect(codeNode.textContent).toBe(oneTimeSecret)

        if (revokeTiming === 'after_post_resolves') {
          // 模拟 SSE session_closed(revoked) 在弹窗刚打开后紧随到达，弹窗不得被销毁跳页
          await act(async () => {
            await manager.apiRuntime.onSessionRevoked(
              Object.assign(new Error('revoked'), {
                response: { code: ErrorCode.AUTH_SESSION_REVOKED, message: '会话已撤销', detail: null },
              }) as never,
              originEpoch,
            )
          })
          expect(screen.getByTestId('temporary-password-value').textContent).toBe(oneTimeSecret)
          expect(router.state.location.pathname).toBe('/platform/admins')
        }

        // MutationCache 中绝不包含明文临时密码
        const serializedMutations = JSON.stringify(
          queryClient
            .getMutationCache()
            .getAll()
            .map((m) => m.state.data),
        )
        expect(serializedMutations).not.toContain(oneTimeSecret)

        // 点击关闭弹窗后立即清空凭据并跳转登录页
        await user.click(screen.getByRole('button', { name: '我已保存，关闭' }))
        await waitFor(() => {
          expect(router.state.location.pathname).toBe('/login')
          expect(store.getState().accessToken).toBeNull()
        })
      } finally {
        view.unmount()
        manager.dispose()
      }
    }
  })

  test('M-08: /select-tenant 在活跃租户会话遭 403 ANNOUNCEMENT_ACK_REQUIRED 拦截时挂载 UrgentOverlay，确认平台强制公告后自动恢复加载工作区列表', async () => {
    const user = userEvent.setup()
    let acked = false
    const versionId = '00000000-0000-4000-8000-00000000a801'
    const enforcedPlatformAnn: MyAnnouncementItem = {
      source: AnnouncementSource.platform,
      announcement_id: '00000000-0000-4000-8000-00000000a800',
      version_id: versionId,
      version_no: 1,
      title: '平台全员安全必读公告',
      summary: '确认后恢复切换工作区',
      level: NotificationLevel.urgent,
      enforced: true,
      min_read_seconds: 0,
      pinned: true,
      status: AnnouncementVersionStatus.active,
      activated_at: '2026-12-06T08:00:00Z',
      expires_at: null,
      first_viewed_at: null,
      acknowledged_at: null,
      dismissed_at: null,
      ack_available_at: '2026-12-06T08:00:00Z',
    }

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(responseExamples.refreshSession['200'], { status: 200 }),
      ),
      http.get('*/api/v1/session/me', () => HttpResponse.json(makeTenantSession(), { status: 200 })),
      http.get('*/api/v1/session/tenants', () => {
        if (!acked) {
          return HttpResponse.json(
            {
              code: ErrorCode.ANNOUNCEMENT_ACK_REQUIRED,
              message: '您有必须阅读并确认的紧急公告，请确认后再继续操作',
              detail: { pending_count: 1 },
            },
            { status: 403 },
          )
        }
        return HttpResponse.json(
          {
            items: [
              {
                tenant_id: '00000000-0000-4000-8000-000000000102',
                code: 'beta',
                name: '华南零售',
                status: MyTenantStatus.ready,
                can_enter: true,
                unavailable_reason: null,
                employee: {
                  employee_id: '00000000-0000-4000-8000-000000000202',
                  display_name: '张伟',
                  primary_department_name: '技术部',
                },
              },
            ],
            total: 1,
            page: 1,
            page_size: 100,
          },
          { status: 200 },
        )
      }),
      http.get('*/api/v1/me/announcements/pending', () =>
        HttpResponse.json(
          {
            server_now: '2026-12-06T08:05:00Z',
            urgent_pending: acked ? [] : [enforcedPlatformAnn],
            important_unread: [],
            active_banners: [],
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/me/announcements/:source/:version_id', () =>
        HttpResponse.json(
          {
            ...enforcedPlatformAnn,
            content: {
              type: 'doc',
              content: [{ type: 'paragraph', content: [{ type: 'text', text: '请阅读并确认本安全公告。' }] }],
            },
            server_now: '2026-12-06T08:05:00Z',
          },
          { status: 200 },
        ),
      ),
      http.post('*/api/v1/me/announcements/:source/:version_id/view', () =>
        HttpResponse.json(
          {
            version_id: versionId,
            first_viewed_at: '2026-12-06T08:05:00Z',
            ack_available_at: '2026-12-06T08:05:00Z',
            server_now: '2026-12-06T08:05:00Z',
          },
          { status: 200 },
        ),
      ),
      http.post('*/api/v1/me/announcements/:source/:version_id/ack', () => {
        acked = true
        return HttpResponse.json(
          {
            version_id: versionId,
            acknowledged_at: '2026-12-06T08:05:02Z',
          },
          { status: 200 },
        )
      }),
    )

    const store = createSessionStore()
    const queryClient = createAppQueryClient()
    const manager = createSessionManager({
      store,
      queryClient,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
    })
    setDefaultApiRuntime(manager.apiRuntime)

    const router = createAppRouter({
      queryClient,
      sessionManager: manager,
      history: createMemoryHistory({ initialEntries: ['/select-tenant'] }),
    })
    render(<RouterProvider router={router} />)

    try {
      expect(await screen.findByText('平台全员安全必读公告')).toBeInTheDocument()
      const ackBtn = await screen.findByTestId('urgent-overlay-confirm-btn')
      await waitFor(() => {
        expect(ackBtn).not.toBeDisabled()
      })
      await user.click(ackBtn)

      // 确认完成后门禁自动解除，工作区卡片自动加载呈现
      expect(await screen.findByText('华南零售')).toBeInTheDocument()
      expect(store.getState().announcementAckBlocked).toBe(false)
    } finally {
      manager.dispose()
    }
  })

  test('M-10: 加载同会话已保存决定但未完成续跑的历史会话时，不自动静默执行，渲染显式「继续完成 / 放弃本批次」操作条', async () => {
    const user = userEvent.setup()
    const convId = '00000000-0000-4000-8000-00000000e810'
    const confId = '00000000-0000-4000-8000-00000000c810'
    let chatCallCount = 0
    let savedDecisionPayload: unknown = null

    const stalledCard: AiConfirmationCardPayload = {
      confirmation_id: confId,
      tool_call_id: 'tc-stalled-1',
      tool_name: 'announcement_update_draft',
      tool_title: '修改公告草稿',
      description: '更新草稿标题',
      fields: [{ label: '标题', value: '新标题' }],
      target_display_name: '年度总结通知',
      expires_at: '2099-12-31T23:59:59Z',
      state: AiConfirmationState.open,
      decision: AiConfirmationDecision.approved,
      void_reason: null,
      outcome: null,
    }

    server.use(
      http.get('*/api/v1/tenant/ai/conversations', () =>
        HttpResponse.json(
          {
            items: [
              {
                conversation_id: convId,
                title: '中断的草稿修改会话',
                created_at: '2026-12-06T09:00:00Z',
                last_message_at: '2026-12-06T09:01:00Z',
                has_pending_confirmation: false,
              },
            ],
            total: 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/tenant/ai/conversations/:conversation_id', () =>
        HttpResponse.json(
          {
            conversation_id: convId,
            title: '中断的草稿修改会话',
            created_at: '2026-12-06T09:00:00Z',
            last_message_at: '2026-12-06T09:01:00Z',
            has_pending_confirmation: false,
            messages: [
              {
                id: 'msg-u-1',
                role: 'user',
                parts: [{ type: 'text', text: '帮我改草稿标题' }],
              },
              {
                id: 'msg-a-1',
                role: 'assistant',
                parts: [
                  {
                    type: 'tool-announcement_update_draft',
                    toolCallId: 'tc-stalled-1',
                    state: 'input-available',
                    input: { title: '新标题' },
                  },
                ],
              },
            ],
            pending_confirmations: [stalledCard],
          },
          { status: 200 },
        ),
      ),
      http.post('*/api/v1/tenant/ai/conversations/:conversation_id/chat', () => {
        chatCallCount += 1
        return new HttpResponse('', { status: 200 })
      }),
      http.post('*/api/v1/tenant/ai/confirmations/:confirmation_id/decision', async ({ request }) => {
        savedDecisionPayload = await request.json()
        return HttpResponse.json(
          {
            confirmation_id: confId,
            decision: AiConfirmationDecision.rejected,
            void_reason: 'user_cancelled_batch',
            batch_complete: true,
          },
          { status: 200 },
        )
      }),
    )

    const store = createSessionStore()
    const queryClient = createAppQueryClient()
    const manager = createSessionManager({
      store,
      queryClient,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
    })
    store.getState().setAccessToken('test-token', 3600)
    store.getState().setSession(makeTenantSession())
    store.getState().setInitialized(true)
    setDefaultApiRuntime(manager.apiRuntime)

    const contextStore = createAiPageContextStore()
    contextStore.getState().setSidebarOpen(true)

    const rootRoute = createRootRoute({
      component: () => (
        <QueryClientProvider client={queryClient}>
          <AiAssistantSidebar sessionManager={manager} contextStore={contextStore} />
        </QueryClientProvider>
      ),
    })
    const catchAllRoute = createRoute({
      getParentRoute: () => rootRoute,
      path: '$',
      component: () => null,
    })
    const routeTree = rootRoute.addChildren([catchAllRoute])
    const router = createRouter({
      routeTree,
      history: createMemoryHistory({ initialEntries: ['/system/users'] }),
    })
    render(<RouterProvider router={router} />)

    try {
      await user.click(await screen.findByTestId('ai-history-toggle-btn'))
      await user.click(await screen.findByText('中断的草稿修改会话'))

      const recoveryRegion = await screen.findByTestId('ai-stalled-batch-recovery')
      expect(recoveryRegion).toBeInTheDocument()
      // 读历史绝不自动发起 chat 流
      expect(chatCallCount).toBe(0)
      expect(screen.getByTestId('ai-sender-input')).toBeDisabled()

      // 点击「放弃本批次」显式关闭悬挂批次并恢复输入框可用
      await user.click(screen.getByTestId('ai-cancel-stalled-batch-btn'))
      await waitFor(() => {
        expect(savedDecisionPayload).toEqual({ decision: 'cancel_batch' })
        expect(screen.queryByTestId('ai-stalled-batch-recovery')).not.toBeInTheDocument()
        expect(screen.getByTestId('ai-sender-input')).not.toBeDisabled()
      })
    } finally {
      manager.dispose()
    }
  })
})
