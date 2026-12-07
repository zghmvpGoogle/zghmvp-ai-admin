import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  FileCategory,
  FileStatus,
  SessionType,
  type CurrentSessionResponse,
  type TenantFileListItem,
  type TenantStorageUsageResponse,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'
import { fillProDateTimePicker, selectProOption } from '@/test/pro-controls-helpers'

const server = setupServer(...handlers)
const TENANT_ID = '00000000-0000-4000-8000-000000000101'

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
    session_version: 2,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000010',
      username: 'ops_admin',
      display_name: '运维管理员',
      email: 'ops@alpha.example.com',
    },
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '开发租户 Alpha' },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000201',
      employee_no: 'EMP002',
      display_name: '运维管理员',
      primary_department: { department_id: '00000000-0000-4000-8000-000000000300', name: '运维部' },
    },
    menus: [{ key: 'tenant.files', title: '文件管理', path: '/system/files' }],
    permissions,
    display: { watermark: { enabled: false, text: '运维管理员 ops_admin' } },
  }
}

function makeUsage(): TenantStorageUsageResponse {
  return {
    used_bytes: 52_428_800,
    quota_bytes: 524_288_000,
    file_count: 3,
    calibrated_at: '2026-12-05T08:00:00Z',
    by_category: [
      { category: FileCategory.export, bytes: 31_457_280, count: 2 },
      { category: FileCategory.staged_upload, bytes: 20_971_520, count: 1 },
    ],
  }
}

function makeFiles(): TenantFileListItem[] {
  return [
    {
      file_id: '00000000-0000-4000-8000-000000003001',
      category: FileCategory.export,
      status: FileStatus.bound,
      original_name: '员工名册_20261205.xlsx',
      extension: 'xlsx',
      size_bytes: 1_048_576,
      owner: {
        employee_id: '00000000-0000-4000-8000-000000000201',
        display_name: '李明',
        employee_no: 'EMP001',
      },
      bound_object: { object_type: 'export_job', object_id: 'exp-001' },
      created_at: '2026-12-05T08:00:00Z',
      purge_after: '2026-12-12T08:00:00Z',
    },
    {
      file_id: '00000000-0000-4000-8000-000000003002',
      category: FileCategory.staged_upload,
      status: FileStatus.staged,
      original_name: '导入草稿_部门调整.csv',
      extension: 'csv',
      size_bytes: 204_800,
      owner: {
        employee_id: '00000000-0000-4000-8000-000000000202',
        display_name: '王芳',
        employee_no: 'EMP002',
      },
      bound_object: null,
      created_at: '2026-12-04T09:00:00Z',
      purge_after: '2026-12-05T09:00:00Z',
    },
  ]
}

function mountFilesApp() {
  const queryClient = createAppQueryClient()
  const manager = createSessionManager({
    store: sessionStore,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  setDefaultApiRuntime(manager.apiRuntime)

  const router = createAppRouter({
    queryClient,
    sessionManager: manager,
    history: createMemoryHistory({ initialEntries: ['/system/files'] }),
  })

  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )

  return { manager }
}

describe('FilesPage 租户文件管理', () => {
  beforeAll(() => {
    server.listen({ onUnhandledFrame: 'error' })
  })

  afterEach(() => {
    server.resetHandlers()
    setDefaultApiRuntime(null)
    act(() => {
      sessionStore.getState().reset()
    })
  })

  afterAll(() => {
    server.close()
  })

  test('展示存储用量 Meter 与分类明细、只读文件台账（无下载/删除/storage_key）、筛选与日期校验', async () => {
    const user = userEvent.setup()
    const files = makeFiles()
    let lastRequestedCategory: string | null = null
    let lastRequestedKeyword: string | null = null

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json({
          access_token: 'tenant-access-token',
          expires_in: 900,
          session_type: SessionType.tenant,
          session_version: 2,
          tenant_id: TENANT_ID,
          password_change_required: false,
        }),
      ),
      http.get('*/api/v1/session/me', () => HttpResponse.json(makeTenantSession(['file:item:read']))),
      http.get('*/api/v1/me/tasks', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })),
      http.get('*/api/v1/tenant/files/usage', () => HttpResponse.json(makeUsage())),
      http.get('*/api/v1/tenant/files', ({ request }) => {
        const url = new URL(request.url)
        lastRequestedCategory = url.searchParams.get('category')
        lastRequestedKeyword = url.searchParams.get('keyword')
        const filtered = files.filter((item) => {
          if (lastRequestedCategory && item.category !== lastRequestedCategory) {
            return false
          }
          if (lastRequestedKeyword && !item.original_name.includes(lastRequestedKeyword)) {
            return false
          }
          return true
        })
        return HttpResponse.json({
          items: filtered,
          total: filtered.length,
          page: 1,
          page_size: 20,
        })
      }),
    )

    const { manager } = mountFilesApp()

    // Storage Meter & per-category breakdown
    expect(await screen.findByText('存储空间配额用量')).toBeInTheDocument()
    expect(screen.getByTestId('storage-used-bytes')).toHaveTextContent('50 MB')
    expect(screen.getByTestId('storage-quota-bytes')).toHaveTextContent('500 MB')
    expect(screen.getByText('10%')).toBeInTheDocument()
    expect(screen.getByRole('meter')).toBeInTheDocument()

    // Table renders files read-only
    expect(await screen.findByText('员工名册_20261205.xlsx')).toBeInTheDocument()
    expect(screen.getByText('导入草稿_部门调整.csv')).toBeInTheDocument()
    expect(screen.getByText('1 MB')).toBeInTheDocument()

    // Strictly read-only: no download/delete action buttons or storage_key/sha256 columns
    expect(screen.queryByRole('button', { name: /下载/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /删除/ })).not.toBeInTheDocument()
    expect(screen.queryByText(/storage_key|sha256/i)).not.toBeInTheDocument()

    // Filter by category and keyword
    await selectProOption(user, screen.getByLabelText('文件类别'), '导出文件')
    await user.type(screen.getByLabelText('文件名'), '员工名册')
    await user.click(screen.getByRole('button', { name: '查询' }))

    await waitFor(() => {
      expect(lastRequestedCategory).toBe(FileCategory.export)
      expect(lastRequestedKeyword).toBe('员工名册')
    })
    expect(screen.queryByText('导入草稿_部门调整.csv')).not.toBeInTheDocument()
    expect(screen.getByText('员工名册_20261205.xlsx')).toBeInTheDocument()

    // Expand advanced filters to test date range validation: created_from > created_to
    const expandButton = screen.queryByRole('button', { name: /展开/ })
    if (expandButton) {
      await user.click(expandButton)
    }
    await fillProDateTimePicker(user, screen.getByRole('group', { name: '创建起始日期' }), '2026-12-10')
    await fillProDateTimePicker(user, screen.getByRole('group', { name: '创建截止日期' }), '2026-12-01')
    await user.click(screen.getByRole('button', { name: '查询' }))

    expect(await screen.findByText('创建起始日期不能晚于截止日期')).toBeInTheDocument()

    manager.dispose()
  })
})
