/**
 * 画布实时在线协作者状态条与互斥节点软锁控制（P4-05 / #365）。
 *
 * 对接 getCanvasPresence / heartbeatCanvasPresence：
 * - 挂载时及每 30 秒发送 heartbeat 心跳（携带 base_version 与 focused_node_id），卸载时发送 leave；
 * - 展示当前在线协作者首字头像与脱敏姓名（区分本人与其他协作者）及自动过期提示；
 * - 针对当前选中节点展示软锁状态：他人锁定时显式警示且不可抢占，可编辑且未锁定时支持申请/释放软锁；
 * - 检测到服务端版本高于本地基线版本时展示温和提示条并提供「合并冲突」入口。
 */

import { Button, Chip, Spinner } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle,
  Clock,
  Eye,
  GitMerge,
  Lock,
  RefreshCw,
  ShieldAlert,
  Unlock,
  Users,
  Wifi,
  WifiOff,
} from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'

import {
  CanvasPresenceHeartbeatRequestAction,
  ErrorCode,
  type CanvasCollaboratorPresenceItem,
  type CanvasPresenceResponse,
} from '@/api/generated/model'
import {
  getGetCanvasPresenceQueryKey,
  useGetCanvasPresence,
  useHeartbeatCanvasPresence,
} from '@/api/generated/react-query/analysis/analysis'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatDateTime, formatNumber } from '@/lib/format'
import type { CrdtSessionState } from './crdt-collab-types'

const HEARTBEAT_INTERVAL_MS = 30_000

export interface CollabPresenceBarProps {
  canvasId: string
  serverVersion: number
  selectedNodeId: string | null
  canEdit: boolean
  onServerVersionChange?: (version: number) => void
  onOpenMergeModal?: () => void
  crdtState?: CrdtSessionState
  onCrdtReconnect?: () => void
  privateDraftIsolated?: boolean
  onJoinCollabWithPrivateDraft?: () => void
  onDiscardPrivateDraftAndJoin?: () => void
}

function getAvatarInitial(displayName: string): string {
  const trimmed = displayName.trim()
  if (!trimmed) {
    return '协'
  }
  return Array.from(trimmed)[0] ?? '协'
}

function resolveLockErrorMessage(error: unknown, action: 'acquire' | 'release'): string | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        return action === 'acquire'
          ? '该节点已被其他协作者锁定，暂不可抢占，已刷新最新协同状态。'
          : '软锁状态已变更，已刷新最新协同状态。'
      case ErrorCode.PERMISSION_DENIED:
        return '当前账号缺少该画布的编辑权限，无法操作节点软锁。'
      case ErrorCode.NOT_FOUND:
        return '目标画布不存在或已不可访问。'
      case ErrorCode.VALIDATION_FAILED:
        return '软锁请求参数无效，请重新选中节点后再试。'
      default:
        return action === 'acquire' ? '申请节点软锁失败，请稍后重试。' : '释放节点软锁失败，请稍后重试。'
    }
  }
  return '网络异常，未能更新节点软锁状态，请重试。'
}

function buildCollaboratorTitle(item: CanvasCollaboratorPresenceItem): string {
  const parts = [
    item.is_self ? `${item.display_name}（本人）` : item.display_name,
    `本地基线 v${formatNumber(item.base_version)}`,
  ]
  if (item.locked_node_id) {
    parts.push(`持有节点 ${item.locked_node_id} 软锁`)
  } else if (item.focused_node_id) {
    parts.push(`正在查看节点 ${item.focused_node_id}`)
  }
  if (item.expires_at) {
    parts.push(`过期时间：${formatDateTime(item.expires_at)}`)
  } else {
    parts.push('实时协同在线')
  }
  return parts.join(' · ')
}

