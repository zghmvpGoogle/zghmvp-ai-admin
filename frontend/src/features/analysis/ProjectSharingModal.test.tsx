import { QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import { SessionType, type AnalysisProjectItem, type AnalysisProjectMemberInput } from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import { CreateProjectModal, ProjectSharingModal } from './ProjectSharingModal'

const tenant = { tenant_id: '00000000-0000-4000-8000-000000000001', code: 'alpha', name: '甲集团' }
const ownerId = '00000000-0000-4000-8000-000000000801'
const analystId = '00000000-0000-4000-8000-000000000802'
const newEmpId = '00000000-0000-4000-8000-000000000803'
const deptId = '00000000-0000-4000-8000-000000000901'
const projectId = '00000000-0000-4000-8000-000000000401'

const baseProject: AnalysisProjectItem = {
  id: projectId,
  name: '华东市场监测项目',
  description: '用于共享渠道价格与竞品监测画布',
  status: 'active',
  version: 2,
  my_role: 'owner',
  can_edit: true,
  can_manage_members: true,
  created_at: '2026-12-14T06:00:00Z',
  updated_at: '2026-12-15T06:00:00Z',
  members: [
    {
      grantee_type: 'employee',
      grantee_id: ownerId,
      include_descendants: false,
      role: 'owner',
      display_name: '王负责人',
    },
    {
      grantee_type: 'employee',
      grantee_id: analystId,
      include_descendants: false,
      role: 'analyst',
      display_name: '李分析师',
    },
  ],
}

const server = setupServer(...handlers)

beforeAll(() => {
  server.listen()
})

afterEach(() => {
  server.resetHandlers()
  sessionManager.store.getState().reset()
  setDefaultApiRuntime(null)
})

afterAll(() => {
  server.close()
})

function setupSession(
  permissions: string[] = [
    'analysis:canvas:read',
    'analysis:canvas:manage',
    'user:employee:read',
    'org:department:read',
  ],
) {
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
    permissions,
  }
  state.setSession(session)
  state.setInitialized(true)
  setDefaultApiRuntime(sessionManager.apiRuntime)
  const sampleEmployee = responseExamples.listEmployees['200'].items[0]
  const sampleDept = responseExamples.getDepartmentTree['200'].root
  server.use(
    http.get('*/api/v1/session/me', () => HttpResponse.json(session)),
    http.get('*/api/v1/tenant/users/employees', () =>
      HttpResponse.json({
        ...responseExamples.listEmployees['200'],
        items: [
          {
            ...sampleEmployee,
            employee_id: newEmpId,
            display_name: '周协作者',
            employee_no: 'E003',
          },
        ],
        total: 1,
      }),
    ),
    http.get('*/api/v1/tenant/org/departments', () =>
      HttpResponse.json({
        ...responseExamples.getDepartmentTree['200'],
        root: {
          ...sampleDept,
          department_id: deptId,
          name: '市场部',
          children: [],
        },
      }),
    ),
  )
}

