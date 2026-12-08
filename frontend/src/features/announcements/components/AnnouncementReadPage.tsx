import { Alert, Button, Card, Spinner } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import { ArrowLeft, CheckCircle2, Clock, Megaphone, Pin, ShieldAlert } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'

import {
  AnnouncementSource,
  AnnouncementVersionStatus,
  ErrorCode,
  NotificationLevel,
  type MyAnnouncementDetailResponse,
} from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { RichTextView } from '@/components/common/rich-text/RichTextView'
import { ANNOUNCEMENT_SOURCE_LABELS, NOTIFICATION_LEVEL_META } from '@/features/notifications/constants'
import {
  fetchMyAnnouncementAssetBlob,
  useAcknowledgeAnnouncementMutation,
  useMyAnnouncementDetailQuery,
  useRecordAnnouncementViewMutation,
} from '@/features/notifications/hooks'
import { getMessagesCenterHref } from '@/features/notifications/link-targets'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AnnouncementReadPageProps {
  source: string
  versionId: string
  sessionManager?: SessionManager
}

function parseAnnouncementSource(raw: string): AnnouncementSource | null {
  if (raw === AnnouncementSource.tenant) {
    return AnnouncementSource.tenant
  }
  if (raw === AnnouncementSource.platform) {
    return AnnouncementSource.platform
  }
  return null
}

function computeInitialRemaining(detail: MyAnnouncementDetailResponse): number {
  if (detail.ack_available_at) {
    const targetMs = Date.parse(detail.ack_available_at)
    const serverMs = Date.parse(detail.server_now)
    if (!Number.isNaN(targetMs) && !Number.isNaN(serverMs)) {
      return Math.max(0, Math.ceil((targetMs - serverMs) / 1000))
    }
  }
  return Math.max(0, detail.min_read_seconds)
}

interface AnnouncementReadArticleProps {
  detail: MyAnnouncementDetailResponse
  onAcknowledged: () => void
}

function AnnouncementReadArticle({ detail, onAcknowledged }: AnnouncementReadArticleProps) {
  const router = useRouter()
  const recordViewMutation = useRecordAnnouncementViewMutation()
  const ackMutation = useAcknowledgeAnnouncementMutation()

  const needsUrgentAck =
    detail.level === NotificationLevel.urgent &&
    detail.status === AnnouncementVersionStatus.active &&
    !detail.acknowledged_at

  const [remainingSeconds, setRemainingSeconds] = useState<number>(() =>
    needsUrgentAck ? computeInitialRemaining(detail) : 0,
  )
  const [ackError, setAckError] = useState<string | null>(null)
  const viewedVersionRef = useRef<string | null>(null)

  useEffect(() => {
    const key = `${detail.source}:${detail.version_id}`
    if (viewedVersionRef.current === key) {
      return
    }
    viewedVersionRef.current = key
    void recordViewMutation
      .mutateAsync({ source: detail.source, versionId: detail.version_id })
      .then((res) => {
        if (res.status === 200 && res.data.ack_available_at && needsUrgentAck) {
          const targetMs = Date.parse(res.data.ack_available_at)
          const serverMs = Date.parse(res.data.server_now)
          if (!Number.isNaN(targetMs) && !Number.isNaN(serverMs)) {
            setRemainingSeconds(Math.max(0, Math.ceil((targetMs - serverMs) / 1000)))
          }
        }
      })
      .catch(() => undefined)
  }, [detail.source, detail.version_id, needsUrgentAck, recordViewMutation])

  useEffect(() => {
    if (!needsUrgentAck || remainingSeconds <= 0) {
      return
    }
    const timer = window.setInterval(() => {
      setRemainingSeconds((prev) => (prev <= 1 ? 0 : prev - 1))
    }, 1_000)
    return () => {
      window.clearInterval(timer)
    }
  }, [needsUrgentAck, remainingSeconds])

  const fetchAsset = useCallback(
    (fileId: string, signal?: AbortSignal) =>
      fetchMyAnnouncementAssetBlob(detail.source, detail.version_id, fileId, signal),
    [detail.source, detail.version_id],
  )

  const handleAcknowledge = async () => {
    setAckError(null)
    try {
      await ackMutation.mutateAsync({ source: detail.source, versionId: detail.version_id })
      onAcknowledged()
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }
      if (error instanceof ApiError) {
        if (error.code === ErrorCode.ANNOUNCEMENT_MIN_READ_NOT_MET) {
          const errDetail = error.response.detail as Record<string, unknown> | null | undefined
          const serverRemaining =
            typeof errDetail?.remaining_seconds === 'number' && errDetail.remaining_seconds > 0
              ? Math.ceil(errDetail.remaining_seconds)
              : 1
          setRemainingSeconds(serverRemaining)
          setAckError(`尚未达到最短阅读时间，请继续阅读 ${formatNumber(serverRemaining)} 秒后再确认`)
          return
        }
        setAckError(error.response.message || '确认阅读失败，请稍后重试')
      } else {
        setAckError('网络异常，确认阅读失败')
      }
    }
  }

  const levelMeta = NOTIFICATION_LEVEL_META[detail.level]

  return (
    <div className="mx-auto flex w-full max-w-4xl flex-col gap-3" data-testid="announcement-read-page">
      <div className="flex items-center justify-between">
        <Button
          size="sm"
          variant="ghost"
          onPress={() => {
            void router.navigate({ href: getMessagesCenterHref('tenant', 'announcements') })
          }}
        >
          <ArrowLeft className="size-3.5" aria-hidden="true" />
          返回消息中心
        </Button>
      </div>

      <Card className="rounded-lg border border-separator bg-surface p-0">
        <Card.Header className="flex flex-col gap-2.5 border-b border-separator px-6 py-4">
          <div className="flex flex-wrap items-center gap-2">
            <ProChip tone={detail.source === AnnouncementSource.platform ? 'accent' : 'default'}>
              {ANNOUNCEMENT_SOURCE_LABELS[detail.source]}
            </ProChip>
            <ProChip tone={levelMeta.chipTone}>{levelMeta.label}</ProChip>
            {detail.enforced ? <ProChip tone="danger">强制确认</ProChip> : null}
            {detail.pinned ? (
              <ProChip tone="accent">
                <span className="inline-flex items-center gap-0.5">
                  <Pin className="size-3" aria-hidden="true" />
                  置顶
                </span>
              </ProChip>
            ) : null}
            <ProChip tone="default">v{formatNumber(detail.version_no)}</ProChip>
          </div>

          <h1 className="text-lg font-semibold text-foreground">{detail.title}</h1>

          <div className="flex flex-wrap items-center gap-4 text-xs text-muted tabular-nums">
            <span>生效时间：{formatDateTime(detail.activated_at)}</span>
            {detail.expires_at ? <span>有效期至：{formatDateTime(detail.expires_at)}</span> : null}
            {detail.first_viewed_at ? <span>首次查看：{formatDateTime(detail.first_viewed_at)}</span> : null}
          </div>
        </Card.Header>

        <Card.Content className="flex flex-col gap-4 px-6 py-5">
          {detail.summary ? (
            <div className="rounded-md border border-separator bg-surface-secondary px-4 py-3 text-sm leading-6 text-muted">
              {detail.summary}
            </div>
          ) : null}

          <RichTextView content={detail.content} fetchAsset={fetchAsset} />
        </Card.Content>

        {detail.acknowledged_at ? (
          <Card.Footer className="flex items-center gap-2 border-t border-separator bg-success-soft px-6 py-3 text-xs text-success-soft-foreground">
            <CheckCircle2 className="size-4 shrink-0" aria-hidden="true" />
            <span className="tabular-nums">您已于 {formatDateTime(detail.acknowledged_at)} 确认阅读本公告</span>
          </Card.Footer>
        ) : needsUrgentAck ? (
          <Card.Footer className="flex flex-col gap-3 border-t border-separator bg-surface-secondary px-6 py-4">
            {ackError !== null ? (
              <Alert status="danger" role="alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>{ackError}</Alert.Title>
                </Alert.Content>
              </Alert>
            ) : null}

            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2 text-xs text-muted" aria-live="polite" aria-atomic="true">
                {remainingSeconds > 0 ? (
                  <>
                    <Clock className="size-3.5 shrink-0 text-warning-soft-foreground" aria-hidden="true" />
                    <span className="tabular-nums">
                      请认真阅读本公告，还需阅读 {formatNumber(remainingSeconds)} 秒后可确认
                    </span>
                  </>
                ) : (
                  <>
                    <ShieldAlert className="size-3.5 shrink-0 text-accent" aria-hidden="true" />
                    <span>已完成最短阅读时间，请点击右侧按钮确认已阅读</span>
                  </>
                )}
              </div>

              <Button
                size="sm"
                variant="primary"
                className="tabular-nums"
                isDisabled={remainingSeconds > 0 || ackMutation.isPending}
                isPending={ackMutation.isPending}
                onPress={() => {
                  void handleAcknowledge()
                }}
              >
                {remainingSeconds > 0 ? `我已阅读（${formatNumber(remainingSeconds)} 秒）` : '我已阅读'}
              </Button>
            </div>
          </Card.Footer>
        ) : null}
      </Card>
    </div>
  )
}

