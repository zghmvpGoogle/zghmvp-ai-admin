import { DEFAULT_TENANTS_PAGE, DEFAULT_TENANTS_PAGE_SIZE, MAX_TENANTS_PAGE_SIZE } from '@/features/tenants/constants'

export interface TenantsSearch {
  page: number
  page_size: number
  provisioning_tenant_id?: string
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

export function parseTenantsSearch(search: Record<string, unknown>): TenantsSearch {
  const result: TenantsSearch = {
    page: parsePositiveInteger(search.page, DEFAULT_TENANTS_PAGE),
    page_size: parsePositiveInteger(search.page_size, DEFAULT_TENANTS_PAGE_SIZE, MAX_TENANTS_PAGE_SIZE),
  }
  if (typeof search.provisioning_tenant_id === 'string' && search.provisioning_tenant_id.trim().length > 0) {
    result.provisioning_tenant_id = search.provisioning_tenant_id.trim()
  }
  return result
}
