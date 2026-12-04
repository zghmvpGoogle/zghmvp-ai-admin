import { ErrorCode, type ErrorResponse } from '@/api/generated/model'

const VALID_ERROR_CODES = new Set<string>(Object.values(ErrorCode))

function isErrorCode(value: unknown): value is ErrorCode {
  return typeof value === 'string' && VALID_ERROR_CODES.has(value)
}

function isErrorResponse(value: unknown): value is ErrorResponse {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    return false
  }
  const record = value as Record<string, unknown>
  return isErrorCode(record.code) && typeof record.message === 'string'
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

  constructor(status: number, rawBody: string) {
    super(`接口响应不符合契约（HTTP ${String(status)}）`)
    this.name = 'ContractError'
    this.status = status
    this.rawBody = rawBody
  }
}

export const apiFetch = async <T>(url: string, init?: RequestInit): Promise<T> => {
  const response = await fetch(new URL(url, window.location.origin), init)

  if (response.ok) {
    if (response.status === 204) {
      return { data: undefined, status: response.status, headers: response.headers } as T
    }
    const rawText = await response.text()
    try {
      const data: unknown = JSON.parse(rawText)
      return { data, status: response.status, headers: response.headers } as T
    } catch {
      throw new ContractError(response.status, rawText)
    }
  }

  const rawText = await response.text()
  let parsed: unknown
  try {
    parsed = JSON.parse(rawText)
  } catch {
    throw new ContractError(response.status, rawText)
  }

  if (isErrorResponse(parsed)) {
    throw new ApiError(response.status, parsed)
  }

  throw new ContractError(response.status, rawText)
}
