import { useQuery } from '@tanstack/react-query'

import { PlanStatus, type PlanListItem } from '@/api/generated/model'
import { getListPlansQueryKey, listPlans } from '@/api/generated/react-query/plans/plans'
import { ENABLED_PLANS_FETCH_PAGE_SIZE } from '@/features/tenants/constants'

export const ENABLED_PLANS_ALL_QUERY_KEY = [...getListPlansQueryKey({ status: PlanStatus.enabled }), 'all'] as const

export async function fetchAllEnabledPlans(signal?: AbortSignal): Promise<PlanListItem[]> {
  const allItems: PlanListItem[] = []
  const seenPlanIds = new Set<string>()
  let page = 1
  let hasMorePages = true

  while (hasMorePages) {
    if (signal?.aborted) {
      throw new DOMException('请求已取消', 'AbortError')
    }

    const response = await listPlans(
      {
        page,
        page_size: ENABLED_PLANS_FETCH_PAGE_SIZE,
        status: PlanStatus.enabled,
      },
      { signal },
    )

    if (response.status !== 200) {
      throw new Error(`加载功能套餐列表失败（HTTP ${String(response.status)}）`)
    }

    const { items, total, page_size: effectivePageSize } = response.data
    for (const item of items) {
      if (!seenPlanIds.has(item.plan_id)) {
        seenPlanIds.add(item.plan_id)
        allItems.push(item)
      }
    }

    const stepSize = Math.max(1, effectivePageSize)
    const totalPages = Math.ceil(total / stepSize)
    if (items.length === 0 || page >= totalPages || allItems.length >= total) {
      hasMorePages = false
    } else {
      page += 1
    }
  }

  return allItems
}

export function useAllEnabledPlans(enabled = true) {
  return useQuery({
    queryKey: ENABLED_PLANS_ALL_QUERY_KEY,
    queryFn: ({ signal }) => fetchAllEnabledPlans(signal),
    enabled,
    staleTime: 0,
    gcTime: 0,
    refetchOnWindowFocus: false,
  })
}
