import { Alert, Button, Modal, Spinner } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import { AlertTriangle, Clock, ExternalLink, LogOut, ShieldAlert } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import { AnnouncementSource, ErrorCode, type MyAnnouncementItem, type NotificationItem } from '@/api/generated/model'
import { recordMyAnnouncementView } from '@/api/generated/react-query/announcements/announcements'
import { ProChip } from '@/components/common/ProChip'
import { RichTextView } from '@/components/common/rich-text/RichTextView'
import { ANNOUNCEMENT_SOURCE_LABELS, type NotificationsWorkspace } from '@/features/notifications/constants'
import {
  fetchMyAnnouncementAssetBlob,
  useAcknowledgeAnnouncementMutation,
  useAcknowledgeNotificationMutation,
  useMyAnnouncementDetailQuery,
} from '@/features/notifications/hooks'
import { resolveNotificationLinkHref } from '@/features/notifications/link-targets'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatDateTime } from '@/lib/format'
import type { SessionManager } from '@/lib/session-manager'

export interface UrgentOverlayProps {
  readonly workspace: NotificationsWorkspace
  readonly announcements: readonly MyAnnouncementItem[]
  readonly notifications: readonly NotificationItem[]
  readonly serverNow: string | null
  readonly sessionManager: SessionManager
  readonly overlayGeneration: number
  readonly onAnnouncementAcknowledged: (source: AnnouncementSource, versionId: string) => void
  readonly onAnnouncementStateGone: (source: AnnouncementSource, versionId: string) => void
  readonly onNotificationAcknowledged: (notificationId: string) => void
}

type UrgentQueueItem =
  | { readonly kind: 'announcement'; readonly key: string; readonly item: MyAnnouncementItem }
  | { readonly kind: 'notification'; readonly key: string; readonly item: NotificationItem }

interface CountdownCalibration {
  readonly itemKey: string
  readonly ackAvailableAtMs: number
  readonly clockOffsetMs: number
  readonly viewRecorded: boolean
}

function parseTimestampMs(raw: string | null | undefined): number | null {
  if (!raw) {
    return null
  }
  const parsed = Date.parse(raw)
  return Number.isFinite(parsed) ? parsed : null
}

interface UrgentAnnouncementBodyProps {
  readonly item: MyAnnouncementItem
  readonly serverNow: string | null
  readonly sessionManager: SessionManager
  readonly queueIndex: number
  readonly queueTotal: number
  readonly onAcknowledged: (source: AnnouncementSource, versionId: string) => void
  readonly onStateGone: (source: AnnouncementSource, versionId: string) => void
}

