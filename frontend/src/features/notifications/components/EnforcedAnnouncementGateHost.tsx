import { useQueryClient } from '@tanstack/react-query'
import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useStore } from 'zustand'

import {
  AnnouncementChangeType,
  SessionType,
  type AnnouncementSource,
  type CurrentSessionResponse,
  type MyAnnouncementItem,
} from '@/api/generated/model'
import { getListMyTenantsQueryKey } from '@/api/generated/react-query/session/session'
import { getListMySupportAccessGrantsQueryKey } from '@/api/generated/react-query/support/support'
import { UrgentOverlayLoadingFallback } from '@/features/notifications/components/UrgentOverlayLoadingFallback'
import { getListPendingAnnouncementsQueryKey, usePendingAnnouncementsQuery } from '@/features/notifications/hooks'
import type { SessionManager } from '@/lib/session-manager'
import { useSseEvent, useSseResync } from '@/lib/sse'

export interface EnforcedAnnouncementGateHostProps {
  readonly session: CurrentSessionResponse
  readonly sessionManager: SessionManager
  readonly onGateCleared?: () => void
}

function annKey(source: AnnouncementSource, versionId: string): string {
  return `${source}:${versionId}`
}

const EMPTY_STRING_SET: ReadonlySet<string> = new Set()

const LazyUrgentOverlay = lazy(() =>
  import('@/features/notifications/components/UrgentOverlay').then((mod) => ({
    default: mod.UrgentOverlay,
  })),
)

