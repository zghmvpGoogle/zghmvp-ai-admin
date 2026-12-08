export const DEFAULT_PLANS_PAGE = 1
export const DEFAULT_PLANS_PAGE_SIZE = 20
export const MAX_PLANS_PAGE_SIZE = 100

export interface PlansSearch {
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

export function parsePlansSearch(search: Record<string, unknown>): PlansSearch {
  return {
    page: parsePositiveInteger(search.page, DEFAULT_PLANS_PAGE),
    page_size: parsePositiveInteger(search.page_size, DEFAULT_PLANS_PAGE_SIZE, MAX_PLANS_PAGE_SIZE),
  }
}