function UrgentAnnouncementBody({
  item,
  serverNow,
  sessionManager,
  queueIndex,
  queueTotal,
  onAcknowledged,
  onStateGone,
}: UrgentAnnouncementBodyProps) {
  const itemKey = `${item.source}:${item.version_id}`
  const [calibration, setCalibration] = useState<CountdownCalibration | null>(() => {
    const ackMs = parseTimestampMs(item.ack_available_at)
    const serverMs = parseTimestampMs(serverNow)
    if (ackMs !== null && serverMs !== null && item.first_viewed_at) {
      return {
        itemKey,
        ackAvailableAtMs: ackMs,
        clockOffsetMs: serverMs - Date.now(),
        viewRecorded: true,
      }
    }
    return null
  })
  const [nowMs, setNowMs] = useState<number>(() => Date.now())
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [viewError, setViewError] = useState<string | null>(null)
  const [viewRetryCount, setViewRetryCount] = useState(0)
  const [isLoggingOut, setIsLoggingOut] = useState(false)

  const detailQuery = useMyAnnouncementDetailQuery(item.source, item.version_id, sessionManager)
  const ackMutation = useAcknowledgeAnnouncementMutation()
  const onStateGoneRef = useRef(onStateGone)
  useEffect(() => {
    onStateGoneRef.current = onStateGone
  }, [onStateGone])

  // 每次切换到新的待确认公告时记录首次查看，以服务端时间校准倒计时（兼容 React StrictMode 双挂载）
  useEffect(() => {
    const controller = new AbortController()
    let active = true

    void recordMyAnnouncementView(item.source, item.version_id, { signal: controller.signal })
      .then((res) => {
        if (!active || res.status !== 200) {
          return
        }
        const serverMs = parseTimestampMs(res.data.server_now) ?? Date.now()
        const ackMs =
          parseTimestampMs(res.data.ack_available_at) ?? serverMs + Math.max(0, item.min_read_seconds) * 1000
        setCalibration({
          itemKey,
          ackAvailableAtMs: ackMs,
          clockOffsetMs: serverMs - Date.now(),
          viewRecorded: true,
        })
        setNowMs(Date.now())
        setViewError(null)
      })
      .catch((error: unknown) => {
        if (!active || controller.signal.aborted || isGloballyHandledClientError(error)) {
          return
        }
        if (
          error instanceof ApiError &&
          (error.code === ErrorCode.NOT_FOUND || error.code === ErrorCode.ANNOUNCEMENT_STATE_CONFLICT)
        ) {
          onStateGoneRef.current(item.source, item.version_id)
          return
        }
        setViewError('记录阅读状态失败，请点击重试后完成确认')
      })

    return () => {
      active = false
      controller.abort()
    }
  }, [item.min_read_seconds, item.source, item.version_id, itemKey, viewRetryCount])

  const activeCalibration = calibration?.itemKey === itemKey ? calibration : null
  const remainingSeconds = useMemo(() => {
    if (activeCalibration === null) {
      return Math.max(0, item.min_read_seconds)
    }
    const calibratedNowMs = nowMs + activeCalibration.clockOffsetMs
    const diffMs = activeCalibration.ackAvailableAtMs - calibratedNowMs
    return diffMs > 0 ? Math.ceil(diffMs / 1000) : 0
  }, [activeCalibration, item.min_read_seconds, nowMs])

  useEffect(() => {
    if (activeCalibration === null || remainingSeconds <= 0) {
      return
    }
    const timer = globalThis.setInterval(() => {
      setNowMs(Date.now())
    }, 200)
    return () => {
      globalThis.clearInterval(timer)
    }
  }, [activeCalibration, remainingSeconds])

  const fetchAsset = useCallback(
    (fileId: string, signal?: AbortSignal) =>
      fetchMyAnnouncementAssetBlob(item.source, item.version_id, fileId, signal),
    [item.source, item.version_id],
  )

  const detail = detailQuery.data?.status === 200 ? detailQuery.data.data : null
  const canConfirm =
    activeCalibration !== null && activeCalibration.viewRecorded && remainingSeconds <= 0 && !ackMutation.isPending

  const handleConfirm = async () => {
    if (!canConfirm) {
      return
    }
    setErrorMessage(null)
    try {
      await ackMutation.mutateAsync({ source: item.source, versionId: item.version_id })
      onAcknowledged(item.source, item.version_id)
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }
      if (error instanceof ApiError) {
        if (error.code === ErrorCode.ANNOUNCEMENT_MIN_READ_NOT_MET) {
          const detailObj = error.detail
          const serverAckMs =
            typeof detailObj?.ack_available_at === 'string' ? parseTimestampMs(detailObj.ack_available_at) : null
          const serverRemaining =
            typeof detailObj?.remaining_seconds === 'number' && Number.isFinite(detailObj.remaining_seconds)
              ? Math.max(1, Math.ceil(detailObj.remaining_seconds))
              : Math.max(1, item.min_read_seconds)
          const nowLocal = Date.now()
          if (serverAckMs !== null) {
            const impliedServerNowMs = serverAckMs - serverRemaining * 1000
            setCalibration({
              itemKey,
              ackAvailableAtMs: serverAckMs,
              clockOffsetMs: impliedServerNowMs - nowLocal,
              viewRecorded: true,
            })
          } else {
            setCalibration({
              itemKey,
              ackAvailableAtMs: nowLocal + serverRemaining * 1000,
              clockOffsetMs: 0,
              viewRecorded: true,
            })
          }
          setNowMs(nowLocal)
          setErrorMessage(error.response.message || `请至少阅读满 ${String(serverRemaining)} 秒后再确认`)
          return
        }
        if (error.code === ErrorCode.ANNOUNCEMENT_STATE_CONFLICT || error.code === ErrorCode.NOT_FOUND) {
          onStateGone(item.source, item.version_id)
          return
        }
        setErrorMessage(error.response.message || '确认公告失败，请重试')
        return
      }
      setErrorMessage('网络异常，确认失败，请稍后重试')
    }
  }

  const handleLogout = async () => {
    setIsLoggingOut(true)
    try {
      await sessionManager.logoutSession()
    } catch {
      setIsLoggingOut(false)
    }
  }

  return (
    <>
      <Modal.Header className="flex flex-col gap-2 border-b border-separator pb-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <span
              aria-hidden="true"
              className="flex size-8 shrink-0 items-center justify-center rounded-md bg-danger-soft text-danger-soft-foreground"
            >
              {item.enforced ? <ShieldAlert className="size-4" /> : <AlertTriangle className="size-4" />}
            </span>
            <ProChip tone="danger">{item.enforced ? '强制紧急公告' : '紧急公告'}</ProChip>
            <ProChip tone="accent">{ANNOUNCEMENT_SOURCE_LABELS[item.source]}</ProChip>
            <ProChip tone="default" className="tabular-nums">
              v{item.version_no}
            </ProChip>
          </div>
          {queueTotal > 1 ? (
            <span className="text-xs font-medium text-muted tabular-nums" data-testid="urgent-overlay-queue-progress">
              第 {queueIndex + 1} / {queueTotal} 条
            </span>
          ) : null}
        </div>
        <Modal.Heading className="text-base font-semibold text-foreground">{item.title}</Modal.Heading>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted">
          <span className="tabular-nums">生效时间：{formatDateTime(item.activated_at)}</span>
          {item.expires_at ? <span className="tabular-nums">有效期至：{formatDateTime(item.expires_at)}</span> : null}
          {item.enforced ? (
            <span className="font-medium text-danger">完成阅读确认前，其他业务操作将被服务端暂停</span>
          ) : null}
        </div>
      </Modal.Header>

      <Modal.Body className="flex max-h-[60vh] flex-col gap-3 overflow-y-auto overscroll-contain py-4">
        {viewError !== null ? (
          <Alert status="danger" role="alert">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{viewError}</Alert.Title>
            </Alert.Content>
            <Button
              size="sm"
              variant="outline"
              onPress={() => {
                setViewRetryCount((prev) => prev + 1)
              }}
            >
              重试
            </Button>
          </Alert>
        ) : null}

        {errorMessage !== null ? (
          <Alert status="danger" role="alert" data-testid="urgent-overlay-error">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{errorMessage}</Alert.Title>
            </Alert.Content>
          </Alert>
        ) : null}

        {item.summary ? (
          <div className="rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted">
            {item.summary}
          </div>
        ) : null}

        {detailQuery.isPending ? (
          <div className="flex items-center justify-center gap-2 py-10 text-sm text-muted">
            <Spinner size="sm" />
            <span>正在加载公告正文…</span>
          </div>
        ) : detailQuery.isError || detail === null ? (
          <Alert status="danger" role="alert">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>加载公告正文失败</Alert.Title>
              <Alert.Description>请点击重新加载后再确认。</Alert.Description>
            </Alert.Content>
            <Button
              size="sm"
              variant="outline"
              onPress={() => {
                void detailQuery.refetch()
              }}
            >
              重新加载
            </Button>
          </Alert>
        ) : (
          <RichTextView content={detail.content} fetchAsset={fetchAsset} testId="urgent-overlay-content" />
        )}
      </Modal.Body>

      <Modal.Footer className="flex flex-wrap items-center justify-between gap-3 border-t border-separator pt-3">
        <div className="flex items-center gap-2">
          <Button
            size="sm"
            variant="ghost"
            isPending={isLoggingOut}
            onPress={() => {
              void handleLogout()
            }}
          >
            <LogOut className="size-3.5" aria-hidden="true" />
            退出登录
          </Button>
          <div
            role="status"
            aria-live="polite"
            data-testid="urgent-overlay-countdown"
            className="flex items-center gap-1.5 text-xs text-muted tabular-nums"
          >
            <Clock className="size-3.5 shrink-0" aria-hidden="true" />
            <span>
              {activeCalibration === null
                ? '正在记录阅读起始时间…'
                : remainingSeconds > 0
                  ? `请继续阅读，${String(remainingSeconds)} 秒后可点击确认`
                  : '阅读时长已满足，请点击「我已阅读」完成确认'}
            </span>
          </div>
        </div>

        <Button
          size="sm"
          variant="primary"
          className="tabular-nums"
          data-testid="urgent-overlay-confirm-btn"
          isDisabled={!canConfirm}
          isPending={ackMutation.isPending}
          onPress={() => {
            void handleConfirm()
          }}
        >
          {remainingSeconds > 0 ? `我已阅读（${String(remainingSeconds)}s）` : '我已阅读'}
        </Button>
      </Modal.Footer>
    </>
  )
}

