import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  DictionaryItemColor,
  DictionaryStatus,
  ErrorCode,
  SessionType,
  type CreateDictionaryItemRequest,
  type CreateDictionaryTypeRequest,
  type CurrentSessionResponse,
  type DictionaryTypeDetailResponse,
  type ReorderDictionaryItemsRequest,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { computeReorderedItems } from '@/features/dictionaries/utils/reorder'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)
const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const BUILTIN_TYPE_ID = '00000000-0000-4000-8000-000000000701'
const CUSTOM_TYPE_ID = '00000000-0000-4000-8000-000000000702'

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
    session_version: 3,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000010',
      username: 'dict_admin',
      display_name: '字典管理员',
      email: 'dict@alpha.example.com',
    },
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '开发租户 Alpha' },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000201',
      employee_no: 'EMP001',
      display_name: '字典管理员',
      primary_department: { department_id: '00000000-0000-4000-8000-000000000300', name: '总部' },
    },
    menus: [{ key: 'tenant.dictionaries', title: '数据字典', path: '/system/dictionaries' }],
    permissions,
    display: { watermark: { enabled: false, text: '字典管理员 dict_admin' } },
  }
}

function makeInitialTypes(): DictionaryTypeDetailResponse[] {
  return [
    {
      type_id: BUILTIN_TYPE_ID,
      code: 'member_status',
      name: '成员状态',
      description: '系统内置成员状态枚举',
      status: DictionaryStatus.enabled,
      builtin: true,
      sort_order: 0,
      item_count: 2,
      updated_at: '2026-12-05T08:00:00Z',
      version: 1,
      items: [
        {
          item_id: '00000000-0000-4000-8000-000000000801',
          value: 'active',
          label: '正常',
          color: DictionaryItemColor.success,
          status: DictionaryStatus.enabled,
          remark: null,
          builtin: true,
          sort_order: 0,
          version: 1,
        },
        {
          item_id: '00000000-0000-4000-8000-000000000802',
          value: 'disabled',
          label: '已停用',
          color: DictionaryItemColor.default,
          status: DictionaryStatus.enabled,
          remark: null,
          builtin: true,
          sort_order: 1,
          version: 1,
        },
      ],
    },
    {
      type_id: CUSTOM_TYPE_ID,
      code: 'customer_level',
      name: '客户等级',
      description: '业务客户分级',
      status: DictionaryStatus.enabled,
      builtin: false,
      sort_order: 1,
      item_count: 2,
      updated_at: '2026-12-05T08:10:00Z',
      version: 2,
      items: [
        {
          item_id: '00000000-0000-4000-8000-000000000811',
          value: 'vip',
          label: '核心客户',
          color: DictionaryItemColor.accent,
          status: DictionaryStatus.enabled,
          remark: '高优先',
          builtin: false,
          sort_order: 0,
          version: 1,
        },
        {
          item_id: '00000000-0000-4000-8000-000000000812',
          value: 'normal',
          label: '普通客户',
          color: DictionaryItemColor.default,
          status: DictionaryStatus.enabled,
          remark: null,
          builtin: false,
          sort_order: 1,
          version: 1,
        },
      ],
    },
  ]
}

function mountDictionariesApp() {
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
    history: createMemoryHistory({ initialEntries: ['/system/dictionaries'] }),
  })

  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )

  return { manager, router }
}

function toSummary(detail: DictionaryTypeDetailResponse) {
  return {
    type_id: detail.type_id,
    code: detail.code,
    name: detail.name,
    description: detail.description,
    status: detail.status,
    builtin: detail.builtin,
    sort_order: detail.sort_order,
    item_count: detail.item_count,
    updated_at: detail.updated_at,
    version: detail.version,
  }
}

