import { PlatformAccountStatus } from '@/api/generated/model'
import {
  DEFAULT_PLATFORM_ADMINS_PAGE,
  DEFAULT_PLATFORM_ADMINS_PAGE_SIZE,
  MAX_PLATFORM_ADMINS_PAGE_SIZE,
} from '@/features/platform/constants'

export interface PlatformAdminsSearch {
  page: number
  page_size: number
}

export interface PlatformAccountsSearch {
  keyword?: string
  status?: PlatformAccountStatus
  page: number
  page_size: number
}

function parsePositiveInteger(raw: unknown, fallback: number, max?: number): number {
  let parsed: number
  if (typeof raw === 'number') {
    parsed = raw
  } else if (typeof raw === 'string' && /^\d+$/.test(raw.trim())) {
    parsed = Number.parseInt(raw.trim(), 10)
  } else {
    return fallback
  }

  if (!Number.isSafeInteger(parsed) || parsed < 1) {
    return fallback
  }

  if (max !== undefined && parsed > max) {
    return max
  }

  return parsed
}

export function parsePlatformAdminsSearch(search: Record<string, unknown>): PlatformAdminsSearch {
  return {
    page: parsePositiveInteger(search.page, DEFAULT_PLATFORM_ADMINS_PAGE),
    page_size: parsePositiveInteger(search.page_size, DEFAULT_PLATFORM_ADMINS_PAGE_SIZE, MAX_PLATFORM_ADMINS_PAGE_SIZE),
  }
}

export function parsePlatformAccountsSearch(search: Record<string, unknown>): PlatformAccountsSearch {
  const rawKeyword = typeof search.keyword === 'string' ? search.keyword.trim() : ''
  const rawStatus =
    search.status === PlatformAccountStatus.active || search.status === PlatformAccountStatus.banned
      ? search.status
      : undefined
  return {
    ...(rawKeyword.length > 0 ? { keyword: rawKeyword } : {}),
    ...(rawStatus ? { status: rawStatus } : {}),
    page: parsePositiveInteger(search.page, DEFAULT_PLATFORM_ADMINS_PAGE),
    page_size: parsePositiveInteger(search.page_size, DEFAULT_PLATFORM_ADMINS_PAGE_SIZE, MAX_PLATFORM_ADMINS_PAGE_SIZE),
  }
}