interface UrgentNotificationBodyProps {
  readonly item: NotificationItem
  readonly workspace: NotificationsWorkspace
  readonly queueIndex: number
  readonly queueTotal: number
  readonly onAcknowledged: (notificationId: string) => void
}

function UrgentNotificationBody({
  item,
  workspace,
  queueIndex,
  queueTotal,
  onAcknowledged,
}: UrgentNotificationBodyProps) {
  const router = useRouter()
  const ackMutation = useAcknowledgeNotificationMutation()
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const linkHref = resolveNotificationLinkHref(item.link, workspace)

  const handleConfirm = async (navigateAfter: boolean) => {
    setErrorMessage(null)
    try {
      await ackMutation.mutateAsync(item.id)
      onAcknowledged(item.id)
      if (navigateAfter && linkHref) {
        void router.navigate({ href: linkHref })
      }
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }
      if (error instanceof ApiError) {
        setErrorMessage(error.response.message || '确认紧急通知失败，请重试')
        return
      }
      setErrorMessage('网络异常，确认失败，请稍后重试')
    }
  }

  return (
    <>
      <Modal.Header className="flex flex-col gap-2 border-b border-separator pb-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <span
              aria-hidden="true"
              className="flex size-8 shrink-0 items-center justify-center rounded-md bg-danger-soft text-danger-soft-foreground"
            >
              <AlertTriangle className="size-4" />
            </span>
            <ProChip tone="danger">紧急通知</ProChip>
          </div>
          {queueTotal > 1 ? (
            <span className="text-xs font-medium text-muted tabular-nums" data-testid="urgent-overlay-queue-progress">
              第 {queueIndex + 1} / {queueTotal} 条
            </span>
          ) : null}
        </div>
        <Modal.Heading className="text-base font-semibold text-foreground">{item.title}</Modal.Heading>
        <p className="text-xs text-muted tabular-nums">通知时间：{formatDateTime(item.created_at)}</p>
      </Modal.Header>

      <Modal.Body className="flex max-h-[55vh] flex-col gap-3 overflow-y-auto overscroll-contain py-4">
        {errorMessage !== null ? (
          <Alert status="danger" role="alert" data-testid="urgent-overlay-error">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{errorMessage}</Alert.Title>
            </Alert.Content>
          </Alert>
        ) : null}
        <p className="text-sm leading-relaxed whitespace-pre-wrap text-foreground">{item.body}</p>
      </Modal.Body>

      <Modal.Footer className="flex flex-wrap items-center justify-between gap-2 border-t border-separator pt-3">
        <p role="status" aria-live="polite" data-testid="urgent-overlay-countdown" className="text-xs text-muted">
          请确认已阅读本条紧急通知
        </p>
        <div className="flex items-center gap-2">
          {linkHref ? (
            <Button
              size="sm"
              variant="outline"
              isDisabled={ackMutation.isPending}
              onPress={() => {
                void handleConfirm(true)
              }}
            >
              <ExternalLink className="size-3.5" aria-hidden="true" />
              确认并查看详情
            </Button>
          ) : null}
          <Button
            size="sm"
            variant="primary"
            data-testid="urgent-overlay-confirm-btn"
            isPending={ackMutation.isPending}
            onPress={() => {
              void handleConfirm(false)
            }}
          >
            我已阅读
          </Button>
        </div>
      </Modal.Footer>
    </>
  )
}