export function EnforcedAnnouncementGateHost({
  session: initialSession,
  sessionManager,
  onGateCleared,
}: EnforcedAnnouncementGateHostProps) {
  const queryClient = useQueryClient()
  const liveSession = useStore(sessionManager.store, (state) => state.session) ?? initialSession
  const announcementAckTriggerCount = useStore(sessionManager.store, (state) => state.announcementAckTriggerCount)

  const isEligibleTenantSession =
    liveSession.session_type === SessionType.tenant &&
    liveSession.tenant?.tenant_id != null &&
    liveSession.support == null &&
    !liveSession.password_change_required

  const [removedUrgentAnnState, setRemovedUrgentAnnState] = useState<{
    readonly trigger: number
    readonly keys: ReadonlySet<string>
  }>(() => ({ trigger: 0, keys: EMPTY_STRING_SET }))

  const removedUrgentAnnKeys =
    removedUrgentAnnState.trigger === announcementAckTriggerCount ? removedUrgentAnnState.keys : EMPTY_STRING_SET

  const addRemovedUrgentAnnKey = useCallback(
    (key: string) => {
      setRemovedUrgentAnnState((prev) => {
        const base = prev.trigger === announcementAckTriggerCount ? prev.keys : EMPTY_STRING_SET
        const next = new Set(base)
        next.add(key)
        return { trigger: announcementAckTriggerCount, keys: next }
      })
    },
    [announcementAckTriggerCount],
  )

  const deleteRemovedUrgentAnnKey = useCallback(
    (key: string) => {
      setRemovedUrgentAnnState((prev) => {
        if (prev.trigger !== announcementAckTriggerCount || !prev.keys.has(key)) {
          return prev
        }
        const next = new Set(prev.keys)
        next.delete(key)
        return { trigger: announcementAckTriggerCount, keys: next }
      })
    },
    [announcementAckTriggerCount],
  )

  const pendingAnnouncementsQuery = usePendingAnnouncementsQuery(sessionManager, {
    enabled: isEligibleTenantSession,
  })
  const pendingData = pendingAnnouncementsQuery.data?.status === 200 ? pendingAnnouncementsQuery.data.data : null

  const enforcedAnnouncements = useMemo<readonly MyAnnouncementItem[]>(() => {
    if (!pendingData) {
      return []
    }
    return pendingData.urgent_pending.filter(
      (item) => item.enforced && !removedUrgentAnnKeys.has(annKey(item.source, item.version_id)),
    )
  }, [pendingData, removedUrgentAnnKeys])

  const hasEnforcedUrgent = enforcedAnnouncements.length > 0
  const onGateClearedRef = useRef(onGateCleared)
  useEffect(() => {
    onGateClearedRef.current = onGateCleared
  }, [onGateCleared])

  const notifyGateCleared = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: getListMyTenantsQueryKey() })
    void queryClient.invalidateQueries({ queryKey: getListMySupportAccessGrantsQueryKey() })
    onGateClearedRef.current?.()
  }, [queryClient])

  const wasBlockedRef = useRef<boolean>(false)
  useEffect(() => {
    if (!isEligibleTenantSession) {
      wasBlockedRef.current = false
      return
    }
    if (pendingAnnouncementsQuery.isSuccess && pendingAnnouncementsQuery.data.status === 200) {
      const storeState = sessionManager.store.getState()
      const prevBlocked = wasBlockedRef.current || storeState.announcementAckBlocked
      wasBlockedRef.current = hasEnforcedUrgent
      if (storeState.announcementAckBlocked !== hasEnforcedUrgent) {
        storeState.setAnnouncementAckBlocked(hasEnforcedUrgent)
      }
      if (prevBlocked && !hasEnforcedUrgent) {
        notifyGateCleared()
      }
    }
  }, [
    hasEnforcedUrgent,
    isEligibleTenantSession,
    notifyGateCleared,
    pendingAnnouncementsQuery.data,
    pendingAnnouncementsQuery.isSuccess,
    sessionManager,
  ])

  const syncEnforcedGate = useCallback(async () => {
    const startState = sessionManager.store.getState()
    const startSession = startState.session
    const originEpoch = startState.sessionVersion
    const originTenantId = startSession?.tenant?.tenant_id ?? null
    if (
      !isEligibleTenantSession ||
      startSession?.session_type !== SessionType.tenant ||
      originTenantId === null ||
      startSession.support != null
    ) {
      return
    }
    const result = await pendingAnnouncementsQuery.refetch()
    const afterState = sessionManager.store.getState()
    if (
      afterState.sessionVersion !== originEpoch ||
      afterState.session?.session_type !== SessionType.tenant ||
      afterState.session.tenant?.tenant_id !== originTenantId ||
      afterState.session.support != null ||
      result.data?.status !== 200
    ) {
      return
    }
    const stillEnforced = result.data.data.urgent_pending.some((item) => item.enforced)
    const prevBlocked = afterState.announcementAckBlocked
    afterState.setAnnouncementAckBlocked(stillEnforced)
    if (!stillEnforced && prevBlocked) {
      notifyGateCleared()
    }
  }, [isEligibleTenantSession, notifyGateCleared, pendingAnnouncementsQuery, sessionManager])

  useEffect(() => {
    if (!isEligibleTenantSession) {
      return
    }
    return sessionManager.subscribeAnnouncementAckRequired(() => {
      void queryClient.invalidateQueries({ queryKey: getListPendingAnnouncementsQueryKey() })
    })
  }, [isEligibleTenantSession, queryClient, sessionManager])

  useSseEvent(
    'announcement.changed',
    (event) => {
      if (!isEligibleTenantSession) {
        return
      }
      if (
        event.data.change === AnnouncementChangeType.published ||
        event.data.change === AnnouncementChangeType.reminded
      ) {
        deleteRemovedUrgentAnnKey(annKey(event.data.source, event.data.version_id))
      }
      void syncEnforcedGate()
    },
    { client: sessionManager.sseClient },
  )

  useSseEvent(
    'announcement.acknowledged',
    (event) => {
      if (!isEligibleTenantSession) {
        return
      }
      addRemovedUrgentAnnKey(annKey(event.data.source, event.data.version_id))
      void syncEnforcedGate()
    },
    { client: sessionManager.sseClient },
  )

  useSseResync(
    () => {
      if (isEligibleTenantSession) {
        void syncEnforcedGate()
      }
    },
    { client: sessionManager.sseClient },
  )

  const handleUrgentResolved = useCallback(
    (source: AnnouncementSource, versionId: string) => {
      addRemovedUrgentAnnKey(annKey(source, versionId))
      void syncEnforcedGate()
    },
    [addRemovedUrgentAnnKey, syncEnforcedGate],
  )

  const handleNotificationNoop = useCallback(() => {}, [])

  if (!isEligibleTenantSession || enforcedAnnouncements.length === 0) {
    return null
  }

  return (
    <Suspense fallback={<UrgentOverlayLoadingFallback />}>
      <LazyUrgentOverlay
        workspace="tenant"
        announcements={enforcedAnnouncements}
        notifications={[]}
        serverNow={pendingData?.server_now ?? null}
        sessionManager={sessionManager}
        overlayGeneration={announcementAckTriggerCount}
        onAnnouncementAcknowledged={handleUrgentResolved}
        onAnnouncementStateGone={handleUrgentResolved}
        onNotificationAcknowledged={handleNotificationNoop}
      />
    </Suspense>
  )
}
