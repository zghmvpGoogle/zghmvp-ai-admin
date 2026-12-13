import { useStore } from 'zustand'

import type { ListDataSourcesParams } from '@/api/generated/model'
import {
  getGetDataSourceQueryKey,
  getInspectDataSourceTablesQueryKey,
  getListDataSourcesQueryKey,
  useCreateDataSource,
  useDisableDataSource,
  useEnableDataSource,
  useGetDataSource,
  useInspectDataSourceTables,
  useListDataSources,
  usePreviewDataSourceConnection,
  useTestDataSourceConnection,
  useUpdateDataSource,
} from '@/api/generated/react-query/data-sources/data-sources'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export {
  getGetDataSourceQueryKey,
  getInspectDataSourceTablesQueryKey,
  getListDataSourcesQueryKey,
  useDisableDataSource,
  useEnableDataSource,
  useTestDataSourceConnection,
}

export function useDataSourcesListQuery(
  params: ListDataSourcesParams,
  sessionManager: SessionManager = defaultSessionManager,
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListDataSources(params, {
    query: {
      queryKey: withTenantQueryKey(getListDataSourcesQueryKey(params), tenantId),
      enabled: tenantId !== null,
      placeholderData: (previousData) => previousData,
    },
  })
}

export function useDataSourceQuery(dataSourceId: string | null) {
  const tenantId = useStore(defaultSessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const resolvedId = dataSourceId ?? ''
  return useGetDataSource(resolvedId, {
    query: {
      queryKey: withTenantQueryKey(getGetDataSourceQueryKey(resolvedId), tenantId),
      enabled: tenantId !== null && resolvedId !== '',
      retry: false,
    },
  })
}

export function useDataSourceTablesQuery(
  dataSourceId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const resolvedId = dataSourceId ?? ''
  return useInspectDataSourceTables(resolvedId, {
    query: {
      queryKey: withTenantQueryKey(getInspectDataSourceTablesQueryKey(resolvedId), tenantId),
      enabled: tenantId !== null && dataSourceId !== null && dataSourceId !== '',
      retry: false,
    },
  })
}

/** 含密码提交的创建数据源 Mutation：gcTime=0 且调用方须在 finally 中调用 reset()，避免凭据滞留缓存 */
export function useCreateDataSourceZeroCache() {
  return useCreateDataSource({
    mutation: {
      gcTime: 0,
    },
  })
}

/** 含密码提交的更新数据源 Mutation：gcTime=0 且调用方须在 finally 中调用 reset()，避免凭据滞留缓存 */
export function useUpdateDataSourceZeroCache() {
  return useUpdateDataSource({
    mutation: {
      gcTime: 0,
    },
  })
}

/** 含密码提交的预检连接 Mutation：gcTime=0 且调用方须在 finally 中调用 reset()，避免凭据滞留缓存 */
export function usePreviewDataSourceConnectionZeroCache() {
  return usePreviewDataSourceConnection({
    mutation: {
      gcTime: 0,
    },
  })
}
