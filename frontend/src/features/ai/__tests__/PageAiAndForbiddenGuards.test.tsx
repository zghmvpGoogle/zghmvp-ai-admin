import { readdirSync, readFileSync } from 'node:fs'
import { join, relative, resolve } from 'node:path'

import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  AnnouncementStatus,
  NotificationLevel,
  SessionType,
  type AnnouncementDetailResponse,
  type CurrentSessionResponse,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { AiFill } from '@/features/ai/components/AiFill'
import { AiFilter } from '@/features/ai/components/AiFilter'
import { AiSummary } from '@/features/ai/components/AiSummary'
import { AiWritingAssist } from '@/features/ai/components/AiWritingAssist'
import { AI_PERMISSIONS } from '@/features/ai/constants'
import {
  GLOBAL_AI_SIDEBAR_ALLOWED_IMPORTERS,
  GLOBAL_AI_SIDEBAR_COMPONENT_NAMES,
  PAGE_AI_ALLOWED_IMPORTERS,
  PAGE_AI_COMPONENT_NAMES,
  SIGNED_FORBIDDEN_PAGE_AI_ROUTES,
} from '@/features/ai/page-ai-allowlist'
import { AnnouncementEditorPage } from '@/features/announcements/components/AnnouncementEditorPage'
import { PlatformLayout } from '@/features/platform/components/PlatformLayout'
import { TenantLayout } from '@/features/session/components/TenantLayout'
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

function makeTenantSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: 1,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000011',
      username: 'zhangming',
      display_name: '张明',
      email: 'zhangming@alpha.example.com',
    },
    tenant: { tenant_id: '00000000-0000-4000-8000-000000000101', code: 'alpha', name: '华东示范单位' },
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

function makePlatformSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.platform,
    session_version: 1,
    password_change_required: false,
    can_enter_platform: true,
    account: {
      account_id: '00000000-0000-4000-8000-000000000001',
      username: 'platform_admin',
      display_name: '平台管理员',
      email: 'admin@platform.example.com',
    },
    tenant: null,
    employee: null,
    menus: [{ key: 'platform.ai_providers', title: 'AI 供应商', path: '/platform/ai-providers' }],
    permissions,
  }
}

