import { useMutation } from '@tanstack/react-query'
import { useStore } from 'zustand'

import type { ListPlatformApprovalsParams, ListTenantApprovalsParams } from '@/api/generated/model'
import {
  getGetPlatformApprovalQueryKey,
  getGetTenantApprovalQueryKey,
  getListPlatformApprovalsQueryKey,
  getListTenantApprovalsQueryKey,
  useApprovePlatformApproval,
  useApproveTenantApproval,
  useCancelPlatformApproval,
  useCancelTenantApproval,
  useCreatePlatformApproval,
  useCreateTenantApproval,
  useGetPlatformApproval,
  useGetTenantApproval,
  useListPlatformApprovals,
  useListTenantApprovals,
  useRejectPlatformApproval,
  useRejectTenantApproval,
} from '@/api/generated/react-query/approvals/approvals'
import { downloadEmployeeExport } from '@/api/generated/react-query/users/users'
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

export function usePlatformApprovalsListQuery(params: ListPlatformApprovalsParams, options?: { enabled?: boolean }) {
  return useListPlatformApprovals(params, {
    query: {
      enabled: options?.enabled ?? true,
    },
  })
}

export function usePlatformApprovalDetailQuery(approvalId: string | null, options?: { enabled?: boolean }) {
  const resolvedId = approvalId ?? ''
  return useGetPlatformApproval(resolvedId, {
    query: {
      enabled: (options?.enabled ?? true) && approvalId !== null,
      retry: false,
    },
  })
}

export function useTenantApprovalsListQuery(
  params: ListTenantApprovalsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListTenantApprovals(params, {
    query: {
      queryKey: withTenantQueryKey(getListTenantApprovalsQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useTenantApprovalDetailQuery(
  approvalId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const resolvedId = approvalId ?? ''
  return useGetTenantApproval(resolvedId, {
    query: {
      queryKey: withTenantQueryKey(getGetTenantApprovalQueryKey(resolvedId), tenantId),
      enabled: (options?.enabled ?? true) && approvalId !== null && tenantId !== null,
      retry: false,
    },
  })
}

export function useDownloadArchiveExportMutation() {
  return useMutation({
    mutationKey: ['downloadArchiveExport'] as const,
    mutationFn: async (exportId: string): Promise<{ blob: Blob; fileName: string }> => {
      const response = await downloadEmployeeExport(exportId)
      if (response.status !== 200) {
        throw new Error('下载全量导出文件失败')
      }
      const parsedName = parseFileNameFromContentDisposition(response.headers.get('content-disposition'))
      return {
        blob: response.data,
        fileName: parsedName?.trim() || `tenant_archive_${exportId}.xlsx`,
      }
    },
  })
}

export {
  getGetPlatformApprovalQueryKey,
  getGetTenantApprovalQueryKey,
  getListPlatformApprovalsQueryKey,
  getListTenantApprovalsQueryKey,
  useApprovePlatformApproval,
  useApproveTenantApproval,
  useCancelPlatformApproval,
  useCancelTenantApproval,
  useCreatePlatformApproval,
  useCreateTenantApproval,
  useRejectPlatformApproval,
  useRejectTenantApproval,
}
