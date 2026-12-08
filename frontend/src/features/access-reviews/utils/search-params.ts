import type {
  AccessReviewCampaignStatus,
  AccessReviewTriggerMode,
  ListAccessReviewCampaignsParams,
} from '@/api/generated/model'

export interface AccessReviewsSearchParams {
  campaign_id?: string
  keyword?: string
  status?: AccessReviewCampaignStatus
  trigger_mode?: AccessReviewTriggerMode
  page: number
  page_size: number
}

const DEFAULT_PAGE = 1
const DEFAULT_PAGE_SIZE = 20
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

function parsePositiveInt(value: unknown, fallback: number): number {
  if (typeof value === 'number' && Number.isInteger(value) && value >= 1) {
    return value
  }
  if (typeof value === 'string' && /^\d+$/.test(value.trim())) {
    const parsed = Number.parseInt(value.trim(), 10)
    if (parsed >= 1) {
      return parsed
    }
  }
  return fallback
}

export function validateAccessReviewsSearchParams(raw: Record<string, unknown>): AccessReviewsSearchParams {
  const campaignIdRaw = typeof raw.campaign_id === 'string' ? raw.campaign_id.trim() : ''
  const campaignId = UUID_RE.test(campaignIdRaw) ? campaignIdRaw : undefined
  const keyword = typeof raw.keyword === 'string' && raw.keyword.trim() ? raw.keyword.trim().slice(0, 64) : undefined
  const status: AccessReviewCampaignStatus | undefined =
    raw.status === 'in_progress' || raw.status === 'completed' || raw.status === 'cancelled' ? raw.status : undefined
  const triggerMode: AccessReviewTriggerMode | undefined =
    raw.trigger_mode === 'scheduled' || raw.trigger_mode === 'manual' ? raw.trigger_mode : undefined

  return {
    ...(campaignId ? { campaign_id: campaignId } : {}),
    ...(keyword ? { keyword } : {}),
    ...(status ? { status } : {}),
    ...(triggerMode ? { trigger_mode: triggerMode } : {}),
    page: parsePositiveInt(raw.page, DEFAULT_PAGE),
    page_size: parsePositiveInt(raw.page_size, DEFAULT_PAGE_SIZE),
  }
}

export function toListAccessReviewCampaignsApiParams(
  search: AccessReviewsSearchParams,
): ListAccessReviewCampaignsParams {
  return {
    ...(search.keyword ? { keyword: search.keyword } : {}),
    ...(search.status ? { status: search.status } : {}),
    ...(search.trigger_mode ? { trigger_mode: search.trigger_mode } : {}),
    page: search.page,
    page_size: search.page_size,
  }
}
