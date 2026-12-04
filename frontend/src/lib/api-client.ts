import { z } from 'zod'

import { ErrorCode, type ErrorResponse } from '@/api/generated/model'
import { operationContracts, type OperationContract } from '@/api/generated/response-schemas'
import { compareOpenApiPaths } from '@/lib/contract-codegen'

const jsonValueSchema: z.ZodType = z.lazy(() =>
  z.union([
    z.string(),
    z.number(),
    z.boolean(),
    z.null(),
    z.array(jsonValueSchema),
    z.record(z.string(), jsonValueSchema),
  ]),
)

const errorCodeValues = Object.values(ErrorCode) as [ErrorCode, ...ErrorCode[]]

const errorResponseSchema = z.strictObject({
  code: z.enum(errorCodeValues),
  message: z.string().min(1),
  detail: z.record(z.string(), jsonValueSchema).nullable().optional(),
})

export class ApiError extends Error {
  readonly status: number
  readonly code: ErrorCode
  readonly response: ErrorResponse

  constructor(status: number, response: ErrorResponse) {
    super(response.message)
    this.name = 'ApiError'
    this.status = status
    this.code = response.code
    this.response = response
  }
}

export class ContractError extends Error {
  readonly status: number
  readonly rawBody: string

  constructor(status: number, rawBody: string, reason?: string) {
    super(
      reason
        ? `接口响应不符合契约（HTTP ${String(status)}）：${reason}`
        : `接口响应不符合契约（HTTP ${String(status)}）`,
    )
    this.name = 'ContractError'
    this.status = status
    this.rawBody = rawBody
  }
}

export function matchOperationContract(
  contracts: readonly OperationContract[],
  method: string,
  pathname: string,
): OperationContract | undefined {
  const upperMethod = method.toUpperCase()
  const matched = contracts.filter((entry) => entry.method === upperMethod && entry.pattern.test(pathname))
  if (matched.length <= 1) {
    return matched[0]
  }
  return [...matched].sort((a, b) => compareOpenApiPaths(a.pathTemplate, b.pathTemplate))[0]
}

export function createApiFetch(contracts: readonly OperationContract[]) {
  return async <T>(url: string, init?: RequestInit): Promise<T> => {
    const method = (init?.method ?? 'GET').toUpperCase()
    const requestUrl = new URL(url, window.location.origin)
    const response = await fetch(requestUrl, init)

    if (response.ok) {
      const contract = matchOperationContract(contracts, method, requestUrl.pathname)
      if (!contract) {
        const rawText = await response.text()
        throw new ContractError(response.status, rawText, `未在契约中登记的接口：${method} ${requestUrl.pathname}`)
      }

      const expected = contract.statuses[response.status]
      if (!expected) {
        const rawText = await response.text()
        throw new ContractError(
          response.status,
          rawText,
          `接口 ${contract.operationId} 未声明成功状态码 ${String(response.status)}`,
        )
      }

      if (expected === 'no-content') {
        const rawText = await response.text()
        if (rawText.length > 0) {
          throw new ContractError(
            response.status,
            rawText,
            `接口 ${contract.operationId} 声明 204 无响应体但返回了内容`,
          )
        }
        return { data: undefined, status: response.status, headers: response.headers } as T
      }

      const rawText = await response.text()
      let data: unknown
      try {
        data = JSON.parse(rawText)
      } catch {
        throw new ContractError(response.status, rawText, '响应体不是合法 JSON')
      }

      const checked = expected.safeParse(data)
      if (!checked.success) {
        throw new ContractError(response.status, rawText, checked.error.message)
      }

      return { data: checked.data, status: response.status, headers: response.headers } as T
    }

    const rawText = await response.text()
    let parsed: unknown
    try {
      parsed = JSON.parse(rawText)
    } catch {
      throw new ContractError(response.status, rawText, '错误响应体不是合法 JSON')
    }

    const checkedError = errorResponseSchema.safeParse(parsed)
    if (checkedError.success) {
      throw new ApiError(response.status, checkedError.data as ErrorResponse)
    }

    throw new ContractError(response.status, rawText, checkedError.error.message)
  }
}

export const apiFetch = createApiFetch(operationContracts)
