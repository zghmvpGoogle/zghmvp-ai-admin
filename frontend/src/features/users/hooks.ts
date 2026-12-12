import { useMutation } from '@tanstack/react-query'
import { useStore } from 'zustand'

import type { ListEmployeesParams } from '@/api/generated/model'
import { getGetDepartmentTreeQueryKey, useGetDepartmentTree } from '@/api/generated/react-query/org/org'
import {
  downloadEmployeeExport,
  getEmployeeExport,
  getGetEmployeeQueryKey,
  getListEmployeeFilterOptionsQueryKey,
  getListEmployeesQueryKey,
  useCreateEmployee,
  useCreateEmployeeExport,
  useDisableEmployee,
  useEnableEmployee,
  useGetEmployee,
  useListEmployeeFilterOptions,
  useListEmployees,
  usePreviewEmployeeTransfer,
  useTransferEmployee,
  useUpdateEmployee,
} from '@/api/generated/react-query/users/users'
import { hasPermission } from '@/components/common/Can'
import type { ExportDownloadPayload } from '@/components/common/ExportDialog'
import { ORG_PERMISSIONS } from '@/features/org/constants'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

function parseFileNameFromContentDisposition(headerValue: string | null): string | null {
  if (!headerValue) {
    return null
  }
  const utf8Match = /filename\*=UTF-8''([^;]+)/i.exec(headerValue)
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1].trim())
    } catch {
      return utf8Match[1].trim()
    }
  }
  const plainMatch = /filename="?([^";]+)"?/i.exec(headerValue)
  return plainMatch?.[1]?.trim() ?? null
}

export function useEmployeesListQuery(
  params: ListEmployeesParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean; retry?: false },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListEmployees(params, {
    query: {
      queryKey: withTenantQueryKey(getListEmployeesQueryKey(params), tenantId),
      ...(options?.retry === false && { retry: false }),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useEmployeeFilterOptionsQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListEmployeeFilterOptions({
    query: {
      queryKey: withTenantQueryKey(getListEmployeeFilterOptionsQueryKey(), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useEmployeeDetailQuery(
  employeeId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const resolvedId = employeeId ?? ''
  return useGetEmployee(resolvedId, {
    query: {
      queryKey: withTenantQueryKey(getGetEmployeeQueryKey(resolvedId), tenantId),
      enabled: (options?.enabled ?? true) && employeeId !== null && tenantId !== null,
      retry: false,
    },
  })
}

export function useUsersDepartmentTreeQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canReadOrg = hasPermission(permissions, ORG_PERMISSIONS.read)

  return useGetDepartmentTree({
    query: {
      queryKey: withTenantQueryKey(getGetDepartmentTreeQueryKey(), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && canReadOrg,
    },
  })
}

export function usePollEmployeeExportMutation() {
  return useMutation({
    mutationKey: ['pollEmployeeExport'] as const,
    mutationFn: async (exportId: string) => {
      const response = await getEmployeeExport(exportId)
      if (response.status !== 200) {
        throw new Error('查询导出任务状态失败')
      }
      return response.data
    },
  })
}

export function useDownloadEmployeeExportFileMutation() {
  return useMutation({
    mutationKey: ['downloadEmployeeExportFile'] as const,
    mutationFn: async (exportId: string): Promise<ExportDownloadPayload> => {
      const response = await downloadEmployeeExport(exportId)
      if (response.status !== 200) {
        throw new Error('下载导出文件失败')
      }
      const headerName = parseFileNameFromContentDisposition(response.headers.get('content-disposition'))
      return {
        blob: response.data,
        fileName: headerName,
      }
    },
  })
}

export {
  getGetEmployeeQueryKey,
  getListEmployeeFilterOptionsQueryKey,
  getListEmployeesQueryKey,
  useCreateEmployee,
  useCreateEmployeeExport,
  useDisableEmployee,
  useEnableEmployee,
  usePreviewEmployeeTransfer,
  useTransferEmployee,
  useUpdateEmployee,
}
