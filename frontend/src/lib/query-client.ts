import { QueryClient } from '@tanstack/react-query'

import {
  ApiError,
  ContractError,
  isAnnouncementGateUnavailableError,
  isStaleSessionResponseError,
} from '@/lib/api-client'
import { isChunkLoadError } from '@/lib/chunk-error'

export function shouldRetryQuery(failureCount: number, error: unknown): boolean {
  if (
    isStaleSessionResponseError(error) ||
    isAnnouncementGateUnavailableError(error) ||
    isChunkLoadError(error) ||
    error instanceof ApiError ||
    error instanceof ContractError
  ) {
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

export function withTenantQueryKey<const TKey extends readonly unknown[]>(
  baseKey: TKey,
  tenantId: string | null | undefined,
) {
  return [...baseKey, { tenantId: tenantId ?? null }] as const
}

export const appQueryClient = createAppQueryClient()
