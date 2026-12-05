import { QueryClient } from '@tanstack/react-query'

import { ApiError, ContractError, isStaleSessionResponseError } from '@/lib/api-client'

export function shouldRetryQuery(failureCount: number, error: unknown): boolean {
  if (isStaleSessionResponseError(error) || error instanceof ApiError || error instanceof ContractError) {
    return false
  }
  return failureCount < 1
}

export function createAppQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: shouldRetryQuery,
        refetchOnWindowFocus: false,
      },
      mutations: {
        retry: false,
      },
    },
  })
}

export const appQueryClient = createAppQueryClient()
