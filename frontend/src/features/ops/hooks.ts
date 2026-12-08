import { useStore } from 'zustand'

import { SessionType } from '@/api/generated/model'
import { getGetPlatformOpsHealthQueryKey, useGetPlatformOpsHealth } from '@/api/generated/react-query/ops/ops'
import { hasPermission } from '@/components/common/Can'
import { PLATFORM_OPS_PERMISSIONS } from '@/features/ops/constants'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export { getGetPlatformOpsHealthQueryKey, useGetPlatformOpsHealth }

export function getPlatformScopedOpsHealthQueryKey() {
  return withTenantQueryKey(getGetPlatformOpsHealthQueryKey(), 'platform')
}

export function usePlatformOpsHealthQuery(sessionManager: SessionManager = defaultSessionManager) {
  const sessionType = useStore(sessionManager.store, (state) => state.session?.session_type ?? null)
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canReadOps = hasPermission(permissions, PLATFORM_OPS_PERMISSIONS.read)
  const isEnabled = sessionType === SessionType.platform && canReadOps

  return useGetPlatformOpsHealth({
    query: {
      queryKey: getPlatformScopedOpsHealthQueryKey(),
      enabled: isEnabled,
    },
  })
}
