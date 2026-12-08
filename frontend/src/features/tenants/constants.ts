export const TENANT_PERMISSIONS = {
  read: 'platform:tenant:read',
  create: 'platform:tenant:create',
  retryProvisioning: 'platform:tenant:retry_provisioning',
  abandon: 'platform:tenant:abandon',
  updateStatus: 'platform:tenant:update_status',
  updatePlan: 'platform:tenant:update_plan',
  updateExpiry: 'platform:tenant:update_expiry',
  delete: 'platform:tenant:delete',
} as const

export const DEFAULT_TENANTS_PAGE = 1
export const DEFAULT_TENANTS_PAGE_SIZE = 20
export const MAX_TENANTS_PAGE_SIZE = 100
export const TENANTS_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

export const ENABLED_PLANS_FETCH_PAGE_SIZE = 100

export const PROVISIONING_TOTAL_STEPS = 6

/** 开通进行中的低频兜底轮询间隔：SSE 为主通道，轮询只兜住事件与在途读取交错时漏掉的终态。 */
export const PROVISIONING_FALLBACK_POLL_MS = 5_000

/** 单次进度查询内因并发续跑 / 关闭导致读到过期代次或已取代批次时的最大重读次数。 */
export const PROVISIONING_STALE_READ_MAX_ATTEMPTS = 3

export const ADMIN_CANDIDATE_SEARCH_DEBOUNCE_MS = 300
export const ADMIN_CANDIDATE_KEYWORD_MIN_LENGTH = 2
export const ADMIN_CANDIDATE_KEYWORD_MAX_LENGTH = 64
export const ADMIN_CANDIDATE_PAGE_SIZE = 20
