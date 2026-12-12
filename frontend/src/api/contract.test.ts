import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { z } from 'zod'

import { ErrorCode, ExportScope, type ListPlansParams } from '@/api/generated/model'
import { errorHandlers, handlers, namedResponseExamples, responseExamples } from '@/api/generated/msw/handlers'
import {
  createAssessmentResultExport,
  downloadAssessmentResultExport,
  getAssessmentResultExport,
  retryAssessmentResultExport,
} from '@/api/generated/react-query/assessments/assessments'
import { getHealth } from '@/api/generated/react-query/health/health'
import { getOpenEventStreamUrl } from '@/api/generated/react-query/notifications/notifications'
import { createPlan, listPlanPermissionOptions } from '@/api/generated/react-query/plans/plans'
import {
  createRoleAssignment,
  listFieldCatalog,
  listPermissionCatalog,
  listRoles,
} from '@/api/generated/react-query/roles/roles'
import {
  enterPlatform,
  enterTenant,
  listMyTenants,
  login,
  refreshSession,
} from '@/api/generated/react-query/session/session'
import {
  abandonTenantProvisioning,
  createTenant,
  disableTenant,
  listTenantAdminCandidates,
  listTenants,
  retryTenantProvisioning,
} from '@/api/generated/react-query/tenants/tenants'
import {
  createEmployeeExport,
  downloadEmployeeExport,
  getEmployeeExport,
} from '@/api/generated/react-query/users/users'
import type { OperationContract } from '@/api/generated/response-schemas'
import { ListPlansQueryParams } from '@/api/generated/zod/plans/plans.zod'
import { ChangePassword200Response, Login200Response } from '@/api/generated/zod/session/session.zod'
import { ApiError, apiFetch, ContractError, createApiFetch } from '@/lib/api-client'
import { buildContractFiles, type OpenApiDocument } from '@/lib/contract-codegen'
import { SSE_STREAM_ENDPOINT } from '@/lib/sse'

const server = setupServer(...handlers)

beforeAll(() => {
  server.listen({ onUnhandledFrame: 'error' })
})

afterEach(() => {
  server.resetHandlers()
})

afterAll(() => {
  server.close()
})

