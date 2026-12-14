import { ApiError, ContractError } from '@/lib/api-client'
import type { SerializedRefreshFailure } from '@/lib/session-coordinator'

export function serializeRefreshError(error: unknown): SerializedRefreshFailure {
  if (error instanceof ApiError) {
    return {
      kind: 'api_error',
      status: error.status,
      code: error.code,
      message: error.response.message,
      detail: error.response.detail ?? null,
    }
  }
  if (error instanceof ContractError) {
    return {
      kind: 'contract_error',
      status: error.status,
      rawBody: error.rawBody,
      message: error.message,
    }
  }
  if (error instanceof Error) {
    return {
      kind: 'network_error',
      name: error.name,
      message: error.message,
    }
  }
  return {
    kind: 'network_error',
    name: 'Error',
    message: String(error),
  }
}

export function deserializeRefreshError(failure: SerializedRefreshFailure): Error {
  switch (failure.kind) {
    case 'api_error':
      return new ApiError(failure.status, {
        code: failure.code,
        message: failure.message,
        detail: failure.detail,
      })
    case 'contract_error': {
      // 广播携带的是完整消息，不能再把它当成原因重复加上 HTTP 状态说明。
      const error = new ContractError(failure.status, failure.rawBody)
      error.message = failure.message
      return error
    }
    case 'network_error': {
      const error = failure.name === 'TypeError' ? new TypeError(failure.message) : new Error(failure.message)
      error.name = failure.name
      return error
    }
  }
}