export function CollabPresenceBar({
  canvasId,
  serverVersion,
  selectedNodeId,
  canEdit,
  onServerVersionChange,
  onOpenMergeModal,
  crdtState,
  onCrdtReconnect,
  privateDraftIsolated = false,
  onJoinCollabWithPrivateDraft,
  onDiscardPrivateDraftAndJoin,
}: CollabPresenceBarProps) {
  const queryClient = useQueryClient()
  const [lockError, setLockError] = useState<string | null>(null)
  const lastReportedServerVersionRef = useRef<number | null>(null)

  const latestContextRef = useRef({ serverVersion, selectedNodeId })
  useEffect(() => {
    latestContextRef.current = { serverVersion, selectedNodeId }
  }, [serverVersion, selectedNodeId])

  const presenceQuery = useGetCanvasPresence(canvasId, {
    query: {
      enabled: Boolean(canvasId),
      refetchInterval: HEARTBEAT_INTERVAL_MS,
    },
  })

  const heartbeatMutation = useHeartbeatCanvasPresence({
    mutation: {
      onSuccess: (response) => {
        if (response.status === 200) {
          queryClient.setQueryData(getGetCanvasPresenceQueryKey(canvasId), response)
        }
      },
    },
  })

  const lockMutation = useHeartbeatCanvasPresence({
    mutation: {
      onSuccess: (response) => {
        if (response.status === 200) {
          queryClient.setQueryData(getGetCanvasPresenceQueryKey(canvasId), response)
        }
      },
    },
  })

  const mutateHeartbeatRef = useRef(heartbeatMutation.mutate)
  useEffect(() => {
    mutateHeartbeatRef.current = heartbeatMutation.mutate
  }, [heartbeatMutation.mutate])

  useEffect(() => {
    if (!canvasId) {
      return
    }
    const sendHeartbeat = () => {
      mutateHeartbeatRef.current({
        canvasId,
        data: {
          action: CanvasPresenceHeartbeatRequestAction.heartbeat,
          base_version: latestContextRef.current.serverVersion,
          focused_node_id: latestContextRef.current.selectedNodeId,
        },
      })
    }

    sendHeartbeat()
    const intervalId = window.setInterval(sendHeartbeat, HEARTBEAT_INTERVAL_MS)

    return () => {
      window.clearInterval(intervalId)
      mutateHeartbeatRef.current({
        canvasId,
        data: {
          action: CanvasPresenceHeartbeatRequestAction.leave,
          base_version: latestContextRef.current.serverVersion,
          focused_node_id: latestContextRef.current.selectedNodeId,
        },
      })
    }
  }, [canvasId])

  const presence: CanvasPresenceResponse | null = presenceQuery.data?.status === 200 ? presenceQuery.data.data : null

  const remoteServerVersion = presence?.server_version ?? null
  useEffect(() => {
    if (remoteServerVersion === null || !onServerVersionChange) {
      return
    }
    if (lastReportedServerVersionRef.current !== remoteServerVersion) {
      lastReportedServerVersionRef.current = remoteServerVersion
      onServerVersionChange(remoteServerVersion)
    }
  }, [onServerVersionChange, remoteServerVersion])

  const collaborators = useMemo(() => {
    const raw = presence?.items ?? []
    const byEmployee = new Map<
      string,
      CanvasCollaboratorPresenceItem & { tokenVar?: string; liveDraggingNodeId?: string | null }
    >()
    for (const item of raw) {
      byEmployee.set(item.employee_id, item)
    }
    if (crdtState?.status === 'connected') {
      for (const peer of crdtState.peers) {
        const existing = byEmployee.get(peer.employeeId)
        if (existing) {
          byEmployee.set(peer.employeeId, {
            ...existing,
            is_self: existing.is_self || peer.isSelf,
            tokenVar: peer.tokenVar,
            liveDraggingNodeId: peer.draggingNodeId,
          })
        } else {
          byEmployee.set(peer.employeeId, {
            employee_id: peer.employeeId,
            display_name: peer.displayName,
            base_version: crdtState.baseVersion ?? serverVersion,
            focused_node_id: peer.selectedNodeId,
            locked_node_id: null,
            last_seen_at: '',
            expires_at: '',
            is_self: peer.isSelf,
            tokenVar: peer.tokenVar,
            liveDraggingNodeId: peer.draggingNodeId,
          })
        }
      }
    }
    return [...byEmployee.values()].sort((a, b) => {
      if (a.is_self !== b.is_self) {
        return a.is_self ? -1 : 1
      }
      return a.display_name.localeCompare(b.display_name, 'zh-CN')
    })
  }, [presence?.items, crdtState, serverVersion])

  const otherLockOwner = useMemo(() => {
    if (!selectedNodeId) {
      return null
    }
    return collaborators.find((item) => !item.is_self && item.locked_node_id === selectedNodeId) ?? null
  }, [collaborators, selectedNodeId])

  const selfHoldsSelectedLock = useMemo(() => {
    if (!selectedNodeId) {
      return false
    }
    return collaborators.some((item) => item.is_self && item.locked_node_id === selectedNodeId)
  }, [collaborators, selectedNodeId])

  const effectiveRemoteVersion = Math.max(
    presence?.server_version ?? serverVersion,
    crdtState?.baselineConflictVersion ?? serverVersion,
  )
  const hasVersionDrift = effectiveRemoteVersion > serverVersion
  const effectiveCanEdit = canEdit && (crdtState ? crdtState.status !== 'revoked' && crdtState.canEdit : true)

  const handleToggleNodeLock = async (action: 'acquire' | 'release') => {
    if (!selectedNodeId || lockMutation.isPending) {
      return
    }
    setLockError(null)
    try {
      await lockMutation.mutateAsync({
        canvasId,
        data: {
          action:
            action === 'acquire'
              ? CanvasPresenceHeartbeatRequestAction.acquire_lock
              : CanvasPresenceHeartbeatRequestAction.release_lock,
          base_version: serverVersion,
          focused_node_id: selectedNodeId,
          lock_node_id: selectedNodeId,
        },
      })
    } catch (error: unknown) {
      const msg = resolveLockErrorMessage(error, action)
      if (msg) {
        setLockError(msg)
      }
      if (error instanceof ApiError && error.code === ErrorCode.OBJECT_VERSION_CONFLICT) {
        void queryClient.invalidateQueries({ queryKey: getGetCanvasPresenceQueryKey(canvasId) })
      }
    }
  }

  return (
    <section
      aria-label="画布协同在线状态与节点软锁"
      data-testid="collab-presence-bar"
      className="flex flex-col gap-(--ui-gap) border-b border-separator bg-surface px-(--ui-inset) py-(--ui-gap) text-xs"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        {/* 左侧：实时协同状态、在线协作者列表与自动过期说明 */}
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <span className="inline-flex shrink-0 items-center gap-1.5 font-medium text-foreground">
            <Users className="size-3.5 text-accent" aria-hidden="true" />
            <span className="tabular-nums">在线协作者（{formatNumber(collaborators.length)}）</span>
          </span>

          {privateDraftIsolated ? (
            <Chip size="sm" variant="soft" color="warning" data-testid="collab-crdt-status">
              <Lock className="size-3 shrink-0" aria-hidden="true" />
              <Chip.Label>个人草稿隔离（未共享）</Chip.Label>
            </Chip>
          ) : crdtState && crdtState.status !== 'idle' ? (
            <div className="inline-flex shrink-0 items-center gap-1.5" data-testid="collab-crdt-status-area">
              {crdtState.status === 'connected' ? (
                <Chip
                  size="sm"
                  variant="soft"
                  color={crdtState.canEdit ? 'success' : 'default'}
                  data-testid="collab-crdt-status"
                >
                  {crdtState.canEdit ? (
                    <Wifi className="size-3 shrink-0" aria-hidden="true" />
                  ) : (
                    <Eye className="size-3 shrink-0" aria-hidden="true" />
                  )}
                  <Chip.Label>{crdtState.canEdit ? '实时协同已连接' : '只读实时视图'}</Chip.Label>
                </Chip>
              ) : crdtState.status === 'connecting' ? (
                <Chip size="sm" variant="soft" data-testid="collab-crdt-status">
                  <Spinner size="sm" />
                  <Chip.Label>正在连接实时协同…</Chip.Label>
                </Chip>
              ) : crdtState.status === 'reconnecting' ? (
                <>
                  <Chip size="sm" variant="soft" color="warning" data-testid="collab-crdt-status">
                    <WifiOff className="size-3 shrink-0" aria-hidden="true" />
                    <Chip.Label>
                      {crdtState.pendingOfflineEdits ? '离线暂存 · 重连后自动合并' : '协同重连中…'}
                    </Chip.Label>
                  </Chip>
                  {onCrdtReconnect ? (
                    <Button
                      size="sm"
                      variant="ghost"
                      className="px-1.5 text-[11px]"
                      data-testid="collab-crdt-reconnect-btn"
                      onPress={onCrdtReconnect}
                    >
                      <RefreshCw className="size-3" aria-hidden="true" />
                      立即重连
                    </Button>
                  ) : null}
                </>
              ) : crdtState.status === 'revoked' ? (
                <Chip size="sm" variant="soft" color="danger" data-testid="collab-crdt-status">
                  <ShieldAlert className="size-3 shrink-0" aria-hidden="true" />
                  <Chip.Label>协同权限已撤销</Chip.Label>
                </Chip>
              ) : null}
            </div>
          ) : null}

          {presenceQuery.isLoading && !presence && collaborators.length === 0 ? (
            <span className="inline-flex items-center gap-1.5 text-muted">
              <Spinner size="sm" />
              <span>正在同步在线状态…</span>
            </span>
          ) : collaborators.length === 0 ? (
            <span className="text-muted">暂无其他在线成员</span>
          ) : (
            <ul className="flex flex-wrap items-center gap-1.5" data-testid="collab-presence-list">
              {collaborators.map((item) => {
                const initial = getAvatarInitial(item.display_name)
                const title = buildCollaboratorTitle(item)
                return (
                  <li
                    key={item.employee_id}
                    title={title}
                    data-testid={item.is_self ? 'collab-member-self' : `collab-member-${item.employee_id}`}
                    className={`inline-flex items-center gap-(--ui-gap) rounded-(--ui-radius) border px-1.5 py-0.5 ${
                      item.is_self
                        ? 'border-accent-border bg-accent-soft text-accent-soft-foreground'
                        : 'border-separator bg-surface-secondary text-foreground'
                    }`}
                  >
                    <span
                      aria-hidden="true"
                      style={!item.is_self && item.tokenVar ? { boxShadow: `0 0 0 2px ${item.tokenVar}` } : undefined}
                      className={`inline-flex size-(--ui-presence) shrink-0 items-center justify-center rounded-full text-[11px] font-semibold ${
                        item.is_self ? 'bg-accent text-accent-foreground' : 'bg-surface-tertiary text-foreground'
                      }`}
                    >
                      {initial}
                    </span>
                    <span className="max-w-28 truncate font-medium">
                      {item.is_self ? `${item.display_name}（本人）` : item.display_name}
                    </span>
                    {item.locked_node_id ? (
                      <Lock className="size-3 shrink-0 text-warning-soft-foreground" aria-hidden="true" />
                    ) : null}
                  </li>
                )
              })}
            </ul>
          )}

          {presence ? (
            <span
              className="inline-flex items-center gap-1 text-[11px] text-muted tabular-nums"
              data-testid="collab-ttl-hint"
            >
              <Clock className="size-3 shrink-0" aria-hidden="true" />
              <span>在线与软锁约 {formatNumber(presence.ttl_seconds)} 秒无心跳自动过期</span>
            </span>
          ) : null}
        </div>

        {/* 右侧：当前选中节点的软锁状态与操作 */}
        {selectedNodeId ? (
          <div className="flex flex-wrap items-center gap-2" data-testid="collab-selected-node-lock-area">
            {otherLockOwner ? (
              <div
                role="status"
                data-testid="collab-node-locked-by-other"
                className="inline-flex items-center gap-1.5 rounded-md border border-warning-border bg-warning-soft px-2.5 py-1 font-medium text-warning-soft-foreground"
              >
                <Lock className="size-3.5 shrink-0" aria-hidden="true" />
                <span>由 {otherLockOwner.display_name} 锁定中</span>
              </div>
            ) : effectiveCanEdit ? (
              selfHoldsSelectedLock ? (
                <>
                  <Chip size="sm" variant="soft" color="accent" data-testid="collab-self-lock-chip">
                    <Lock className="size-3" aria-hidden="true" />
                    <Chip.Label>本人已锁定节点</Chip.Label>
                  </Chip>
                  <Button
                    size="sm"
                    variant="outline"
                    isPending={lockMutation.isPending}
                    isDisabled={lockMutation.isPending}
                    data-testid="collab-release-lock-btn"
                    onPress={() => {
                      void handleToggleNodeLock('release')
                    }}
                  >
                    <Unlock className="size-3.5" aria-hidden="true" />
                    释放软锁
                  </Button>
                </>
              ) : (
                <Button
                  size="sm"
                  variant="secondary"
                  isPending={lockMutation.isPending}
                  isDisabled={lockMutation.isPending}
                  data-testid="collab-acquire-lock-btn"
                  onPress={() => {
                    void handleToggleNodeLock('acquire')
                  }}
                >
                  <Lock className="size-3.5" aria-hidden="true" />
                  锁定节点
                </Button>
              )
            ) : (
              <Chip size="sm" variant="soft">
                只读模式
              </Chip>
            )}
          </div>
        ) : null}
      </div>

      {/* 个人私有草稿隐私隔离警示：未经用户明确选择绝不将个人草稿自动广播或覆盖共享实时版本 */}
      {privateDraftIsolated ? (
        <div
          role="status"
          data-testid="collab-private-draft-isolation-banner"
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-warning-border bg-warning-soft px-3 py-1.5 text-xs text-warning-soft-foreground"
        >
          <div className="flex min-w-0 items-center gap-1.5">
            <Lock className="size-3.5 shrink-0" aria-hidden="true" />
            <span>当前已恢复您的个人草稿，实时多人协同已自动暂停，避免未经确认共享给其他成员或覆盖共享草稿。</span>
          </div>
          <div className="flex shrink-0 flex-wrap items-center gap-1.5">
            {onJoinCollabWithPrivateDraft ? (
              <Button
                size="sm"
                variant="primary"
                data-testid="collab-join-with-private-draft-btn"
                onPress={onJoinCollabWithPrivateDraft}
              >
                <Wifi className="size-3.5" aria-hidden="true" />
                共享此草稿并加入协同
              </Button>
            ) : null}
            {onDiscardPrivateDraftAndJoin ? (
              <Button
                size="sm"
                variant="outline"
                data-testid="collab-discard-private-draft-btn"
                onPress={onDiscardPrivateDraftAndJoin}
              >
                丢弃个人草稿并加入协同
              </Button>
            ) : null}
          </div>
        </div>
      ) : null}

      {/* 实时协同权限被撤销警示 */}
      {crdtState?.status === 'revoked' && crdtState.revokedReason ? (
        <div
          role="alert"
          data-testid="collab-crdt-revoked-alert"
          className="flex items-center gap-1.5 rounded-md border border-danger-border bg-danger-soft px-2.5 py-1.5 text-xs text-danger-soft-foreground"
        >
          <ShieldAlert className="size-3.5 shrink-0" aria-hidden="true" />
          <span>{crdtState.revokedReason}</span>
        </div>
      ) : null}

      {/* 实时协同非阻塞提示（如权限降级为只读或离线修改已无冲突合并） */}
      {crdtState?.notice && crdtState.status !== 'revoked' && !hasVersionDrift ? (
        <div
          role="status"
          data-testid="collab-crdt-notice"
          className="flex items-center gap-1.5 rounded-md border border-separator bg-surface-secondary/70 px-2.5 py-1 text-xs text-foreground"
        >
          <Wifi className="size-3.5 shrink-0 text-accent" aria-hidden="true" />
          <span>{crdtState.notice}</span>
        </div>
      ) : null}

      {/* 节点软锁冲突或错误提示 */}
      {lockError ? (
        <div
          role="alert"
          data-testid="collab-lock-error"
          className="flex items-center gap-1.5 rounded-md border border-danger-border bg-danger-soft px-2.5 py-1.5 text-xs text-danger-soft-foreground"
        >
          <AlertTriangle className="size-3.5 shrink-0" aria-hidden="true" />
          <span>{lockError}</span>
        </div>
      ) : null}

      {/* 服务端版本领先于本地基线时的温和提示条 */}
      {hasVersionDrift ? (
        <div
          role="status"
          data-testid="collab-version-drift-banner"
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-warning-border bg-warning-soft px-3 py-1.5 text-xs text-warning-soft-foreground"
        >
          <div className="flex min-w-0 items-center gap-1.5">
            <AlertTriangle className="size-3.5 shrink-0" aria-hidden="true" />
            <span className="tabular-nums">
              服务端已更新至 v{formatNumber(effectiveRemoteVersion)}（当前本地基于 v{formatNumber(serverVersion)}
              ），建议先合并三方差异后再保存。
            </span>
          </div>
          {onOpenMergeModal ? (
            <Button
              size="sm"
              variant="primary"
              data-testid="collab-open-merge-btn"
              onPress={() => {
                onOpenMergeModal()
              }}
            >
              <GitMerge className="size-3.5" aria-hidden="true" />
              合并冲突
            </Button>
          ) : null}
        </div>
      ) : null}
    </section>
  )
}