export function UrgentOverlay({
  workspace,
  announcements,
  notifications,
  serverNow,
  sessionManager,
  overlayGeneration,
  onAnnouncementAcknowledged,
  onAnnouncementStateGone,
  onNotificationAcknowledged,
}: UrgentOverlayProps) {
  const queue = useMemo<readonly UrgentQueueItem[]>(() => {
    const items: UrgentQueueItem[] = []
    for (const ann of announcements) {
      items.push({ kind: 'announcement', key: `ann:${ann.source}:${ann.version_id}`, item: ann })
    }
    for (const notif of notifications) {
      items.push({ kind: 'notification', key: `notif:${notif.id}`, item: notif })
    }
    return items
  }, [announcements, notifications])

  const active = queue[0] ?? null
  if (active === null) {
    return null
  }

  return (
    <Modal.Backdrop
      key={`urgent-overlay:${String(overlayGeneration)}`}
      isOpen
      isDismissable={false}
      isKeyboardDismissDisabled
      onOpenChange={() => {
        // 紧急遮罩严禁通过 Esc 或点击遮罩关闭，仅允许确认成功或服务端事件解除
      }}
      className="z-50 bg-backdrop"
    >
      <Modal.Container placement="center" scroll="inside">
        <Modal.Dialog
          role="alertdialog"
          data-testid="urgent-overlay-dialog"
          className="w-full max-w-[760px] rounded-lg border border-separator bg-surface shadow-overlay"
        >
          {active.kind === 'announcement' ? (
            <UrgentAnnouncementBody
              key={active.key}
              item={active.item}
              serverNow={serverNow}
              sessionManager={sessionManager}
              queueIndex={0}
              queueTotal={queue.length}
              onAcknowledged={onAnnouncementAcknowledged}
              onStateGone={onAnnouncementStateGone}
            />
          ) : (
            <UrgentNotificationBody
              key={active.key}
              item={active.item}
              workspace={workspace}
              queueIndex={0}
              queueTotal={queue.length}
              onAcknowledged={onNotificationAcknowledged}
            />
          )}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
