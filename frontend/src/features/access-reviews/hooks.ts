import { useStore } from 'zustand'

import type { ListAccessReviewCampaignsParams, ListAccessReviewItemsParams } from '@/api/generated/model'
import {
  getGetAccessReviewCampaignQueryKey,
  getListAccessReviewCampaignsQueryKey,
  getListAccessReviewItemsQueryKey,
  useCancelAccessReviewCampaign,
  useCreateAccessReviewCampaign,
  useDecideAccessReviewItem,
  useGetAccessReviewCampaign,
  useListAccessReviewCampaigns,
  useListAccessReviewItems,
} from '@/api/generated/react-query/access-reviews/access-reviews'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export {
  getGetAccessReviewCampaignQueryKey,
  getListAccessReviewCampaignsQueryKey,
  getListAccessReviewItemsQueryKey,
  useCancelAccessReviewCampaign,
  useCreateAccessReviewCampaign,
  useDecideAccessReviewItem,
}

export function useAccessReviewCampaignsQuery(
  params: ListAccessReviewCampaignsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListAccessReviewCampaigns(params, {
    query: {
      queryKey: withTenantQueryKey(getListAccessReviewCampaignsQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useAccessReviewCampaignDetailQuery(
  campaignId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useGetAccessReviewCampaign(campaignId ?? '', {
    query: {
      queryKey: withTenantQueryKey(getGetAccessReviewCampaignQueryKey(campaignId ?? ''), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && Boolean(campaignId),
    },
  })
}

export function useAccessReviewItemsQuery(
  campaignId: string | null,
  params: ListAccessReviewItemsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListAccessReviewItems(campaignId ?? '', params, {
    query: {
      queryKey: withTenantQueryKey(getListAccessReviewItemsQueryKey(campaignId ?? '', params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && Boolean(campaignId),
    },
  })
}