describe('ProjectSharingModal 与 CreateProjectModal', () => {
  it('CreateProjectModal 提交项目名称与说明并回调创建结果', async () => {
    setupSession()
    const createdPayloads: unknown[] = []
    server.use(
      http.post('*/api/v1/tenant/analysis/projects', async ({ request }) => {
        createdPayloads.push(await request.json())
        return HttpResponse.json({ id: projectId, version: 1 })
      }),
    )

    const client = createAppQueryClient()
    const onClose = vi.fn()
    const onCreated = vi.fn()
    const user = userEvent.setup()

    render(
      <QueryClientProvider client={client}>
        <CreateProjectModal tenant={tenant.tenant_id} onClose={onClose} onCreated={onCreated} />
      </QueryClientProvider>,
    )

    const submit = screen.getByRole('button', { name: '创建项目' })
    expect(submit).toBeDisabled()

    await user.type(screen.getByRole('textbox', { name: '项目名称' }), '华南渠道分析')
    await user.type(screen.getByRole('textbox', { name: '项目说明' }), '聚焦季度毛利复盘')
    await user.click(submit)

    await waitFor(() => {
      expect(onCreated).toHaveBeenCalledWith(projectId, '华南渠道分析')
      expect(onClose).toHaveBeenCalledTimes(1)
    })
    expect(createdPayloads[0]).toEqual({
      name: '华南渠道分析',
      description: '聚焦季度毛利复盘',
      members: [],
    })
  })

  it('负责人可添加员工与部门成员、保存成员列表并保护最后一位负责人不可移除', async () => {
    setupSession()
    let savedPayload: { version: number; members: AnalysisProjectMemberInput[] } | null = null
    server.use(
      http.get(`*/api/v1/tenant/analysis/projects/${projectId}`, () => HttpResponse.json(baseProject)),
      http.put(`*/api/v1/tenant/analysis/projects/${projectId}/members`, async ({ request }) => {
        savedPayload = (await request.json()) as { version: number; members: AnalysisProjectMemberInput[] }
        return HttpResponse.json({ id: projectId, version: 3 })
      }),
    )

    const client = createAppQueryClient()
    const onClose = vi.fn()
    const onUpdated = vi.fn()
    const user = userEvent.setup()

    render(
      <QueryClientProvider client={client}>
        <ProjectSharingModal project={baseProject} tenant={tenant.tenant_id} onClose={onClose} onUpdated={onUpdated} />
      </QueryClientProvider>,
    )

    expect(await screen.findByText('王负责人')).toBeVisible()
    expect(screen.getByText('李分析师')).toBeVisible()

    // 唯一负责人移除按钮禁用
    expect(screen.getByRole('button', { name: '移除成员：王负责人' })).toBeDisabled()

    // 移除李分析师
    await user.click(screen.getByRole('button', { name: '移除成员：李分析师' }))
    expect(screen.queryByText('李分析师')).toBeNull()

    // 添加新员工「周协作者」
    const empSelect = screen.getByRole('button', { name: /选择员工/ })
    await user.click(empSelect)
    await user.click(await screen.findByRole('option', { name: /周协作者/ }))
    await user.click(screen.getByRole('button', { name: '添加' }))
    expect(screen.getByText('周协作者 · E003')).toBeVisible()

    // 保存成员配置
    await user.click(screen.getByRole('button', { name: '保存成员与角色' }))
    await waitFor(() => {
      expect(onUpdated).toHaveBeenCalledWith(expect.stringContaining('华东市场监测项目'))
      expect(onClose).toHaveBeenCalledTimes(1)
    })
    expect(savedPayload).toEqual({
      version: 2,
      members: [
        { grantee_type: 'employee', grantee_id: ownerId, include_descendants: false, role: 'owner' },
        { grantee_type: 'employee', grantee_id: newEmpId, include_descendants: false, role: 'analyst' },
      ],
    })
  })

  it('保存遇到 409 版本冲突时展示冲突提示并支持一键刷新最新状态', async () => {
    setupSession()
    let currentVersion = 2
    let saveAttempts = 0
    server.use(
      http.get(`*/api/v1/tenant/analysis/projects/${projectId}`, () =>
        HttpResponse.json({ ...baseProject, version: currentVersion }),
      ),
      http.put(`*/api/v1/tenant/analysis/projects/${projectId}/members`, () => {
        saveAttempts += 1
        if (saveAttempts === 1) {
          currentVersion = 5
          return HttpResponse.json(
            { code: 'OBJECT_VERSION_CONFLICT', message: '项目版本已变化', detail: null },
            { status: 409 },
          )
        }
        return HttpResponse.json({ id: projectId, version: 6 })
      }),
    )

    const client = createAppQueryClient()
    const onClose = vi.fn()
    const user = userEvent.setup()

    render(
      <QueryClientProvider client={client}>
        <ProjectSharingModal project={baseProject} tenant={tenant.tenant_id} onClose={onClose} />
      </QueryClientProvider>,
    )

    expect(await screen.findByText(/版本 v2/)).toBeVisible()
    await user.click(screen.getByRole('button', { name: '保存成员与角色' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('项目配置或成员已被其他人更新')
    expect(screen.getByRole('button', { name: '保存成员与角色' })).toBeDisabled()

    await user.click(screen.getByRole('button', { name: '刷新最新状态' }))
    expect(await screen.findByText(/版本 v5/)).toBeVisible()
    expect(screen.getByRole('button', { name: '保存成员与角色' })).toBeEnabled()
  })

  it('非负责人仅可只读查看成员列表，且项目权限被撤返回 403 时触发 onRevoked', async () => {
    setupSession()
    const viewerProject: AnalysisProjectItem = {
      ...baseProject,
      my_role: 'viewer',
      can_edit: false,
      can_manage_members: false,
    }
    server.use(http.get(`*/api/v1/tenant/analysis/projects/${projectId}`, () => HttpResponse.json(viewerProject)))

    const client = createAppQueryClient()
    const user = userEvent.setup()
    const { unmount } = render(
      <QueryClientProvider client={client}>
        <ProjectSharingModal project={viewerProject} tenant={tenant.tenant_id} onClose={vi.fn()} />
      </QueryClientProvider>,
    )

    expect(await screen.findByText('仅项目负责人可增删项目成员与调整协作角色。')).toBeVisible()
    expect(screen.queryByRole('button', { name: '保存成员与角色' })).toBeNull()
    const memberRegion = screen.getByRole('region', { name: '项目成员列表' })
    expect(within(memberRegion).getByText('负责人')).toBeVisible()
    expect(user).toBeDefined()
    unmount()

    // 撤权 403
    const onRevoked = vi.fn()
    server.use(
      http.get(`*/api/v1/tenant/analysis/projects/${projectId}`, () =>
        HttpResponse.json({ code: 'PERMISSION_DENIED', message: '已无权访问该项目', detail: null }, { status: 403 }),
      ),
    )
    render(
      <QueryClientProvider client={createAppQueryClient()}>
        <ProjectSharingModal project={baseProject} tenant={tenant.tenant_id} onClose={vi.fn()} onRevoked={onRevoked} />
      </QueryClientProvider>,
    )
    await waitFor(() => {
      expect(onRevoked).toHaveBeenCalledTimes(1)
    })
  })
})
