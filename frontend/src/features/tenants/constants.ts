export const TENANT_PERMISSIONS = {
  read: 'platform:tenant:read',
  create: 'platform:tenant:create',
  retryProvisioning: 'platform:tenant:retry_provisioning',
  abandon: 'platform:tenant:abandon',
  updateStatus: 'platform:tenant:update_status',
  updatePlan: 'platform:tenant:update_plan',
  updateExpiry: 'platform:tenant:update_expiry',
} as const

export const DEFAULT_TENANTS_PAGE = 1
export const DEFAULT_TENANTS_PAGE_SIZE = 20
export const MAX_TENANTS_PAGE_SIZE = 100
export const TENANTS_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

export const ENABLED_PLANS_FETCH_PAGE_SIZE = 100

export const PROVISIONING_POLL_INTERVAL_MS = 2_000
export const PROVISIONING_TOTAL_STEPS = 6

export const ADMIN_CANDIDATE_SEARCH_DEBOUNCE_MS = 300
export const ADMIN_CANDIDATE_KEYWORD_MIN_LENGTH = 2
export const ADMIN_CANDIDATE_KEYWORD_MAX_LENGTH = 64
export const ADMIN_CANDIDATE_PAGE_SIZE = 20