describe('OpenAPI -> Orval -> 样例 MSW 闭环', () => {
  test('成功响应与契约样例一致并通过按状态码生成的 Zod 校验', async () => {
    const result = await getHealth()
    expect(result.status).toBe(200)
    expect(result.data).toEqual(responseExamples.getHealth['200'])
  })

  test('200 成功响应不符合生成的 Zod 契约时抛出 ContractError（Fail-Fast）', async () => {
    server.use(http.get('*/api/v1/health', () => HttpResponse.json({}, { status: 200 })))

    await expect(getHealth()).rejects.toSatisfy((error: unknown) => {
      return error instanceof ContractError && error.status === 200
    })
  })

  test('未声明 204 的接口返回 204 时抛出 ContractError', async () => {
    server.use(http.get('*/api/v1/health', () => new HttpResponse(null, { status: 204 })))

    await expect(getHealth()).rejects.toSatisfy((error: unknown) => {
      return error instanceof ContractError && error.status === 204 && error.message.includes('未声明成功状态码 204')
    })
  })

  test('已登记接口返回未声明的 2xx 状态码（如 201）时抛出 ContractError', async () => {
    server.use(http.get('*/api/v1/health', () => HttpResponse.json({ status: 'ok' }, { status: 201 })))

    await expect(getHealth()).rejects.toSatisfy((error: unknown) => {
      return error instanceof ContractError && error.status === 201 && error.message.includes('未声明成功状态码 201')
    })
  })

  test('未在契约中登记的接口返回 200 JSON 时抛出 ContractError', async () => {
    server.use(http.get('*/api/v1/unregistered', () => HttpResponse.json({ ok: true }, { status: 200 })))

    await expect(apiFetch('/api/v1/unregistered', { method: 'GET' })).rejects.toSatisfy((error: unknown) => {
      return error instanceof ContractError && error.status === 200 && error.message.includes('未在契约中登记')
    })
  })

  test('同一操作声明 200 与 202 不同结构时逐状态生成并交叉校验', async () => {
    const multiStatusDoc: OpenApiDocument = {
      paths: {
        '/api/v1/exports': {
          post: {
            operationId: 'runExport',
            responses: {
              '200': {
                content: {
                  'application/json': {
                    example: { downloadUrl: 'https://example.invalid/a.xlsx' },
                  },
                },
              },
              '202': {
                content: {
                  'application/json': {
                    example: { taskId: 'task-001' },
                  },
                },
              },
            },
          },
        },
      },
    }

    const generated = buildContractFiles(multiStatusDoc)
    expect(generated.responseSchemasSource).toContain("import('./zod/default/default.zod')")
    expect(generated.responseSchemasSource).toContain(
      'statuses: { 200: s("default", "RunExport200Response", loadDefaultZod), 202: s("default", "RunExport202Response", loadDefaultZod) }',
    )

    const syncSchema = z.object({ downloadUrl: z.string() })
    const asyncSchema = z.object({ taskId: z.string() })
    const scopedFetch = createApiFetch([
      {
        operationId: 'runExport',
        method: 'POST',
        pathTemplate: '/api/v1/exports',
        pattern: /^\/api\/v1\/exports$/,
        statuses: { 200: () => Promise.resolve(syncSchema), 202: asyncSchema },
      },
    ])

    server.use(
      http.post('*/api/v1/exports', () =>
        HttpResponse.json({ downloadUrl: 'https://example.invalid/a.xlsx' }, { status: 200 }),
      ),
    )
    const ok200 = await scopedFetch<{ data: { downloadUrl: string }; status: number }>('/api/v1/exports', {
      method: 'POST',
    })
    expect(ok200.status).toBe(200)
    expect(ok200.data.downloadUrl).toBe('https://example.invalid/a.xlsx')

    server.use(http.post('*/api/v1/exports', () => HttpResponse.json({ taskId: 'task-001' }, { status: 202 })))
    const ok202 = await scopedFetch<{ data: { taskId: string }; status: number }>('/api/v1/exports', {
      method: 'POST',
    })
    expect(ok202.status).toBe(202)
    expect(ok202.data.taskId).toBe('task-001')

    // 200 传 202 结构必抛 ContractError
    server.use(http.post('*/api/v1/exports', () => HttpResponse.json({ taskId: 'task-001' }, { status: 200 })))
    await expect(scopedFetch('/api/v1/exports', { method: 'POST' })).rejects.toSatisfy((error: unknown) => {
      return error instanceof ContractError && error.status === 200
    })

    // 202 传 200 结构必抛 ContractError
    server.use(
      http.post('*/api/v1/exports', () =>
        HttpResponse.json({ downloadUrl: 'https://example.invalid/a.xlsx' }, { status: 202 }),
      ),
    )
    await expect(scopedFetch('/api/v1/exports', { method: 'POST' })).rejects.toSatisfy((error: unknown) => {
      return error instanceof ContractError && error.status === 202
    })
  })

  test('契约路径按 OpenAPI 具体度优先匹配：静态段 /users/me 永远优先于参数段 /users/{id}', async () => {
    const conflictDoc: OpenApiDocument = {
      paths: {
        '/api/v1/users/{id}': {
          get: {
            operationId: 'aGetUserById',
            responses: {
              '200': { content: { 'application/json': { example: { id: 42, role: 'member' } } } },
            },
          },
        },
        '/api/v1/users/me': {
          get: {
            operationId: 'zGetCurrentUser',
            responses: {
              '200': { content: { 'application/json': { example: { self: true, displayName: '管理员' } } } },
            },
          },
        },
      },
    }

    // 即使 zGetCurrentUser 字典序晚于 aGetUserById，生成器输出顺序也必须 /users/me 在前
    const generated = buildContractFiles(conflictDoc)
    expect(generated.entries.map((entry) => entry.path)).toEqual(['/api/v1/users/me', '/api/v1/users/{id}'])

    // 运行时即使刻意把参数路由排在静态路由之前，matchOperationContract 仍必须命中 /users/me
    const userMeSchema = z.object({ self: z.literal(true), displayName: z.string() })
    const userByIdSchema = z.object({ id: z.number(), role: z.string() })
    const intentionallyReversedContracts: readonly OperationContract[] = [
      {
        operationId: 'aGetUserById',
        method: 'GET',
        pathTemplate: '/api/v1/users/{id}',
        pattern: /^\/api\/v1\/users\/[^/]+$/,
        statuses: { 200: userByIdSchema },
      },
      {
        operationId: 'zGetCurrentUser',
        method: 'GET',
        pathTemplate: '/api/v1/users/me',
        pattern: /^\/api\/v1\/users\/me$/,
        statuses: { 200: userMeSchema },
      },
    ]
    const scopedFetch = createApiFetch(intentionallyReversedContracts)

    // /users/me 命中结构 A，混用结构 B 必抛 ContractError
    server.use(http.get('*/api/v1/users/me', () => HttpResponse.json({ self: true, displayName: '管理员' })))
    const meOk = await scopedFetch<{ data: { self: true; displayName: string }; status: number }>('/api/v1/users/me')
    expect(meOk.data).toEqual({ self: true, displayName: '管理员' })

    server.use(http.get('*/api/v1/users/me', () => HttpResponse.json({ id: 42, role: 'member' })))
    await expect(scopedFetch('/api/v1/users/me')).rejects.toSatisfy((error: unknown) => {
      return error instanceof ContractError && error.status === 200
    })

    // /users/42 命中结构 B，混用结构 A 必抛 ContractError
    server.use(http.get('*/api/v1/users/42', () => HttpResponse.json({ id: 42, role: 'member' })))
    const byIdOk = await scopedFetch<{ data: { id: number; role: string }; status: number }>('/api/v1/users/42')
    expect(byIdOk.data).toEqual({ id: 42, role: 'member' })

    server.use(http.get('*/api/v1/users/42', () => HttpResponse.json({ self: true, displayName: '管理员' })))
    await expect(scopedFetch('/api/v1/users/42')).rejects.toSatisfy((error: unknown) => {
      return error instanceof ContractError && error.status === 200
    })
  })

  test('符合 ErrorResponse 契约的非 2xx 响应抛出 ApiError', async () => {
    server.use(
      http.get('*/api/v1/health', () =>
        HttpResponse.json(
          { code: 'PERMISSION_DENIED', message: '无权限', detail: { resource: 'health' } },
          { status: 403 },
        ),
      ),
    )

    await expect(getHealth()).rejects.toSatisfy((error: unknown) => {
      return (
        error instanceof ApiError &&
        error.status === 403 &&
        error.code === 'PERMISSION_DENIED' &&
        error.response.message === '无权限'
      )
    })
  })

  test('生成的 ErrorCode 包含 Q2 新增错误码且 apiFetch 将 404/405/429/500 统一错误体转为 ApiError', async () => {
    expect(ErrorCode.AUTH_INVALID_CREDENTIALS).toBe('AUTH_INVALID_CREDENTIALS')
    expect(ErrorCode.NOT_FOUND).toBe('NOT_FOUND')
    expect(ErrorCode.METHOD_NOT_ALLOWED).toBe('METHOD_NOT_ALLOWED')
    expect(ErrorCode.LAST_PLATFORM_ADMIN).toBe('LAST_PLATFORM_ADMIN')
    expect(ErrorCode.OBJECT_IN_USE).toBe('OBJECT_IN_USE')
    expect(ErrorCode.LAST_TENANT_ADMIN).toBe('LAST_TENANT_ADMIN')
    expect(ErrorCode.TENANT_STATE_CONFLICT).toBe('TENANT_STATE_CONFLICT')
    expect(ErrorCode.RATE_LIMITED).toBe('RATE_LIMITED')
    expect(ErrorCode.INTERNAL_ERROR).toBe('INTERNAL_ERROR')

    const cases = [
      { status: 404, code: ErrorCode.NOT_FOUND, message: '请求的资源不存在', detail: null },
      { status: 405, code: ErrorCode.METHOD_NOT_ALLOWED, message: '请求方法不被允许', detail: null },
      {
        status: 429,
        code: ErrorCode.RATE_LIMITED,
        message: '请求过于频繁，请稍后重试',
        detail: { retry_after_seconds: 900 },
      },
      { status: 500, code: ErrorCode.INTERNAL_ERROR, message: '系统内部错误，请稍后重试', detail: null },
    ] as const

    for (const item of cases) {
      server.use(
        http.get('*/api/v1/health', () =>
          HttpResponse.json({ code: item.code, message: item.message, detail: item.detail }, { status: item.status }),
        ),
      )

      await expect(getHealth()).rejects.toSatisfy((error: unknown) => {
        return error instanceof ApiError && error.status === item.status && error.code === item.code
      })
    }
  })

  test('非 2xx 响应携带非法 detail（如数组）时抛出 ContractError', async () => {
    server.use(
      http.get('*/api/v1/health', () =>
        HttpResponse.json({ code: 'PERMISSION_DENIED', message: '无权限', detail: ['invalid'] }, { status: 403 }),
      ),
    )

    await expect(getHealth()).rejects.toSatisfy((error: unknown) => {
      return error instanceof ContractError && error.status === 403
    })
  })

  test('非 2xx 响应 message 为空字符串或缺少契约字段时抛出 ContractError', async () => {
    server.use(
      http.get('*/api/v1/health', () => HttpResponse.json({ code: 'PERMISSION_DENIED', message: '' }, { status: 403 })),
    )

    await expect(getHealth()).rejects.toSatisfy((error: unknown) => {
      return error instanceof ContractError && error.status === 403
    })

    server.use(http.get('*/api/v1/health', () => HttpResponse.json({ foo: 1 }, { status: 500 })))

    await expect(getHealth()).rejects.toSatisfy((error: unknown) => {
      return error instanceof ContractError && error.status === 500
    })
  })

  test('ChangePassword200Response 仅接受 next_step=tenant_selection，Login200Response 接受双值，SessionTokenResponse 契约完整', async () => {
    const sampleToken = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig'
    const baseFields = {
      access_token: sampleToken,
      expires_in: 900,
      session_type: 'pending_tenant' as const,
      session_version: 2,
      tenant_id: null,
    }
    expect(
      ChangePassword200Response.safeParse({
        ...baseFields,
        next_step: 'tenant_selection',
      }).success,
    ).toBe(true)
    expect(
      ChangePassword200Response.safeParse({
        ...baseFields,
        next_step: 'password_change',
      }).success,
    ).toBe(false)

    expect(
      Login200Response.safeParse({
        ...baseFields,
        next_step: 'password_change',
      }).success,
    ).toBe(true)
    expect(
      Login200Response.safeParse({
        ...baseFields,
        next_step: 'tenant_selection',
      }).success,
    ).toBe(true)

    // SessionTokenResponse 样例与默认 MSW：enterPlatform / enterTenant / listMyTenants
    const platformRes = await enterPlatform()
    expect(platformRes.status).toBe(200)
    if (platformRes.status === 200) {
      expect(platformRes.data).toEqual(responseExamples.enterPlatform['200'])
      expect(platformRes.data.session_type).toBe('platform')
      expect(platformRes.data.tenant_id).toBeNull()
    }

    const tenantRes = await enterTenant({ tenant_id: '00000000-0000-4000-8000-000000000101' })
    expect(tenantRes.status).toBe(200)
    if (tenantRes.status === 200) {
      expect(tenantRes.data).toEqual(responseExamples.enterTenant['200'])
      expect(tenantRes.data.session_type).toBe('tenant')
      expect(tenantRes.data.tenant_id).toBe('00000000-0000-4000-8000-000000000101')
    }

    const myTenantsRes = await listMyTenants()
    expect(myTenantsRes.status).toBe(200)
    expect(myTenantsRes.data).toEqual(responseExamples.listMyTenants['200'])
  })

  test('refreshSession 生成的命名 401 错误样例与处理器与 OpenAPI 一致，单数错误与默认 200 处理器均可用', async () => {
    const openapiPath = resolve(import.meta.dirname, '../../../backend/openapi.json')
    const openapiDoc = JSON.parse(readFileSync(openapiPath, 'utf8')) as OpenApiDocument
    const refresh401Examples =
      openapiDoc.paths?.['/api/v1/session/refresh']?.post?.responses?.['401']?.content?.['application/json']?.examples

    expect(refresh401Examples?.auth_required?.value).toBeDefined()
    expect(refresh401Examples?.auth_session_revoked?.value).toBeDefined()
    expect(namedResponseExamples.refreshSession['401'].auth_required).toEqual(refresh401Examples?.auth_required?.value)
    expect(namedResponseExamples.refreshSession['401'].auth_session_revoked).toEqual(
      refresh401Examples?.auth_session_revoked?.value,
    )

    // 1) 默认 200 成功处理器照常可用
    const okRefresh = await refreshSession()
    expect(okRefresh.status).toBe(200)
    expect(okRefresh.data).toEqual(responseExamples.refreshSession['200'])

    // 2) refreshSession 两个命名 401 错误处理器各自独立可用且响应体与 OpenAPI 一致
    server.use(errorHandlers.refreshSession['401'].auth_required)
    await expect(refreshSession()).rejects.toSatisfy((error: unknown) => {
      return (
        error instanceof ApiError &&
        error.status === 401 &&
        error.code === ErrorCode.AUTH_REQUIRED &&
        error.response.message === namedResponseExamples.refreshSession['401'].auth_required.message
      )
    })

    server.use(errorHandlers.refreshSession['401'].auth_session_revoked)
    await expect(refreshSession()).rejects.toSatisfy((error: unknown) => {
      return (
        error instanceof ApiError &&
        error.status === 401 &&
        error.code === ErrorCode.AUTH_SESSION_REVOKED &&
        error.response.message === namedResponseExamples.refreshSession['401'].auth_session_revoked.message
      )
    })

    // 3) 原有单数 example 错误处理器（如 login 401）照常可用
    server.use(errorHandlers.login['401'])
    await expect(login({ login: 'admin', password: 'wrong' })).rejects.toSatisfy((error: unknown) => {
      return (
        error instanceof ApiError &&
        error.status === 401 &&
        error.code === ErrorCode.AUTH_INVALID_CREDENTIALS &&
        error.response.message === responseExamples.login['401'].message
      )
    })
  })

  test('buildContractFiles 支持 2xx 命名 examples 并对非法混用或缺失 value 的样例 Fail-Fast 报错', () => {
    const named200Doc: OpenApiDocument = {
      paths: {
        '/api/v1/sample': {
          get: {
            operationId: 'getSample',
            responses: {
              '200': {
                content: {
                  'application/json': {
                    examples: {
                      zeta: { value: { kind: 'z' } },
                      alpha: { value: { kind: 'a' } },
                    },
                  },
                },
              },
            },
          },
        },
      },
    }
    const generated = buildContractFiles(named200Doc)
    expect(generated.entries[0]?.successExampleName).toBe('alpha')
    expect(generated.mswSource).toContain('namedResponseExamples["getSample"]["200"]["alpha"]')

    const mixedDoc: OpenApiDocument = {
      paths: {
        '/api/v1/bad-mix': {
          get: {
            operationId: 'getBadMix',
            responses: {
              '200': {
                content: {
                  'application/json': {
                    example: { ok: true },
                    examples: { a: { value: { ok: true } } },
                  },
                },
              },
            },
          },
        },
      },
    }
    expect(() => buildContractFiles(mixedDoc)).toThrow('不可同时声明 example 与 examples')

    const missingValueDoc: OpenApiDocument = {
      paths: {
        '/api/v1/bad-val': {
          get: {
            operationId: 'getBadVal',
            responses: {
              '200': {
                content: {
                  'application/json': {
                    examples: { externalOnly: { externalValue: 'https://example.invalid/a.json' } },
                  },
                },
              },
            },
          },
        },
      },
    }
    expect(() => buildContractFiles(missingValueDoc)).toThrow('缺少内联 value')
  })

  test('plans 契约与默认 MSW：listPlans.status 仅接受枚举不接受 null，权限选项与租户目录一致，新建样例 tenant_count 为 0', async () => {
    // 1) 编译期类型校验：ListPlansParams.status 仅允许 PlanStatus | undefined，禁止 null
    const validParams: ListPlansParams = { page: 1, page_size: 20, status: 'enabled' }
    const omittedStatusParams: ListPlansParams = { page: 1 }
    // @ts-expect-error status 不允许为 null，避免前端发出 ?status=null 触发后端 422
    const invalidNullParams: ListPlansParams = { status: null }
    expect(validParams.status).toBe('enabled')
    expect(omittedStatusParams.status).toBeUndefined()
    expect(invalidNullParams).toBeDefined()

    // 2) 生成的 Zod 查询参数校验同样拒绝 null
    expect(ListPlansQueryParams.safeParse({ status: 'enabled' }).success).toBe(true)
    expect(ListPlansQueryParams.safeParse({ status: 'disabled' }).success).toBe(true)
    expect(ListPlansQueryParams.safeParse({}).success).toBe(true)
    expect(ListPlansQueryParams.safeParse({ status: null }).success).toBe(false)

    // 3) 默认 MSW 处理器：listPlanPermissionOptions 返回已登记的 19 组 78 项租户权限码，createPlan 返回 201 且 tenant_count=0
    const permOptions = await listPlanPermissionOptions()
    expect(permOptions.status).toBe(200)
    expect(permOptions.data).toEqual(responseExamples.listPlanPermissionOptions['200'])
    expect(responseExamples.listPlanPermissionOptions['200'].map((group) => group.module)).toEqual([
      'access_reviews',
      'ai',
      'analysis',
      'announcements',
      'approvals',
      'assessments',
      'audit',
      'data_sources',
      'dictionaries',
      'files',
      'grants',
      'groups',
      'org',
      'roles',
      'service_accounts',
      'settings',
      'support',
      'tasks',
      'users',
    ])
    expect(
      responseExamples.listPlanPermissionOptions['200'].reduce((sum, group) => sum + group.permissions.length, 0),
    ).toBe(78)
    expect(
      responseExamples.listPlanPermissionOptions['200']
        .find((group) => group.module === 'analysis')
        ?.permissions.map((item) => item.code),
    ).toEqual([
      'analysis:canvas:execute',
      'analysis:canvas:manage',
      'analysis:canvas:read',
      'analysis:dataset:manage',
      'analysis:dataset:read',
      'analysis:python:author',
    ])

    const created = await createPlan({ code: 'basic', name: '基础套餐' })
    expect(created.status).toBe(201)
    if (created.status !== 201) {
      throw new Error(`期望 201 响应，实际收到 ${String(created.status)}`)
    }
    expect(created.data.tenant_count).toBe(0)
    expect(responseExamples.createPlan['201'].tenant_count).toBe(0)
  })

  test('tenants 契约与默认 MSW：createTenant 202 样例 completed_steps=0、静态路由优先于路径参数、409 TENANT_STATE_CONFLICT 转 ApiError', async () => {
    // 1) createTenant 202 样例：completed_steps=0 且包含 6 步
    const created = await createTenant({
      code: 'alpha',
      name: '阿尔法事业部',
      plan_id: '00000000-0000-4000-8000-000000000101',
      initial_admin: {
        mode: 'existing',
        account_id: '00000000-0000-4000-8000-000000000301',
      },
    })
    expect(created.status).toBe(202)
    if (created.status !== 202) {
      throw new Error(`期望 202 响应，实际收到 ${String(created.status)}`)
    }
    expect(created.data.tenant.status).toBe('provisioning')
    expect(created.data.tenant.provisioning).toEqual({ completed_steps: 0, total_steps: 6 })
    expect(created.data.provisioning.steps).toHaveLength(6)
    expect(responseExamples.createTenant['202'].tenant.provisioning.completed_steps).toBe(0)

    // 2) listTenants 与静态子路由 /platform/tenants/admin-candidates 均通过 Zod 校验且不被 /{tenant_id} 抢占
    const tenantList = await listTenants({ page: 1, page_size: 20 })
    expect(tenantList.status).toBe(200)
    expect(tenantList.data).toEqual(responseExamples.listTenants['200'])

    const candidates = await listTenantAdminCandidates({ keyword: 'alpha' })
    expect(candidates.status).toBe(200)
    expect(candidates.data).toEqual(responseExamples.listTenantAdminCandidates['200'])

    // 3) disableTenant 409 TENANT_STATE_CONFLICT 样例处理器正确转为 ApiError
    server.use(errorHandlers.disableTenant['409'])
    await expect(disableTenant('00000000-0000-4000-8000-000000000201')).rejects.toSatisfy((error: unknown) => {
      return (
        error instanceof ApiError &&
        error.status === 409 &&
        error.code === ErrorCode.TENANT_STATE_CONFLICT &&
        error.response.detail?.status === 'provisioning'
      )
    })

    // 4) retryTenantProvisioning 202 / 409 与 abandonTenantProvisioning 204 / 409 契约与样例处理器
    const retried = await retryTenantProvisioning('00000000-0000-4000-8000-000000000201')
    expect(retried.status).toBe(202)
    expect(retried.data).toEqual(responseExamples.retryTenantProvisioning['202'])

    server.use(errorHandlers.retryTenantProvisioning['409'])
    await expect(retryTenantProvisioning('00000000-0000-4000-8000-000000000201')).rejects.toSatisfy(
      (error: unknown) => {
        return (
          error instanceof ApiError &&
          error.status === 409 &&
          error.code === ErrorCode.TENANT_STATE_CONFLICT &&
          error.response.detail?.status === 'provisioning'
        )
      },
    )

    const abandoned = await abandonTenantProvisioning('00000000-0000-4000-8000-000000000201')
    expect(abandoned.status).toBe(204)

    server.use(errorHandlers.abandonTenantProvisioning['409'])
    await expect(abandonTenantProvisioning('00000000-0000-4000-8000-000000000201')).rejects.toSatisfy(
      (error: unknown) => {
        return (
          error instanceof ApiError &&
          error.status === 409 &&
          error.code === ErrorCode.TENANT_STATE_CONFLICT &&
          error.response.detail?.status === 'ready'
        )
      },
    )
  })

  test('角色与正式导出生成函数支持静态目录优先匹配、201/202 双状态及二进制 Blob 下载与错误解析', async () => {
    const rolesRes = await listRoles({ page: 1, page_size: 20 })
    expect(rolesRes.status).toBe(200)
    expect(rolesRes.data).toEqual(responseExamples.listRoles['200'])

    const permCat = await listPermissionCatalog()
    expect(permCat.status).toBe(200)
    expect(permCat.data).toEqual(responseExamples.listPermissionCatalog['200'])

    const fieldCat = await listFieldCatalog()
    expect(fieldCat.status).toBe(200)
    expect(fieldCat.data).toEqual(responseExamples.listFieldCatalog['200'])

    server.use(errorHandlers.createRoleAssignment['403'])
    await expect(
      createRoleAssignment({
        employee_id: '00000000-0000-4000-8000-000000000301',
        role_id: '00000000-0000-4000-8000-000000000401',
        department_id: '00000000-0000-4000-8000-000000000201',
      }),
    ).rejects.toSatisfy((error: unknown) => {
      return error instanceof ApiError && error.status === 403 && error.code === ErrorCode.APPROVAL_REQUIRED
    })

    const createdSync = await createEmployeeExport({ scope: ExportScope.all_filtered })
    expect(createdSync.status).toBe(201)
    expect(createdSync.data).toEqual(responseExamples.createEmployeeExport['201'])

    server.use(
      http.post('*/api/v1/tenant/users/exports', () =>
        HttpResponse.json(responseExamples.createEmployeeExport['202'], { status: 202 }),
      ),
    )
    const createdAsync = await createEmployeeExport({ scope: ExportScope.all_filtered })
    expect(createdAsync.status).toBe(202)
    expect(createdAsync.data).toEqual(responseExamples.createEmployeeExport['202'])

    const jobRes = await getEmployeeExport('00000000-0000-4000-8000-000000000601')
    expect(jobRes.status).toBe(200)
    expect(jobRes.data).toEqual(responseExamples.getEmployeeExport['200'])

    const dlRes = await downloadEmployeeExport('00000000-0000-4000-8000-000000000601')
    expect(dlRes.status).toBe(200)
    expect(dlRes.data).toBeInstanceOf(Blob)
    expect((dlRes.data as Blob).size).toBeGreaterThan(0)

    server.use(errorHandlers.downloadEmployeeExport['409'])
    await expect(downloadEmployeeExport('00000000-0000-4000-8000-000000000601')).rejects.toSatisfy((error: unknown) => {
      return (
        error instanceof ApiError &&
        error.status === 409 &&
        error.code === ErrorCode.EXPORT_STALE &&
        error.response.detail?.reason === 'authorization_changed'
      )
    })

    // 考核结果正式导出契约与默认 MSW 闭环（201 / 202 / 200 / retry 202 / download 200 / 409 EXPORT_STALE）
    const resSync = await createAssessmentResultExport({ scope: ExportScope.all_filtered })
    expect(resSync.status).toBe(201)
    expect(resSync.data).toEqual(responseExamples.createAssessmentResultExport['201'])

    server.use(
      http.post('*/api/v1/tenant/assessments/results/exports', () =>
        HttpResponse.json(responseExamples.createAssessmentResultExport['202'], { status: 202 }),
      ),
    )
    const resAsync = await createAssessmentResultExport({ scope: ExportScope.current_page })
    expect(resAsync.status).toBe(202)
    expect(resAsync.data).toEqual(responseExamples.createAssessmentResultExport['202'])

    const resJob = await getAssessmentResultExport('00000000-0000-4000-8000-000000000975')
    expect(resJob.status).toBe(200)
    expect(resJob.data).toEqual(responseExamples.getAssessmentResultExport['200'])

    const resRetry = await retryAssessmentResultExport('00000000-0000-4000-8000-000000000975')
    expect(resRetry.status).toBe(202)
    expect(resRetry.data).toEqual(responseExamples.retryAssessmentResultExport['202'])

    const resDl = await downloadAssessmentResultExport('00000000-0000-4000-8000-000000000975')
    expect(resDl.status).toBe(200)
    expect(resDl.data).toBeInstanceOf(Blob)
    expect((resDl.data as Blob).size).toBeGreaterThan(0)

    server.use(errorHandlers.downloadAssessmentResultExport['409'])
    await expect(downloadAssessmentResultExport('00000000-0000-4000-8000-000000000975')).rejects.toSatisfy(
      (error: unknown) => {
        return (
          error instanceof ApiError &&
          error.status === 409 &&
          error.code === ErrorCode.EXPORT_STALE &&
          error.response.detail?.reason === 'authorization_changed'
        )
      },
    )
  })

  test('SSE 流入口常量与 OpenAPI 生成的 getOpenEventStreamUrl 完全一致', () => {
    expect(SSE_STREAM_ENDPOINT).toBe(getOpenEventStreamUrl())
  })
})
