import { Alert, AlertDialog, Button, Card, CloseButton, Input, Spinner } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import { ArrowLeft, BellRing, CheckCircle2, Download, Eye, EyeOff, Users } from 'lucide-react'
import { useMemo, useState } from 'react'

import {
  AnnouncementVersionStatus,
  ErrorCode,
  NotificationLevel,
  RecipientReadStatusFilter,
  type AnnouncementRecipientItem,
} from '@/api/generated/model'
import { Can, ProChip, ProTable, QueryFilter, type ProTableColumn, type QueryFilterItem } from '@/components/common'
import {
  ANNOUNCEMENT_PERMISSIONS,
  ANNOUNCEMENT_VERSION_STATUS_META,
  ANNOUNCEMENTS_DEFAULT_PAGE,
  ANNOUNCEMENTS_DEFAULT_PAGE_SIZE,
  ANNOUNCEMENTS_PAGE_SIZE_OPTIONS,
  formatRatePercent,
  getAnnouncementEditHref,
  getAnnouncementsBasePath,
  parseContentDispositionFileName,
  RECIPIENT_STATUS_OPTIONS,
  triggerBrowserBlobDownload,
  type AnnouncementsWorkspace,
} from '@/features/announcements/constants'
import {
  useAnnouncementDetailQuery,
  useAnnouncementsSseSync,
  useAnnouncementVersionRecipientsQuery,
  useAnnouncementVersionStatsQuery,
  useExportAnnouncementRecipientsMutation,
  useRemindAnnouncementUnviewedMutation,
} from '@/features/announcements/hooks'
import { NOTIFICATION_LEVEL_META } from '@/features/notifications'
import { ApiError, isStaleSessionResponseError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AnnouncementStatsSearchParams {
  version_id?: string
}

export function validateAnnouncementStatsSearchParams(search: Record<string, unknown>): AnnouncementStatsSearchParams {
  return {
    version_id:
      typeof search.version_id === 'string' && search.version_id.trim() ? search.version_id.trim() : undefined,
  }
}

export interface AnnouncementStatsPageProps {
  workspace: AnnouncementsWorkspace
  announcementId: string
  selectedVersionId?: string
  onSelectVersion?: (versionId: string) => void
  sessionManager?: SessionManager
  triggerDownload?: (blob: Blob, fileName: string) => void
}

export function AnnouncementStatsPage({
  workspace,
  announcementId,
  selectedVersionId,
  onSelectVersion,
  sessionManager = defaultSessionManager,
  triggerDownload = triggerBrowserBlobDownload,
}: AnnouncementStatsPageProps) {
  const router = useRouter()
  const perms = ANNOUNCEMENT_PERMISSIONS[workspace]

  const detailQuery = useAnnouncementDetailQuery(workspace, announcementId, sessionManager)
  const detail = detailQuery.data?.status === 200 ? detailQuery.data.data : null
  const versions = useMemo(() => detail?.versions ?? [], [detail])

  const [localVersionId, setLocalVersionId] = useState<string | null>(selectedVersionId ?? null)
  const activeVersionId =
    selectedVersionId && versions.some((v) => v.version_id === selectedVersionId)
      ? selectedVersionId
      : localVersionId && versions.some((v) => v.version_id === localVersionId)
        ? localVersionId
        : (versions[0]?.version_id ?? null)

  const activeVersion = versions.find((v) => v.version_id === activeVersionId) ?? null

  const [draftStatus, setDraftStatus] = useState<RecipientReadStatusFilter>(RecipientReadStatusFilter.all)
  const [draftKeyword, setDraftKeyword] = useState('')

  const [appliedStatus, setAppliedStatus] = useState<RecipientReadStatusFilter>(RecipientReadStatusFilter.all)
  const [appliedKeyword, setAppliedKeyword] = useState('')
  const [page, setPage] = useState(ANNOUNCEMENTS_DEFAULT_PAGE)
  const [pageSize, setPageSize] = useState(ANNOUNCEMENTS_DEFAULT_PAGE_SIZE)

  const [exportConfirmOpen, setExportConfirmOpen] = useState(false)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger' | 'warning'; message: string } | null>(null)

  useAnnouncementsSseSync(workspace, {
    announcementId,
    versionId: activeVersionId,
    sessionManager,
  })

  const statsQuery = useAnnouncementVersionStatsQuery(workspace, announcementId, activeVersionId, sessionManager)
  const recipientsQuery = useAnnouncementVersionRecipientsQuery(
    workspace,
    announcementId,
    activeVersionId,
    {
      status: appliedStatus,
      keyword: appliedKeyword.trim() || undefined,
      page,
      page_size: pageSize,
    },
    sessionManager,
  )

  const exportMutation = useExportAnnouncementRecipientsMutation(workspace)
  const remindMutation = useRemindAnnouncementUnviewedMutation(workspace)

  const stats = statsQuery.data?.status === 200 ? statsQuery.data.data : null
  const recipientsData = recipientsQuery.data?.status === 200 ? recipientsQuery.data.data : null
  const recipientItems: readonly AnnouncementRecipientItem[] = recipientsData?.items ?? []
  const recipientTotal = recipientsData?.total ?? 0

  const handleVersionChange = (nextVersionId: string) => {
    setLocalVersionId(nextVersionId)
    setPage(1)
    onSelectVersion?.(nextVersionId)
  }

  const handleConfirmExport = async () => {
    if (!activeVersionId) {
      return
    }
    setFeedback(null)
    try {
      const response = await exportMutation.mutateAsync({
        announcementId,
        versionId: activeVersionId,
        params: {
          status: appliedStatus,
          keyword: appliedKeyword.trim() || undefined,
        },
      })
      if (response.status === 200) {
        const headerFileName = parseContentDispositionFileName(response.headers.get('content-disposition'))
        const fallbackName = `公告阅读名单-v${String(activeVersion?.version_no ?? 1)}.xlsx`
        triggerDownload(response.data, headerFileName ?? fallbackName)
        setExportConfirmOpen(false)
        setFeedback({ status: 'success', message: '阅读名单已导出（已记入审计并加水印）' })
      }
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      setExportConfirmOpen(false)
      if (error instanceof ApiError) {
        if (error.code === ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED) {
          setFeedback({
            status: 'danger',
            message: error.response.message || '导出记录数超过上限，请缩小筛选条件后重试',
          })
          return
        }
        setFeedback({ status: 'danger', message: error.response.message || '导出阅读名单失败，请稍后重试' })
      } else {
        setFeedback({ status: 'danger', message: '网络异常，导出阅读名单失败' })
      }
    }
  }

  const handleRemindUnviewed = async () => {
    if (!activeVersionId) {
      return
    }
    setFeedback(null)
    try {
      const response = await remindMutation.mutateAsync({ announcementId, versionId: activeVersionId })
      if (response.status === 200) {
        const count = response.data.reminded_count
        setFeedback({
          status: 'success',
          message:
            count > 0
              ? `已向 ${formatNumber(count)} 名未查看收件人发送站内提醒`
              : '当前版本所有收件人均已查看，无需再次提醒',
        })
      }
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      if (error instanceof ApiError) {
        if (error.code === ErrorCode.RATE_LIMITED) {
          const detailObj = error.response.detail as Record<string, unknown> | null | undefined
          const retryAfter = typeof detailObj?.retry_after_seconds === 'number' ? detailObj.retry_after_seconds : null
          setFeedback({
            status: 'warning',
            message:
              retryAfter !== null
                ? `再提醒操作过于频繁，请在 ${formatNumber(retryAfter)} 秒后重试`
                : error.response.message || '再提醒操作过于频繁，请稍后重试',
          })
          return
        }
        setFeedback({ status: 'danger', message: error.response.message || '再次提醒失败，请稍后重试' })
      } else {
        setFeedback({ status: 'danger', message: '网络异常，再次提醒失败' })
      }
    }
  }

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'status',
        label: '阅读状态',
        htmlFor: 'stats-filter-status',
        className: 'min-w-[160px]',
        content: (
          <select
            id="stats-filter-status"
            aria-label="阅读状态"
            value={draftStatus}
            onChange={(event) => {
              setDraftStatus(event.target.value as RecipientReadStatusFilter)
            }}
            className="h-8 w-full rounded-md border border-border bg-surface px-2.5 text-xs text-foreground focus-visible:outline-2 focus-visible:outline-accent"
          >
            {RECIPIENT_STATUS_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        ),
      },
      {
        key: 'keyword',
        label: '关键词',
        htmlFor: 'stats-filter-keyword',
        className: 'min-w-[220px] flex-1',
        content: (
          <Input
            id="stats-filter-keyword"
            aria-label="搜索收件人"
            placeholder={workspace === 'platform' ? '按姓名或登录账号搜索' : '按姓名或工号搜索'}
            value={draftKeyword}
            onChange={(event) => {
              setDraftKeyword(event.target.value)
            }}
          />
        ),
      },
    ],
    [draftKeyword, draftStatus, workspace],
  )

  const columns = useMemo<readonly ProTableColumn<AnnouncementRecipientItem>[]>(() => {
    const baseCols: ProTableColumn<AnnouncementRecipientItem>[] = [
      {
        id: 'display_name',
        header: '姓名',
        isRowHeader: true,
        cell: (row) => <span className="font-medium text-foreground">{row.display_name}</span>,
      },
    ]

    if (workspace === 'tenant') {
      baseCols.push(
        {
          id: 'employee_no',
          header: '工号',
          cellClassName: 'font-mono text-muted tabular-nums',
          cell: (row) => row.employee_no ?? EMPTY_DISPLAY,
        },
        {
          id: 'department_name',
          header: '所属部门',
          cell: (row) => row.department_name ?? EMPTY_DISPLAY,
        },
      )
    } else {
      baseCols.push({
        id: 'username',
        header: '登录账号',
        cellClassName: 'font-mono text-muted',
        cell: (row) => row.username ?? EMPTY_DISPLAY,
      })
    }

    baseCols.push(
      {
        id: 'first_viewed_at',
        header: '首次查看时间',
        cellClassName: 'whitespace-nowrap text-muted tabular-nums',
        cell: (row) =>
          row.first_viewed_at ? formatDateTime(row.first_viewed_at) : <ProChip tone="warning">未查看</ProChip>,
      },
      {
        id: 'acknowledged_at',
        header: '确认时间',
        cellClassName: 'whitespace-nowrap text-muted tabular-nums',
        cell: (row) => {
          if (stats?.level !== NotificationLevel.urgent) {
            return <span className="text-muted">无需确认</span>
          }
          return row.acknowledged_at ? (
            <span className="text-success tabular-nums">{formatDateTime(row.acknowledged_at)}</span>
          ) : (
            <ProChip tone="danger">未确认</ProChip>
          )
        },
      },
      {
        id: 'remind_count',
        header: '再提醒次数',
        headerClassName: 'text-right',
        cellClassName: 'text-right tabular-nums text-muted',
        cell: (row) => formatNumber(row.remind_count),
      },
      {
        id: 'last_reminded_at',
        header: '最近提醒时间',
        cellClassName: 'whitespace-nowrap text-muted tabular-nums',
        cell: (row) => formatDateTime(row.last_reminded_at),
      },
    )

    return baseCols
  }, [stats?.level, workspace])

  if (detailQuery.isPending) {
    return (
      <Card className="flex items-center justify-center gap-2 rounded-lg border border-separator bg-surface py-12">
        <Spinner size="sm" />
        <span className="text-sm text-muted">正在加载公告统计…</span>
      </Card>
    )
  }

  if (detailQuery.isError || detail === null) {
    return (
      <Card className="rounded-lg border border-separator bg-surface p-6">
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>无法加载公告统计</Alert.Title>
            <Alert.Description>该公告可能不存在或您没有查看权限。</Alert.Description>
          </Alert.Content>
        </Alert>
        <div className="mt-3">
          <Button
            size="sm"
            variant="outline"
            onPress={() => {
              void router.navigate({ href: getAnnouncementsBasePath(workspace) })
            }}
          >
            返回公告列表
          </Button>
        </div>
      </Card>
    )
  }

  const isActiveVersion = activeVersion?.status === AnnouncementVersionStatus.active

  return (
    <div className="flex flex-col gap-3" data-testid="announcement-stats-page">
      {/* 顶部栏 */}
      <Card className="rounded-lg border border-separator bg-surface p-0">
        <Card.Content className="flex flex-row flex-wrap items-center justify-between gap-3 px-4 py-3">
          <div className="flex flex-wrap items-center gap-2.5">
            <Button
              size="sm"
              variant="ghost"
              onPress={() => {
                void router.navigate({ href: getAnnouncementEditHref(workspace, announcementId) })
              }}
            >
              <ArrowLeft className="size-3.5" aria-hidden="true" />
              返回详情
            </Button>
            <span className="h-4 w-px bg-separator" aria-hidden="true" />
            <div className="flex flex-col gap-0.5">
              <div className="flex flex-wrap items-center gap-2">
                <h1 className="text-base font-semibold text-foreground">{detail.title}</h1>
                {activeVersion ? (
                  <>
                    <ProChip tone={ANNOUNCEMENT_VERSION_STATUS_META[activeVersion.status].tone}>
                      {ANNOUNCEMENT_VERSION_STATUS_META[activeVersion.status].label}
                    </ProChip>
                    <ProChip tone={NOTIFICATION_LEVEL_META[activeVersion.level].chipTone}>
                      {NOTIFICATION_LEVEL_META[activeVersion.level].label}
                    </ProChip>
                    {activeVersion.enforced ? <ProChip tone="danger">强制</ProChip> : null}
                  </>
                ) : null}
              </div>
              <p className="text-xs text-muted">按发布版本查看收件快照、阅读率、确认率并导出带水印名单</p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {versions.length > 0 ? (
              <label className="flex items-center gap-1.5 text-xs text-muted">
                <span>发布版本</span>
                <select
                  aria-label="切换公告发布版本"
                  value={activeVersionId ?? ''}
                  onChange={(event) => {
                    handleVersionChange(event.target.value)
                  }}
                  className="h-8 rounded-md border border-border bg-surface px-2.5 text-xs font-medium text-foreground focus-visible:outline-2 focus-visible:outline-accent"
                >
                  {versions.map((ver) => (
                    <option key={ver.version_id} value={ver.version_id}>
                      v{formatNumber(ver.version_no)}（{ANNOUNCEMENT_VERSION_STATUS_META[ver.status].label}）
                    </option>
                  ))}
                </select>
              </label>
            ) : null}

            {activeVersionId ? (
              <Can permission={perms.publish} sessionManager={sessionManager}>
                <Button
                  size="sm"
                  variant="outline"
                  isDisabled={!isActiveVersion || remindMutation.isPending}
                  isPending={remindMutation.isPending}
                  onPress={() => {
                    void handleRemindUnviewed()
                  }}
                >
                  <BellRing className="size-3.5" aria-hidden="true" />
                  再次提醒未读人员
                </Button>
              </Can>
            ) : null}

            {activeVersionId ? (
              <Can permission={perms.export} sessionManager={sessionManager}>
                <Button
                  size="sm"
                  variant="primary"
                  isDisabled={exportMutation.isPending}
                  onPress={() => {
                    setFeedback(null)
                    setExportConfirmOpen(true)
                  }}
                >
                  <Download className="size-3.5" aria-hidden="true" />
                  导出阅读名单
                </Button>
              </Can>
            ) : null}
          </div>
        </Card.Content>
      </Card>

      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭统计提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      {versions.length === 0 ? (
        <Card className="rounded-lg border border-separator bg-surface p-8 text-center text-sm text-muted">
          该公告尚未发布，发布后将在此展示收件人阅读与确认统计。
        </Card>
      ) : (
        <>
          {/* 4 列统计卡片（Statistic） */}
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4" data-testid="announcement-stats-kpis">
            <Card className="rounded-lg border border-separator bg-surface p-4">
              <div className="flex items-center justify-between text-xs text-muted">
                <span>收件总人数</span>
                <Users className="size-4 text-accent" aria-hidden="true" />
              </div>
              <p className="mt-2 text-2xl font-semibold text-foreground tabular-nums">
                {stats ? formatNumber(stats.total_recipients) : EMPTY_DISPLAY}
              </p>
              <p className="mt-1 text-xs text-muted">版本发布时收件快照总计</p>
            </Card>

            <Card className="rounded-lg border border-separator bg-surface p-4">
              <div className="flex items-center justify-between text-xs text-muted">
                <span>已查看人数</span>
                <Eye className="size-4 text-accent" aria-hidden="true" />
              </div>
              <p className="mt-2 text-2xl font-semibold text-foreground tabular-nums">
                {stats ? formatNumber(stats.viewed_count) : EMPTY_DISPLAY}
              </p>
              <p className="mt-1 text-xs text-muted tabular-nums">
                查看率：{stats ? formatRatePercent(stats.view_rate) : EMPTY_DISPLAY}
              </p>
            </Card>

            <Card className="rounded-lg border border-separator bg-surface p-4">
              <div className="flex items-center justify-between text-xs text-muted">
                <span>未查看人数</span>
                <EyeOff className="size-4 text-warning" aria-hidden="true" />
              </div>
              <p className="mt-2 text-2xl font-semibold text-foreground tabular-nums">
                {stats ? formatNumber(stats.unviewed_count) : EMPTY_DISPLAY}
              </p>
              <p className="mt-1 text-xs text-muted tabular-nums">
                最近提醒：{stats?.last_reminded_at ? formatDateTime(stats.last_reminded_at) : '尚未提醒'}
              </p>
            </Card>

            <Card className="rounded-lg border border-separator bg-surface p-4">
              <div className="flex items-center justify-between text-xs text-muted">
                <span>{stats?.level === NotificationLevel.urgent ? '已确认人数' : '已确认 / 收起'}</span>
                <CheckCircle2 className="size-4 text-success" aria-hidden="true" />
              </div>
              <p className="mt-2 text-2xl font-semibold text-foreground tabular-nums">
                {stats
                  ? stats.level === NotificationLevel.urgent
                    ? formatNumber(stats.acknowledged_count)
                    : formatNumber(stats.dismissed_count)
                  : EMPTY_DISPLAY}
              </p>
              <p className="mt-1 text-xs text-muted tabular-nums">
                {stats?.level === NotificationLevel.urgent
                  ? `确认率：${formatRatePercent(stats.ack_rate)}（未确认 ${formatNumber(stats.unacknowledged_count)} 人）`
                  : '仅紧急公告需要逐人确认'}
              </p>
            </Card>
          </div>

          <QueryFilter
            items={filterItems}
            isSubmitting={recipientsQuery.isFetching}
            onSearch={() => {
              setAppliedStatus(draftStatus)
              setAppliedKeyword(draftKeyword)
              setPage(1)
            }}
            onReset={() => {
              setDraftStatus(RecipientReadStatusFilter.all)
              setDraftKeyword('')
              setAppliedStatus(RecipientReadStatusFilter.all)
              setAppliedKeyword('')
              setPage(1)
            }}
          />

          <ProTable
            title={`收件人名单（v${formatNumber(activeVersion?.version_no ?? 1)}）`}
            ariaLabel="公告收件人阅读名单"
            minTableWidthClassName="min-w-[860px]"
            columns={columns}
            data={recipientItems}
            getRowId={(row) => row.recipient_id}
            total={recipientTotal}
            totalLabel={(count) => `共 ${formatNumber(count)} 名收件人`}
            isLoading={recipientsQuery.isPending}
            loadingText="正在加载收件人阅读名单…"
            isFetching={recipientsQuery.isFetching}
            errorMessage={recipientsQuery.isError ? '加载收件人名单失败，请重试' : null}
            onRefresh={() => {
              void recipientsQuery.refetch()
              void statsQuery.refetch()
            }}
            pagination={{
              page,
              pageSize,
              total: recipientTotal,
              pageSizeOptions: ANNOUNCEMENTS_PAGE_SIZE_OPTIONS,
              onChange: (next) => {
                setPage(next.page)
                setPageSize(next.page_size)
              },
            }}
            emptyState={<p className="text-sm text-muted">暂无符合筛选条件的收件人记录</p>}
          />
        </>
      )}

      {/* 导出确认弹窗 */}
      <AlertDialog.Backdrop
        isOpen={exportConfirmOpen}
        isDismissable={!exportMutation.isPending}
        isKeyboardDismissDisabled={exportMutation.isPending}
        onOpenChange={(open) => {
          if (!open && !exportMutation.isPending) {
            setExportConfirmOpen(false)
          }
        }}
      >
        <AlertDialog.Container>
          <AlertDialog.Dialog className="rounded-lg sm:max-w-[440px]">
            <AlertDialog.Header>
              <AlertDialog.Icon status="warning" />
              <AlertDialog.Heading>确认导出阅读名单</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body>
              <p className="text-sm leading-6 font-medium text-foreground">导出将记入审计并加水印</p>
              <p className="mt-1 text-xs leading-5 text-muted">
                系统将按当前筛选条件导出
                Excel（.xlsx）文件，文件内含操作人姓名与导出时间水印，并同步写入数据访问审计日志。
              </p>
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                variant="outline"
                size="sm"
                isDisabled={exportMutation.isPending}
                onPress={() => {
                  setExportConfirmOpen(false)
                }}
              >
                取消
              </Button>
              <Button
                variant="primary"
                size="sm"
                isPending={exportMutation.isPending}
                onPress={() => {
                  void handleConfirmExport()
                }}
              >
                确认导出
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </div>
  )
}
