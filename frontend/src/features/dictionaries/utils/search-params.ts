import { DictionaryStatus } from '@/api/generated/model'

export interface DictionariesSearchParams {
  page: number
  page_size: number
  keyword?: string
  status?: DictionaryStatus
}

function parsePositiveInt(raw: unknown, fallback: number, max?: number): number {
  const num = typeof raw === 'number' ? raw : typeof raw === 'string' ? Number.parseInt(raw, 10) : Number.NaN
  if (!Number.isInteger(num) || num < 1) {
    return fallback
  }
  return max !== undefined ? Math.min(num, max) : num
}

export function validateDictionariesSearchParams(search: Record<string, unknown>): DictionariesSearchParams {
  const page = parsePositiveInt(search.page, 1)
  const pageSize = parsePositiveInt(search.page_size, 20, 100)
  const rawKeyword = typeof search.keyword === 'string' ? search.keyword.trim().slice(0, 64) : ''
  const rawStatus = search.status
  const status =
    rawStatus === DictionaryStatus.enabled || rawStatus === DictionaryStatus.disabled ? rawStatus : undefined

  return {
    page,
    page_size: pageSize,
    ...(rawKeyword.length > 0 ? { keyword: rawKeyword } : {}),
    ...(status !== undefined ? { status } : {}),
  }
}
