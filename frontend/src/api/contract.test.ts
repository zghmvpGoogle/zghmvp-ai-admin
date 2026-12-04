import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { getHealth } from '@/api/generated/react-query/health/health'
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
  test('成功响应与契约样例一致', async () => {
    const result = await getHealth()
    expect(result.status).toBe(200)
    expect(result.data).toEqual(responseExamples.getHealth['200'])
  })

  test('符合 ErrorResponse 契约的非 2xx 响应抛出 ApiError', async () => {
    server.use(
      http.get('*/api/v1/health', () =>
        HttpResponse.json({ code: 'PERMISSION_DENIED', message: '无权限' }, { status: 403 }),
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

  test('不符合契约的非 2xx 响应抛出 ContractError（Fail-Fast）', async () => {
    server.use(http.get('*/api/v1/health', () => HttpResponse.json({ foo: 1 }, { status: 500 })))

    await expect(getHealth()).rejects.toSatisfy((error: unknown) => {
      return error instanceof ContractError && error.status === 500
    })
  })
})