function buildManager(session: CurrentSessionResponse | null) {
  const queryClient = createAppQueryClient()
  const store = createSessionStore()
  const manager = createSessionManager({
    store,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  if (session) {
    store.getState().setAccessToken('test-token', 3600)
    store.getState().setSession(session)
  }
  store.getState().setInitialized(true)
  setDefaultApiRuntime(manager.apiRuntime)
  return { manager, queryClient }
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

function walkTsFiles(dir: string): string[] {
  const result: string[] = []
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const fullPath = join(dir, entry.name)
    if (entry.isDirectory()) {
      if (entry.name === 'generated' || entry.name === '__tests__') {
        continue
      }
      result.push(...walkTsFiles(fullPath))
    } else if (/\.(ts|tsx)$/.test(entry.name) && !/\.test\.(ts|tsx)$/.test(entry.name)) {
      result.push(fullPath)
    }
  }
  return result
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

describe('页面级 AI 组件行为与防越权测试 (F3)', () => {
  it('<AiFilter> 解析意图、展示中文说明与 unresolved，点击「回填到筛选栏」仅回填不自动查询', async () => {
    const user = userEvent.setup()
    const appliedFilters: Array<Record<string, unknown>> = []

    server.use(
      http.post('/api/v1/tenant/ai/list-filter', () =>
        HttpResponse.json({
          filter: { keyword: '销售', member_status: 'active' },
          explanation: '筛选关键字包含「销售」且状态正常的成员',
          unresolved: ['财务部不在您的可见范围内，已忽略'],
        }),
      ),
    )

    const { manager, queryClient } = buildManager(
      makeTenantSession([AI_PERMISSIONS.assistantUse, 'user:employee:read']),
    )

    render(
      <QueryClientProvider client={queryClient}>
        <AiFilter
          pageKey="users.employees"
          currentFilter={{}}
          sessionManager={manager}
          onApply={(filter) => {
            appliedFilters.push(filter)
          }}
        />
      </QueryClientProvider>,
    )

    await user.click(screen.getByTestId('ai-filter-trigger'))
    await user.type(await screen.findByTestId('ai-filter-input'), '找销售部在职员工和财务部人员')
    await user.click(screen.getByTestId('ai-filter-generate-btn'))

    expect(await screen.findByTestId('ai-filter-result')).toHaveTextContent('筛选关键字包含「销售」且状态正常的成员')
    expect(screen.getByTestId('ai-filter-unresolved')).toHaveTextContent('财务部不在您的可见范围内')
    expect(appliedFilters).toHaveLength(0)

    await user.click(screen.getByTestId('ai-filter-apply-btn'))
    expect(appliedFilters).toEqual([{ keyword: '销售', member_status: 'active' }])
  })

  it('<AiSummary> 严禁提交前端行数据（仅提交 list_query 或 record_id），渲染脱敏说明与 Markdown', async () => {
    const user = userEvent.setup()
    let capturedBody: Record<string, unknown> | null = null

    server.use(
      http.post('/api/v1/tenant/ai/record-summary', async ({ request }) => {
        capturedBody = (await request.json()) as Record<string, unknown>
        return HttpResponse.json({
          summary_markdown: '### 员工概况\n- 共纳入 **2** 名可见成员，手机号已自动脱敏处理。',
          record_count: 2,
        })
      }),
    )

    const { manager, queryClient } = buildManager(
      makeTenantSession([AI_PERMISSIONS.assistantUse, 'user:employee:read']),
    )

    // 即便调用方误传入多余键（如 rows / items），组件内部严格白名单清洗后也绝不外发
    render(
      <QueryClientProvider client={queryClient}>
        <AiSummary
          pageKey="users.employees"
          target={{
            list_query: {
              page: 1,
              page_size: 20,
              keyword: '销售',
              rows: [{ phone: '13800138001' }],
            },
          }}
          sessionManager={manager}
        />
      </QueryClientProvider>,
    )

    await user.click(screen.getByTestId('ai-summary-trigger-users.employees'))
    const dialog = await screen.findByTestId('ai-summary-dialog-users.employees')
    expect(dialog).toHaveTextContent('已按字段策略与外发清单处理')
    expect(await screen.findByTestId('ai-summary-content-users.employees')).toHaveTextContent('共纳入')
    expect(capturedBody).not.toBeNull()
    expect(JSON.stringify(capturedBody)).not.toContain('13800138001')
    expect(JSON.stringify(capturedBody)).not.toContain('rows')
  })

  it('<AiFill> 展示差异预览与 unresolved，剔除禁止字段并仅回填草稿不自动保存', async () => {
    const user = userEvent.setup()
    const filledPayloads: Array<Record<string, unknown>> = []

    server.use(
      http.post('/api/v1/tenant/ai/form-fill', () =>
        HttpResponse.json({
          values: {
            title: '系统升级维护通知',
            level: 'important',
            pinned: true,
            enforced: true,
            min_read_seconds: 30,
            collaborators: ['emp-9'],
            targets: { all: true, departments: [], roles: [], groups: [], employees: ['emp-1'] },
          },
          unresolved: ['强制模式（enforced）禁止由 AI 自动填写'],
        }),
      ),
    )

    const { manager, queryClient } = buildManager(
      makeTenantSession([AI_PERMISSIONS.assistantUse, 'announcement:draft:edit']),
    )

    render(
      <QueryClientProvider client={queryClient}>
        <AiFill
          formKey="announcements.edit"
          currentValues={{ title: '', level: 'normal', pinned: false }}
          sessionManager={manager}
          onFill={(values) => {
            filledPayloads.push(values)
          }}
        />
      </QueryClientProvider>,
    )

    await user.click(screen.getByTestId('ai-fill-trigger'))
    await user.type(await screen.findByTestId('ai-fill-input'), '发重要置顶公告并开启强制模式')
    await user.click(screen.getByTestId('ai-fill-generate-btn'))

    expect(await screen.findByTestId('ai-fill-preview')).toHaveTextContent('系统升级维护通知')
    expect(screen.getByTestId('ai-fill-unresolved')).toHaveTextContent('强制模式')
    await user.click(screen.getByTestId('ai-fill-apply-btn'))

    expect(filledPayloads).toHaveLength(1)
    expect(filledPayloads[0]).not.toHaveProperty('enforced')
    expect(filledPayloads[0]).not.toHaveProperty('min_read_seconds')
    expect(filledPayloads[0]).not.toHaveProperty('collaborators')
    expect(filledPayloads[0]?.targets as Record<string, unknown>).not.toHaveProperty('employees')
  })

  it('<AiWritingAssist> 渲染只读 RichTextView 预览并支持「替换正文」与「插入正文」，绝不自动保存', async () => {
    const user = userEvent.setup()
    let replaced = false
    let inserted = false

    server.use(
      http.post('/api/v1/tenant/ai/writing-assist', () =>
        HttpResponse.json({
          content: {
            type: 'doc',
            content: [{ type: 'paragraph', content: [{ type: 'text', text: '这是 AI 起草的合规公告正文。' }] }],
          },
          content_markdown: '这是 AI 起草的合规公告正文。',
          title_suggestion: '建议标题：例行升级',
          summary_suggestion: '建议摘要：周六凌晨维护',
        }),
      ),
    )

    const { manager, queryClient } = buildManager(
      makeTenantSession([AI_PERMISSIONS.assistantUse, 'announcement:draft:edit']),
    )

    render(
      <QueryClientProvider client={queryClient}>
        <AiWritingAssist
          formKey="announcements.edit"
          current={{ title: '', content: { type: 'doc', content: [{ type: 'paragraph' }] } }}
          sessionManager={manager}
          onReplaceContent={() => {
            replaced = true
          }}
          onInsertContent={() => {
            inserted = true
          }}
        />
      </QueryClientProvider>,
    )

    await user.click(screen.getByTestId('ai-writing-mode-draft'))
    await user.type(await screen.findByTestId('ai-writing-instruction'), '写一条例行升级公告')
    await user.click(screen.getByTestId('ai-writing-generate-btn'))

    expect(await screen.findByTestId('ai-writing-preview')).toHaveTextContent('这是 AI 起草的合规公告正文。')
    await user.click(screen.getByTestId('ai-writing-replace-btn'))
    expect(replaced).toBe(true)
    expect(inserted).toBe(false)
  })

  it('缺少 ai:assistant:use 或对应业务权限时所有页面级 AI 入口自动隐藏', () => {
    const { manager, queryClient } = buildManager(makeTenantSession(['user:employee:read', 'announcement:draft:edit']))

    render(
      <QueryClientProvider client={queryClient}>
        <AiFilter pageKey="users.employees" sessionManager={manager} onApply={() => {}} />
        <AiSummary pageKey="users.employees" target={{ list_query: {} }} sessionManager={manager} />
        <AiFill formKey="announcements.edit" currentValues={{}} sessionManager={manager} onFill={() => {}} />
        <AiWritingAssist
          formKey="announcements.edit"
          current={{}}
          sessionManager={manager}
          onReplaceContent={() => {}}
          onInsertContent={() => {}}
        />
      </QueryClientProvider>,
    )

    expect(screen.queryByTestId('ai-filter-trigger')).not.toBeInTheDocument()
    expect(screen.queryByTestId('ai-summary-trigger-users.employees')).not.toBeInTheDocument()
    expect(screen.queryByTestId('ai-fill-trigger')).not.toBeInTheDocument()
    expect(screen.queryByTestId('ai-writing-assist-bar')).not.toBeInTheDocument()
  })
})

describe('禁止页面与平台端机器防线（静态扫描 + 渲染校验）(F3)', () => {
  it('静态源码扫描：页面级 AI 组件与全局侧栏绝不出现在签定白名单之外的任何源码文件', () => {
    const srcRoot = resolve(process.cwd(), 'src')
    const allFiles = walkTsFiles(srcRoot)

    const pageAiAllowedSet = new Set<string>(PAGE_AI_ALLOWED_IMPORTERS)
    const sidebarAllowedSet = new Set<string>(GLOBAL_AI_SIDEBAR_ALLOWED_IMPORTERS)

    const pageAiRegex = new RegExp(`\\b(${PAGE_AI_COMPONENT_NAMES.join('|')})\\b`)
    const sidebarRegex = new RegExp(`\\b(${GLOBAL_AI_SIDEBAR_COMPONENT_NAMES.join('|')})\\b`)

    const violations: string[] = []

    for (const filePath of allFiles) {
      const rel = relative(srcRoot, filePath).replaceAll('\\', '/')
      if (rel.startsWith('features/ai/')) {
        continue
      }
      const content = readFileSync(filePath, 'utf-8')
      if (pageAiRegex.test(content) && !pageAiAllowedSet.has(rel)) {
        violations.push(`禁止文件引用页面级 AI 组件: ${rel}`)
      }
      if (sidebarRegex.test(content) && !sidebarAllowedSet.has(rel)) {
        violations.push(`禁止文件引用全局 AI 助手侧栏: ${rel}`)
      }
    }

    expect(violations).toEqual([])
  })

  const titles = {
    '/platform/admins': '平台管理员',
    '/platform/plans': '功能套餐',
    '/platform/tenants': '租户管理',
    '/platform/ai-providers': 'AI 供应商与模型',
    '/platform/announcements/new': '公告内容',
    '/login': '账号登录',
    '/change-password': '首次登录修改密码',
    '/select-tenant': '选择工作区',
    '/profile': '个人中心',
    '/system/settings': '系统参数',
    '/system/dictionaries': '数据字典类型',
    '/system/audit': /^审计日志 · /,
    '/system/roles': '角色权限',
  }

  for (const [group, paths] of Object.entries(SIGNED_FORBIDDEN_PAGE_AI_ROUTES)) {
    it.each(paths)('%s 实际页面禁止挂载页面级 AI', async (path) => {
      const session =
        group === 'platform'
          ? makePlatformSession([
              AI_PERMISSIONS.assistantUse,
              'platform:admin:read',
              'platform:plan:read',
              'platform:tenant:read',
              'platform:ai:read',
              'platform:announcement:read',
              'platform:announcement:draft:edit',
            ])
          : group === 'tenantForbidden'
            ? makeTenantSession([
                AI_PERMISSIONS.assistantUse,
                'setting:config:read',
                'role:role:read',
                'dictionary:type:read',
                'audit:log:read',
                'user:employee:read',
                'announcement:draft:edit',
              ])
            : path === '/login'
              ? null
              : {
                  ...makePlatformSession([]),
                  session_type: SessionType.pending_tenant,
                  password_change_required: path === '/change-password',
                  menus: [],
                }
      const { manager, queryClient } = buildManager(session)
      const router = createAppRouter({
        queryClient,
        sessionManager: manager,
        history: createMemoryHistory({ initialEntries: [path] }),
      })
      const { unmount } = render(
        <QueryClientProvider client={queryClient}>
          <RouterProvider router={router} />
        </QueryClientProvider>,
      )
      try {
        if (group === 'public') {
          await screen.findByText(titles[path])
        } else {
          await within(await screen.findByRole('main')).findByText(titles[path])
        }
        expect(router.state.location.pathname).toBe(path)
        expect(screen.queryAllByTestId(/^ai-(filter|summary|fill|writing)-/)).toHaveLength(0)
        if (group !== 'tenantForbidden') {
          expect(screen.queryByTestId('ai-assistant-toggle-btn')).not.toBeInTheDocument()
          expect(screen.queryByTestId('ai-assistant-sidebar')).not.toBeInTheDocument()
        }
      } finally {
        unmount()
        manager.dispose()
        queryClient.clear()
      }
    })
  }

  it('PlatformLayout 绝不挂载全局 AI 助手侧栏与按钮；AnnouncementEditorPage 在 platform 或已发布态绝不渲染页面级 AI', async () => {
    const platformSession = makePlatformSession([
      AI_PERMISSIONS.assistantUse,
      'platform:announcement:draft:edit',
      'platform:announcement:read',
    ])
    const { manager: platformManager, queryClient: platformQc } = buildManager(platformSession)

    server.use(http.get('/api/v1/platform/announcements/target-options', () => HttpResponse.json({ items: [] })))

    const { unmount } = renderWithRouter(
      <QueryClientProvider client={platformQc}>
        <PlatformLayout sessionManager={platformManager}>
          <AnnouncementEditorPage workspace="platform" mode="new" sessionManager={platformManager} />
        </PlatformLayout>
      </QueryClientProvider>,
      '/platform/announcements/new',
    )

    await waitFor(() => {
      expect(screen.getByText('公告内容')).toBeInTheDocument()
    })
    expect(screen.queryByTestId('ai-assistant-toggle-btn')).not.toBeInTheDocument()
    expect(screen.queryByTestId('ai-assistant-sidebar')).not.toBeInTheDocument()
    expect(screen.queryByTestId('ai-fill-trigger')).not.toBeInTheDocument()
    expect(screen.queryByTestId('ai-writing-assist-bar')).not.toBeInTheDocument()
    unmount()

    // 租户公告已发布态不渲染 AiFill 与 AiWritingAssist；但 TenantLayout 挂载全局 AI 助手入口按钮
    const tenantSession = makeTenantSession([
      AI_PERMISSIONS.assistantUse,
      'announcement:item:read',
      'announcement:draft:edit',
    ])
    const { manager: tenantManager, queryClient: tenantQc } = buildManager(tenantSession)

    const publishedDetail: AnnouncementDetailResponse = {
      id: '00000000-0000-4000-8000-00000000d901',
      title: '已发布公告',
      summary: '摘要',
      content: { type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'text', text: '正文' }] }] },
      level: NotificationLevel.normal,
      enforced: false,
      min_read_seconds: 0,
      pinned: false,
      status: AnnouncementStatus.published,
      current_version_no: 1,
      version: 2,
      targets: { all: true, departments: [], roles: [], groups: [], employees: [] },
      scheduled_at: null,
      expires_at: null,
      owner_id: '00000000-0000-4000-8000-000000000201',
      owner_name: '张明',
      created_at: '2026-12-05T10:00:00Z',
      updated_at: '2026-12-05T10:00:00Z',
      revoked_at: null,
      revoke_reason: null,
      can_edit: true,
      can_manage_collaborators: false,
      collaborators: [],
      versions: [],
    }

    server.use(
      http.get('/api/v1/tenant/announcements/target-options', () => HttpResponse.json({ items: [] })),
      http.get(`/api/v1/tenant/announcements/${publishedDetail.id}`, () => HttpResponse.json(publishedDetail)),
    )

    renderWithRouter(
      <QueryClientProvider client={tenantQc}>
        <TenantLayout sessionManager={tenantManager}>
          <AnnouncementEditorPage
            workspace="tenant"
            mode="edit"
            announcementId={publishedDetail.id}
            sessionManager={tenantManager}
          />
        </TenantLayout>
      </QueryClientProvider>,
      `/system/announcements/${publishedDetail.id}`,
    )

    await waitFor(() => {
      expect(screen.getByTestId('ai-assistant-toggle-btn')).toBeInTheDocument()
      expect(screen.getByDisplayValue('已发布公告')).toBeInTheDocument()
    })
    expect(screen.queryByTestId('ai-fill-trigger')).not.toBeInTheDocument()
    expect(screen.queryByTestId('ai-writing-assist-bar')).not.toBeInTheDocument()
  })
})
