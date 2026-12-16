import {
  createPlanBodyQuotasAiMonthlyTokenQuotaDefault,
  createPlanBodyQuotasAiMonthlyTokenQuotaMax,
  createPlanBodyQuotasAiMonthlyTokenQuotaMin,
  createPlanBodyQuotasAiRequestsPerUserPerMinuteDefault,
  createPlanBodyQuotasAiRequestsPerUserPerMinuteMax,
  createPlanBodyQuotasAiRequestsPerUserPerMinuteMin,
  createPlanBodyQuotasAnalysisHistoryRetentionDaysDefault,
  createPlanBodyQuotasAnalysisHistoryRetentionDaysMax,
  createPlanBodyQuotasAnalysisHistoryRetentionDaysMin,
  createPlanBodyQuotasMaxAnalysisConcurrentRunsDefault,
  createPlanBodyQuotasMaxAnalysisConcurrentRunsMax,
  createPlanBodyQuotasMaxAnalysisConcurrentRunsMin,
  createPlanBodyQuotasMaxAnalysisProjectsDefault,
  createPlanBodyQuotasMaxAnalysisProjectsMax,
  createPlanBodyQuotasMaxAnalysisProjectsMin,
  createPlanBodyQuotasMaxAnalysisSchedulesDefault,
  createPlanBodyQuotasMaxAnalysisSchedulesMax,
  createPlanBodyQuotasMaxAnalysisSchedulesMin,
  createPlanBodyQuotasMaxAnalysisShareLinksDefault,
  createPlanBodyQuotasMaxAnalysisShareLinksMax,
  createPlanBodyQuotasMaxAnalysisShareLinksMin,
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

export const PLANS_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

export type PlanQuotaFieldKey =
  | 'max_users'
  | 'storage_quota_gb'
  | 'max_concurrent_tasks'
  | 'ai_monthly_token_quota'
  | 'ai_requests_per_user_per_minute'
  | 'max_analysis_projects'
  | 'max_analysis_concurrent_runs'
  | 'max_analysis_schedules'
  | 'max_analysis_share_links'
  | 'analysis_history_retention_days'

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
    label: '存储空间配额',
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
  max_analysis_projects: {
    key: 'max_analysis_projects',
    label: '最大活跃分析项目数',
    unit: '个',
    defaultValue: createPlanBodyQuotasMaxAnalysisProjectsDefault,
    min: createPlanBodyQuotasMaxAnalysisProjectsMin,
    max: createPlanBodyQuotasMaxAnalysisProjectsMax,
    placeholder: String(createPlanBodyQuotasMaxAnalysisProjectsDefault),
  },
  max_analysis_concurrent_runs: {
    key: 'max_analysis_concurrent_runs',
    label: '最大分析并发运行数',
    unit: '个',
    defaultValue: createPlanBodyQuotasMaxAnalysisConcurrentRunsDefault,
    min: createPlanBodyQuotasMaxAnalysisConcurrentRunsMin,
    max: createPlanBodyQuotasMaxAnalysisConcurrentRunsMax,
    placeholder: String(createPlanBodyQuotasMaxAnalysisConcurrentRunsDefault),
  },
  max_analysis_schedules: {
    key: 'max_analysis_schedules',
    label: '最大启用后台调度数',
    unit: '个',
    defaultValue: createPlanBodyQuotasMaxAnalysisSchedulesDefault,
    min: createPlanBodyQuotasMaxAnalysisSchedulesMin,
    max: createPlanBodyQuotasMaxAnalysisSchedulesMax,
    placeholder: String(createPlanBodyQuotasMaxAnalysisSchedulesDefault),
  },
  max_analysis_share_links: {
    key: 'max_analysis_share_links',
    label: '最大有效外部分享链接数',
    unit: '条',
    defaultValue: createPlanBodyQuotasMaxAnalysisShareLinksDefault,
    min: createPlanBodyQuotasMaxAnalysisShareLinksMin,
    max: createPlanBodyQuotasMaxAnalysisShareLinksMax,
    placeholder: String(createPlanBodyQuotasMaxAnalysisShareLinksDefault),
  },
  analysis_history_retention_days: {
    key: 'analysis_history_retention_days',
    label: '分析历史版本留存天数',
    unit: '天',
    defaultValue: createPlanBodyQuotasAnalysisHistoryRetentionDaysDefault,
    min: createPlanBodyQuotasAnalysisHistoryRetentionDaysMin,
    max: createPlanBodyQuotasAnalysisHistoryRetentionDaysMax,
    placeholder: String(createPlanBodyQuotasAnalysisHistoryRetentionDaysDefault),
  },
}

export const PLAN_QUOTA_FIELD_SPECS: readonly PlanQuotaFieldSpec[] = [
  PLAN_QUOTA_SPEC_MAP.max_users,
  PLAN_QUOTA_SPEC_MAP.storage_quota_gb,
  PLAN_QUOTA_SPEC_MAP.max_concurrent_tasks,
  PLAN_QUOTA_SPEC_MAP.ai_monthly_token_quota,
  PLAN_QUOTA_SPEC_MAP.ai_requests_per_user_per_minute,
  PLAN_QUOTA_SPEC_MAP.max_analysis_projects,
  PLAN_QUOTA_SPEC_MAP.max_analysis_concurrent_runs,
  PLAN_QUOTA_SPEC_MAP.max_analysis_schedules,
  PLAN_QUOTA_SPEC_MAP.max_analysis_share_links,
  PLAN_QUOTA_SPEC_MAP.analysis_history_retention_days,
] as const
