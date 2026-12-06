import {
  AuditActorType,
  AuditOutcome,
  TenantAuditActorType,
  TenantAuditCategory,
  TenantAuditOutcome,
  type ExportPlatformAuditLogsRequest,
  type ExportTenantAuditEventsRequest,
  type ListPlatformAuditLogsParams,
  type ListTenantAuditEventsParams,
} from '@/api/generated/model'
import { AUDIT_DEFAULT_PAGE, AUDIT_DEFAULT_PAGE_SIZE, AUDIT_MAX_PAGE_SIZE } from '@/features/audit/constants'
import { buildDefaultAuditDateRange, isValidDateInput, toAuditApiDateRange } from '@/features/audit/utils/date-range'

export interface PlatformAuditSearchParams {
  occurred_from: string
  occurred_to: string
  action?: string
  actor_type?: AuditActorType
  actor_account_id?: string
  target_type?: string
  target_id?: string
  outcome?: AuditOutcome
  request_id?: string
  page: number
  page_size: number
}

export interface TenantAuditSearchParams {
  category: TenantAuditCategory
  occurred_from: string
  occurred_to: string
  action?: string
  actor_type?: TenantAuditActorType
  actor_employee_id?: string
  target_type?: string
  target_id?: string
  outcome?: TenantAuditOutcome
  request_id?: string
  page: number
  page_size: number
}

const VALID_PLATFORM_ACTOR_TYPES = new Set<string>(Object.values(AuditActorType))
const VALID_TENANT_ACTOR_TYPES = new Set<string>(Object.values(TenantAuditActorType))
const VALID_TENANT_CATEGORIES = new Set<string>(Object.values(TenantAuditCategory))
const VALID_OUTCOMES = new Set<string>(Object.values(AuditOutcome))

function parsePositiveInt(raw: unknown, fallback: number, max?: number): number {
  const num =
    typeof raw === 'number'
      ? raw
      : typeof raw === 'string' && raw.trim() !== ''
        ? Number.parseInt(raw.trim(), 10)
        : Number.NaN
  if (!Number.isSafeInteger(num) || num < 1) {
    return fallback
  }
  return max !== undefined ? Math.min(num, max) : num
}

function cleanOptionalText(raw: unknown): string | undefined {
  if (typeof raw !== 'string') {
    return undefined
  }
  const trimmed = raw.trim()
  return trimmed.length > 0 ? trimmed : undefined
}

export function validatePlatformAuditSearchParams(raw: Record<string, unknown>): PlatformAuditSearchParams {
  const defaults = buildDefaultAuditDateRange()
  const occurred_from =
    typeof raw.occurred_from === 'string' && isValidDateInput(raw.occurred_from.trim())
      ? raw.occurred_from.trim()
      : defaults.from
  const occurred_to =
    typeof raw.occurred_to === 'string' && isValidDateInput(raw.occurred_to.trim())
      ? raw.occurred_to.trim()
      : defaults.to

  const result: PlatformAuditSearchParams = {
    occurred_from,
    occurred_to,
    page: parsePositiveInt(raw.page, AUDIT_DEFAULT_PAGE),
    page_size: parsePositiveInt(raw.page_size, AUDIT_DEFAULT_PAGE_SIZE, AUDIT_MAX_PAGE_SIZE),
  }

  const action = cleanOptionalText(raw.action)
  if (action) result.action = action
  if (typeof raw.actor_type === 'string' && VALID_PLATFORM_ACTOR_TYPES.has(raw.actor_type)) {
    result.actor_type = raw.actor_type as AuditActorType
  }
  const actorAccountId = cleanOptionalText(raw.actor_account_id)
  if (actorAccountId) result.actor_account_id = actorAccountId
  const targetType = cleanOptionalText(raw.target_type)
  if (targetType) result.target_type = targetType
  const targetId = cleanOptionalText(raw.target_id)
  if (targetId) result.target_id = targetId
  if (typeof raw.outcome === 'string' && VALID_OUTCOMES.has(raw.outcome)) {
    result.outcome = raw.outcome as AuditOutcome
  }
  const requestId = cleanOptionalText(raw.request_id)
  if (requestId) result.request_id = requestId
  return result
}

