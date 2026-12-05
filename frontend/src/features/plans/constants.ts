import {
  createPlanBodyQuotasAiMonthlyTokenQuotaDefault,
  createPlanBodyQuotasAiMonthlyTokenQuotaMax,
  createPlanBodyQuotasAiMonthlyTokenQuotaMin,
  createPlanBodyQuotasAiRequestsPerUserPerMinuteDefault,
  createPlanBodyQuotasAiRequestsPerUserPerMinuteMax,
  createPlanBodyQuotasAiRequestsPerUserPerMinuteMin,
  createPlanBodyQuotasMaxConcurrentTasksDefault,
  createPlanBodyQuotasMaxConcurrentTasksMax,
  createPlanBodyQuotasMaxConcurrentTasksMin,
  createPlanBodyQuotasMaxUsersDefault,
  createPlanBodyQuotasMaxUsersMax,
  createPlanBodyQuotasMaxUsersMin,
  createPlanBodyQuotasStorageQuotaGbDefault,
  createPlanBodyQuotasStorageQuotaGbMax,
  createPlanBodyQuotasStorageQuotaGbMin,
} from '@/api/generated/zod/plans/plans.zod'

export const PLAN_PERMISSIONS = {
  read: 'platform:plan:read',
  create: 'platform:plan:create',
  update: 'platform:plan:update',
  updateStatus: 'platform:plan:update_status',
} as const

export const DEFAULT_PLANS_PAGE = 1
export const DEFAULT_PLANS_PAGE_SIZE = 20
export const MAX_PLANS_PAGE_SIZE = 100
export const PLANS_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

export type PlanQuotaFieldKey =
  | 'max_users'
  | 'storage_quota_gb'
  | 'max_concurrent_tasks'
  | 'ai_monthly_token_quota'
  | 'ai_requests_per_user_per_minute'

export interface PlanQuotaFieldSpec {
  key: PlanQuotaFieldKey
  label: string
  unit: string
  defaultValue: number
  min: number
  max: number
  placeholder: string
}

export const PLAN_QUOTA_SPEC_MAP: Readonly<Record<PlanQuotaFieldKey, PlanQuotaFieldSpec>> = {
  max_users: {
    key: 'max_users',
    label: '最大用户数上限',
    unit: '人',
    defaultValue: createPlanBodyQuotasMaxUsersDefault,
    min: createPlanBodyQuotasMaxUsersMin,
    max: createPlanBodyQuotasMaxUsersMax,
    placeholder: String(createPlanBodyQuotasMaxUsersDefault),
  },
  storage_quota_gb: {
    key: 'storage_quota_gb',
    label: '存储空间配额（GB）',
    unit: 'GB',
    defaultValue: createPlanBodyQuotasStorageQuotaGbDefault,
    min: createPlanBodyQuotasStorageQuotaGbMin,
    max: createPlanBodyQuotasStorageQuotaGbMax,
    placeholder: String(createPlanBodyQuotasStorageQuotaGbDefault),
  },
  max_concurrent_tasks: {
    key: 'max_concurrent_tasks',
    label: '最大并发任务数',
    unit: '个',
    defaultValue: createPlanBodyQuotasMaxConcurrentTasksDefault,
    min: createPlanBodyQuotasMaxConcurrentTasksMin,
    max: createPlanBodyQuotasMaxConcurrentTasksMax,
    placeholder: String(createPlanBodyQuotasMaxConcurrentTasksDefault),
  },
  ai_monthly_token_quota: {
    key: 'ai_monthly_token_quota',
    label: 'AI 月度 Token 配额',
    unit: 'Token',
    defaultValue: createPlanBodyQuotasAiMonthlyTokenQuotaDefault,
    min: createPlanBodyQuotasAiMonthlyTokenQuotaMin,
    max: createPlanBodyQuotasAiMonthlyTokenQuotaMax,
    placeholder: String(createPlanBodyQuotasAiMonthlyTokenQuotaDefault),
  },
  ai_requests_per_user_per_minute: {
    key: 'ai_requests_per_user_per_minute',
    label: '单用户每分钟 AI 请求上限',
    unit: '次/分',
    defaultValue: createPlanBodyQuotasAiRequestsPerUserPerMinuteDefault,
    min: createPlanBodyQuotasAiRequestsPerUserPerMinuteMin,
    max: createPlanBodyQuotasAiRequestsPerUserPerMinuteMax,
    placeholder: String(createPlanBodyQuotasAiRequestsPerUserPerMinuteDefault),
  },
}

export const PLAN_QUOTA_FIELD_SPECS: readonly PlanQuotaFieldSpec[] = [
  PLAN_QUOTA_SPEC_MAP.max_users,
  PLAN_QUOTA_SPEC_MAP.storage_quota_gb,
  PLAN_QUOTA_SPEC_MAP.max_concurrent_tasks,
  PLAN_QUOTA_SPEC_MAP.ai_monthly_token_quota,
  PLAN_QUOTA_SPEC_MAP.ai_requests_per_user_per_minute,
] as const
