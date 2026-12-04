import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { getHealth } from '@/api/generated/react-query/health/health'
import { GetHealthResponse } from '@/api/generated/zod/health/health.zod'
import { ApiError, ContractError } from '@/lib/api-client'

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
  test('成功响应与契约样例一致并通过 Zod 校验', async () => {
    const result = await getHealth()
    expect(result.status).toBe(200)
    expect(result.data).toEqual(responseExamples.getHealth['200'])
  })

  test('2xx 成功响应不符合生成的 Zod 契约时抛出 ContractError（Fail-Fast）', async () => {
    server.use(http.get('*/api/v1/health', () => HttpResponse.json({}, { status: 200 })))

    await expect(getHealth()).rejects.toSatisfy((error: unknown) => {
      return error instanceof ContractError && error.status === 200
    })

    await expect(getHealth({ responseSchema: GetHealthResponse })).rejects.toSatisfy((error: unknown) => {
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

  test('非 2xx 响应携带非法 detail（如数组或非对象）时抛出 ContractError', async () => {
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
})