export function validateTenantAuditSearchParams(raw: Record<string, unknown>): TenantAuditSearchParams {
  const defaults = buildDefaultAuditDateRange()
  const category =
    typeof raw.category === 'string' && VALID_TENANT_CATEGORIES.has(raw.category)
      ? (raw.category as TenantAuditCategory)
      : TenantAuditCategory.operation
  const occurred_from =
    typeof raw.occurred_from === 'string' && isValidDateInput(raw.occurred_from.trim())
      ? raw.occurred_from.trim()
      : defaults.from
  const occurred_to =
    typeof raw.occurred_to === 'string' && isValidDateInput(raw.occurred_to.trim())
      ? raw.occurred_to.trim()
      : defaults.to

  const result: TenantAuditSearchParams = {
    category,
    occurred_from,
    occurred_to,
    page: parsePositiveInt(raw.page, AUDIT_DEFAULT_PAGE),
    page_size: parsePositiveInt(raw.page_size, AUDIT_DEFAULT_PAGE_SIZE, AUDIT_MAX_PAGE_SIZE),
  }

  const action = cleanOptionalText(raw.action)
  if (action) result.action = action
  if (typeof raw.actor_type === 'string' && VALID_TENANT_ACTOR_TYPES.has(raw.actor_type)) {
    result.actor_type = raw.actor_type as TenantAuditActorType
  }
  const actorEmployeeId = cleanOptionalText(raw.actor_employee_id)
  if (actorEmployeeId) result.actor_employee_id = actorEmployeeId
  const targetType = cleanOptionalText(raw.target_type)
  if (targetType) result.target_type = targetType
  const targetId = cleanOptionalText(raw.target_id)
  if (targetId) result.target_id = targetId
  if (typeof raw.outcome === 'string' && VALID_OUTCOMES.has(raw.outcome)) {
    result.outcome = raw.outcome as TenantAuditOutcome
  }
  const requestId = cleanOptionalText(raw.request_id)
  if (requestId) result.request_id = requestId
  return result
}

export function toPlatformAuditApiParams(search: PlatformAuditSearchParams): ListPlatformAuditLogsParams {
  const range = toAuditApiDateRange(search.occurred_from, search.occurred_to)
  return {
    ...range,
    page: search.page,
    page_size: search.page_size,
    ...(search.action ? { action: search.action } : {}),
    ...(search.actor_type ? { actor_type: search.actor_type } : {}),
    ...(search.actor_account_id ? { actor_account_id: search.actor_account_id } : {}),
    ...(search.target_type ? { target_type: search.target_type } : {}),
    ...(search.target_id ? { target_id: search.target_id } : {}),
    ...(search.outcome ? { outcome: search.outcome } : {}),
    ...(search.request_id ? { request_id: search.request_id } : {}),
  }
}

export function toPlatformAuditExportPayload(search: PlatformAuditSearchParams): ExportPlatformAuditLogsRequest {
  const range = toAuditApiDateRange(search.occurred_from, search.occurred_to)
  return {
    ...range,
    ...(search.action ? { action: search.action } : {}),
    ...(search.actor_type ? { actor_type: search.actor_type } : {}),
    ...(search.actor_account_id ? { actor_account_id: search.actor_account_id } : {}),
    ...(search.target_type ? { target_type: search.target_type } : {}),
    ...(search.target_id ? { target_id: search.target_id } : {}),
    ...(search.outcome ? { outcome: search.outcome } : {}),
    ...(search.request_id ? { request_id: search.request_id } : {}),
  }
}

export function toTenantAuditApiParams(search: TenantAuditSearchParams): ListTenantAuditEventsParams {
  const range = toAuditApiDateRange(search.occurred_from, search.occurred_to)
  return {
    ...range,
    category: search.category,
    page: search.page,
    page_size: search.page_size,
    ...(search.action ? { action: search.action } : {}),
    ...(search.actor_type ? { actor_type: search.actor_type } : {}),
    ...(search.actor_employee_id ? { actor_employee_id: search.actor_employee_id } : {}),
    ...(search.target_type ? { target_type: search.target_type } : {}),
    ...(search.target_id ? { target_id: search.target_id } : {}),
    ...(search.outcome ? { outcome: search.outcome } : {}),
    ...(search.request_id ? { request_id: search.request_id } : {}),
  }
}

export function toTenantAuditExportPayload(search: TenantAuditSearchParams): ExportTenantAuditEventsRequest {
  const range = toAuditApiDateRange(search.occurred_from, search.occurred_to)
  return {
    ...range,
    category: search.category,
    ...(search.action ? { action: search.action } : {}),
    ...(search.actor_type ? { actor_type: search.actor_type } : {}),
    ...(search.actor_employee_id ? { actor_employee_id: search.actor_employee_id } : {}),
    ...(search.target_type ? { target_type: search.target_type } : {}),
    ...(search.target_id ? { target_id: search.target_id } : {}),
    ...(search.outcome ? { outcome: search.outcome } : {}),
    ...(search.request_id ? { request_id: search.request_id } : {}),
  }
}