describe('DictionariesPage 数据字典管理', () => {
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

  test('computeReorderedItems 精确计算前后重排结果', () => {
    const customType = makeInitialTypes()[1]
    expect(customType).toBeDefined()
    const items = customType?.items ?? []
    const first = items[0]
    const second = items[1]
    expect(first).toBeDefined()
    expect(second).toBeDefined()
    if (!first || !second) {
      return
    }
    const movedAfter = computeReorderedItems(items, new Set([first.item_id]), second.item_id, 'after')
    expect(movedAfter.map((i) => i.value)).toEqual(['normal', 'vip'])

    const movedBefore = computeReorderedItems(movedAfter, new Set([first.item_id]), second.item_id, 'before')
    expect(movedBefore.map((i) => i.value)).toEqual(['vip', 'normal'])
  })

  test('内置只读无写按钮、自定义类型新建冲突提示与删除引用计数、新增字典项与拖拽排序', async () => {
    const user = userEvent.setup()
    let store = makeInitialTypes()
    let capturedReorder: ReorderDictionaryItemsRequest | null = null

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(
          {
            access_token: 'tok-dict',
            expires_in: 900,
            session_type: SessionType.tenant,
            session_version: 3,
            tenant_id: TENANT_ID,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(
          makeTenantSession([
            'dictionary:type:read',
            'dictionary:type:create',
            'dictionary:type:update',
            'dictionary:type:delete',
            'dictionary:item:update',
          ]),
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/tenant/dictionaries/types', ({ request }) => {
        const url = new URL(request.url)
        const keyword = url.searchParams.get('keyword')?.trim().toLowerCase() ?? ''
        const filtered = store.filter(
          (t) => !keyword || t.code.toLowerCase().includes(keyword) || t.name.toLowerCase().includes(keyword),
        )
        return HttpResponse.json(
          {
            items: filtered.map(toSummary),
            total: filtered.length,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        )
      }),
      http.get('*/api/v1/tenant/dictionaries/types/:typeId', ({ params }) => {
        const found = store.find((t) => t.type_id === params.typeId)
        if (!found) {
          return HttpResponse.json({ code: ErrorCode.NOT_FOUND, message: '不存在', detail: null }, { status: 404 })
        }
        return HttpResponse.json(found, { status: 200 })
      }),
      http.post('*/api/v1/tenant/dictionaries/types', async ({ request }) => {
        const body = (await request.json()) as CreateDictionaryTypeRequest
        if (store.some((t) => t.code === body.code)) {
          return HttpResponse.json(
            {
              code: ErrorCode.VALIDATION_FAILED,
              message: '该编码已存在',
              detail: { fields: [{ loc: ['body', 'code'], code: 'code_taken', message: '该字典类型编码已存在' }] },
            },
            { status: 422 },
          )
        }
        const created: DictionaryTypeDetailResponse = {
          type_id: '00000000-0000-4000-8000-000000000799',
          code: body.code,
          name: body.name,
          description: body.description ?? null,
          status: DictionaryStatus.enabled,
          builtin: false,
          sort_order: body.sort_order ?? store.length,
          item_count: 0,
          updated_at: '2026-12-05T09:00:00Z',
          version: 1,
          items: [],
        }
        store = [...store, created]
        return HttpResponse.json(created, { status: 201 })
      }),
      http.delete('*/api/v1/tenant/dictionaries/types/:typeId', ({ params }) => {
        const target = store.find((t) => t.type_id === params.typeId)
        if (target && target.items.length > 0) {
          return HttpResponse.json(
            {
              code: ErrorCode.OBJECT_IN_USE,
              message: '字典类型下仍有字典项',
              detail: { references: { items: target.items.length } },
            },
            { status: 409 },
          )
        }
        store = store.filter((t) => t.type_id !== params.typeId)
        return new HttpResponse(null, { status: 204 })
      }),
      http.post('*/api/v1/tenant/dictionaries/types/:typeId/items', async ({ params, request }) => {
        const body = (await request.json()) as CreateDictionaryItemRequest
        const target = store.find((t) => t.type_id === params.typeId)
        if (!target) {
          return HttpResponse.json({ code: ErrorCode.NOT_FOUND, message: '不存在', detail: null }, { status: 404 })
        }
        const created = {
          item_id: '00000000-0000-4000-8000-000000000899',
          value: body.value,
          label: body.label,
          color: body.color ?? DictionaryItemColor.default,
          status: body.status ?? DictionaryStatus.enabled,
          remark: body.remark ?? null,
          builtin: false,
          sort_order: target.items.length,
          version: 1,
        }
        target.items = [...target.items, created]
        target.item_count = target.items.length
        target.version += 1
        return HttpResponse.json(created, { status: 201 })
      }),
      http.put('*/api/v1/tenant/dictionaries/types/:typeId/items/order', async ({ params, request }) => {
        const body = (await request.json()) as ReorderDictionaryItemsRequest
        capturedReorder = body
        const target = store.find((t) => t.type_id === params.typeId)
        if (!target) {
          return HttpResponse.json({ code: ErrorCode.NOT_FOUND, message: '不存在', detail: null }, { status: 404 })
        }
        const byId = new Map(target.items.map((item) => [item.item_id, item]))
        target.items = body.item_ids.flatMap((id, idx) => {
          const found = byId.get(id)
          return found ? [{ ...found, sort_order: idx }] : []
        })
        target.version += 1
        return HttpResponse.json(target, { status: 200 })
      }),
    )

    const { manager } = mountDictionariesApp()
    try {
      // 默认选中首个内置类型：显示内置提示且无任何写按钮
      await screen.findByTestId('dictionary-builtin-notice')
      const detailHeader = screen.getByTestId('dictionary-type-detail-header')
      expect(within(detailHeader).queryByRole('button', { name: '编辑类型' })).not.toBeInTheDocument()
      expect(within(detailHeader).queryByRole('button', { name: '删除类型' })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: '新增字典项' })).not.toBeInTheDocument()

      // 点击选中自定义类型“客户等级”
      const typeGrid = screen.getByRole('grid', { name: '字典类型列表' })
      await user.click(within(typeGrid).getByText('客户等级'))

      await waitFor(() => {
        expect(screen.getByTestId('dictionary-type-detail-header')).toHaveTextContent('customer_level')
      })
      expect(screen.getByRole('button', { name: '新增字典项' })).toBeInTheDocument()
      expect(screen.getByTestId('drag-handle-vip')).toBeInTheDocument()

      // 删除非空类型 -> OBJECT_IN_USE 提示包含字典项数量 2
      await user.click(screen.getByRole('button', { name: '删除类型' }))
      const deleteDialog = await screen.findByRole('alertdialog')
      await user.click(within(deleteDialog).getByRole('button', { name: '确认删除' }))
      await waitFor(() => {
        expect(screen.getByTestId('dictionaries-feedback')).toHaveTextContent('仍有 2 个字典项')
      })

      // 新建类型时编码冲突提示落到编码字段，改编码后新建成功
      await user.click(screen.getByRole('button', { name: '新建类型' }))
      const drawer = await screen.findByRole('dialog')
      await user.type(within(drawer).getByPlaceholderText('如 customer_level'), 'customer_level')
      await user.type(within(drawer).getByPlaceholderText('如 客户等级'), '重复测试')
      await user.click(within(drawer).getByRole('button', { name: '确认新建' }))
      await waitFor(() => {
        expect(within(drawer).getByText('该字典类型编码已存在')).toBeInTheDocument()
      })

      const codeInput = within(drawer).getByPlaceholderText('如 customer_level')
      await user.clear(codeInput)
      await user.type(codeInput, 'contract_type')
      await user.click(within(drawer).getByRole('button', { name: '确认新建' }))
      await waitFor(() => {
        expect(screen.getByTestId('dictionary-type-detail-header')).toHaveTextContent('contract_type')
      })

      // 新增字典项
      await user.click(screen.getByRole('button', { name: '新增字典项' }))
      const itemDrawer = await screen.findByRole('dialog')
      await user.type(within(itemDrawer).getByPlaceholderText('如 vip_gold'), 'annual')
      await user.type(within(itemDrawer).getByPlaceholderText('如 金牌客户'), '年度合同')
      await user.click(within(itemDrawer).getByRole('button', { name: '确认新增' }))
      await waitFor(() => {
        expect(screen.getByTestId('dictionary-item-row-annual')).toHaveTextContent('年度合同')
      })

      expect(capturedReorder).toBeNull()
    } finally {
      manager.dispose()
    }
  })

  test('仅持读权限时隐藏所有新建、编辑、删除与拖拽控件', async () => {
    const store = makeInitialTypes()
    const customType = store[1]
    if (!customType) {
      throw new Error('缺少自定义类型测试样例')
    }
    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(
          {
            access_token: 'tok-readonly',
            expires_in: 900,
            session_type: SessionType.tenant,
            session_version: 3,
            tenant_id: TENANT_ID,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(makeTenantSession(['dictionary:type:read']), { status: 200 }),
      ),
      http.get('*/api/v1/tenant/dictionaries/types', () =>
        HttpResponse.json(
          {
            items: [toSummary(customType)],
            total: 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/tenant/dictionaries/types/:typeId', () => HttpResponse.json(customType, { status: 200 })),
    )

    const { manager } = mountDictionariesApp()
    try {
      await screen.findByText('核心客户')
      expect(screen.queryByRole('button', { name: '新建类型' })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: '编辑类型' })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: '删除类型' })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: '新增字典项' })).not.toBeInTheDocument()
      expect(screen.queryByTestId('drag-handle-vip')).not.toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('键盘拖拽排序成功更新顺序，服务端返回失败时自动回滚原顺序并提示错误', async () => {
    const user = userEvent.setup()
    const store = makeInitialTypes()
    const customType = store[1]
    if (!customType) {
      throw new Error('缺少自定义类型样例')
    }
    let shouldFailReorder = true
    let reorderAttempts = 0

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(
          {
            access_token: 'tok-dnd',
            expires_in: 900,
            session_type: SessionType.tenant,
            session_version: 3,
            tenant_id: TENANT_ID,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(makeTenantSession(['dictionary:type:read', 'dictionary:item:update']), { status: 200 }),
      ),
      http.get('*/api/v1/tenant/dictionaries/types', () =>
        HttpResponse.json(
          {
            items: [toSummary(customType)],
            total: 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/tenant/dictionaries/types/:typeId', () => HttpResponse.json(customType, { status: 200 })),
      http.put('*/api/v1/tenant/dictionaries/types/:typeId/items/order', async ({ request }) => {
        reorderAttempts += 1
        const body = (await request.json()) as ReorderDictionaryItemsRequest
        if (shouldFailReorder) {
          return HttpResponse.json(
            {
              code: ErrorCode.OBJECT_VERSION_CONFLICT,
              message: '版本冲突',
              detail: { current_version: customType.version + 1 },
            },
            { status: 409 },
          )
        }
        const byId = new Map(customType.items.map((item) => [item.item_id, item]))
        customType.items = body.item_ids.flatMap((id, idx) => {
          const found = byId.get(id)
          return found ? [{ ...found, sort_order: idx }] : []
        })
        customType.version += 1
        return HttpResponse.json(customType, { status: 200 })
      }),
    )

    const { manager } = mountDictionariesApp()
    try {
      const handle = await screen.findByTestId('drag-handle-vip')
      handle.focus()
      // 第 1 次：键盘发起拖拽 -> 下移 -> 回车释放；服务端返回 409 后自动回滚原顺序
      await user.keyboard('{Enter}')
      await user.keyboard('{ArrowDown}')
      await user.keyboard('{Enter}')

      await waitFor(() => {
        expect(reorderAttempts).toBe(1)
        expect(screen.getByTestId('dictionaries-feedback')).toHaveTextContent('版本冲突')
      })
      const itemsCard = screen.getByTestId('dictionary-items-card')
      const rowsAfterRollback = within(itemsCard).getAllByRole('row').slice(1)
      expect(rowsAfterRollback[0]).toHaveAttribute('data-testid', 'dictionary-item-row-vip')

      // 第 2 次：服务端允许成功 -> 新顺序保留
      shouldFailReorder = false
      const handle2 = screen.getByTestId('drag-handle-vip')
      handle2.focus()
      await user.keyboard('{Enter}')
      await user.keyboard('{ArrowDown}')
      await user.keyboard('{Enter}')

      await waitFor(() => {
        expect(reorderAttempts).toBe(2)
        expect(screen.getByTestId('dictionaries-feedback')).toHaveTextContent('字典项顺序已更新')
      })
      await waitFor(() => {
        const rowsAfterSuccess = within(itemsCard).getAllByRole('row').slice(1)
        expect(rowsAfterSuccess[0]).toHaveAttribute('data-testid', 'dictionary-item-row-normal')
      })
    } finally {
      manager.dispose()
    }
  })
})
