import { z } from 'zod'

import { ErrorCode, type ErrorResponse } from '@/api/generated/model'
import { responseSchemas } from '@/api/generated/response-schemas'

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

export interface ApiFetchOptions extends RequestInit {
  responseSchema?: z.ZodType
}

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

function findGeneratedResponseSchema(method: string, pathname: string): z.ZodType | undefined {
  const upperMethod = method.toUpperCase()
  return responseSchemas.find((entry) => entry.method === upperMethod && entry.pattern.test(pathname))?.schema
}

export const apiFetch = async <T>(url: string, init?: ApiFetchOptions): Promise<T> => {
  const { responseSchema, ...fetchInit } = init ?? {}
  const requestUrl = new URL(url, window.location.origin)
  const response = await fetch(requestUrl, fetchInit)

  if (response.ok) {
    if (response.status === 204) {
      return { data: undefined, status: response.status, headers: response.headers } as T
    }
    const rawText = await response.text()
    let data: unknown
    try {
      data = JSON.parse(rawText)
    } catch {
      throw new ContractError(response.status, rawText, '响应体不是合法 JSON')
    }

    const schema = responseSchema ?? findGeneratedResponseSchema(fetchInit.method ?? 'GET', requestUrl.pathname)
    if (schema) {
      const checked = schema.safeParse(data)
      if (!checked.success) {
        throw new ContractError(response.status, rawText, checked.error.message)
      }
      data = checked.data
    }

    return { data, status: response.status, headers: response.headers } as T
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