export function AnnouncementReadPage({
  source: rawSource,
  versionId,
  sessionManager = defaultSessionManager,
}: AnnouncementReadPageProps) {
  const router = useRouter()
  const source = parseAnnouncementSource(rawSource)
  const detailQuery = useMyAnnouncementDetailQuery(source, versionId, sessionManager, {
    enabled: source !== null && Boolean(versionId),
  })

  if (source === null || !versionId) {
    return (
      <Card className="mx-auto max-w-3xl rounded-lg border border-separator bg-surface p-6">
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>公告链接无效</Alert.Title>
            <Alert.Description>未识别的公告来源或版本号。</Alert.Description>
          </Alert.Content>
        </Alert>
      </Card>
    )
  }

  if (detailQuery.isPending) {
    return (
      <Card className="mx-auto flex max-w-3xl items-center justify-center gap-2 rounded-lg border border-separator bg-surface py-12">
        <Spinner size="sm" />
        <span className="text-sm text-muted">正在加载公告内容…</span>
      </Card>
    )
  }

  const detail = detailQuery.data?.status === 200 ? detailQuery.data.data : null
  if (detailQuery.isError || detail === null) {
    return (
      <Card className="mx-auto max-w-3xl rounded-lg border border-separator bg-surface p-6">
        <div className="flex flex-col items-center gap-3 py-4 text-center">
          <Megaphone className="size-8 text-muted" aria-hidden="true" />
          <h1 className="text-base font-semibold text-foreground">无法查看该公告</h1>
          <p className="text-xs text-muted">该公告可能已撤回、已失效，或您不在本公告的收件范围内。</p>
          <Button
            size="sm"
            variant="outline"
            onPress={() => {
              void router.navigate({ href: getMessagesCenterHref('tenant', 'announcements') })
            }}
          >
            返回消息中心
          </Button>
        </div>
      </Card>
    )
  }

  return (
    <AnnouncementReadArticle
      key={`${detail.source}:${detail.version_id}:${detail.acknowledged_at ?? 'unacked'}`}
      detail={detail}
      onAcknowledged={() => {
        void detailQuery.refetch()
      }}
    />
  )
}
