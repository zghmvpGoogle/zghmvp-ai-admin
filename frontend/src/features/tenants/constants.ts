export const TENANT_PERMISSIONS = {
  read: 'platform:tenant:read',
  create: 'platform:tenant:create',
  updateStatus: 'platform:tenant:update_status',
  updatePlan: 'platform:tenant:update_plan',
  updateExpiry: 'platform:tenant:update_expiry',
} as const

export const DEFAULT_TENANTS_PAGE = 1
export const DEFAULT_TENANTS_PAGE_SIZE = 20
export const MAX_TENANTS_PAGE_SIZE = 100
export const TENANTS_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

export const ENABLED_PLANS_FETCH_PAGE_SIZE = 100
