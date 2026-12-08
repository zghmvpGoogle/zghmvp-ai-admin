import { Alert, AlertDialog, Button, Card, CloseButton, Input } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import { Megaphone, Pin, Plus } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import { AnnouncementStatus, NotificationLevel, type AnnouncementListItem } from '@/api/generated/model'
import { Can, hasPermission } from '@/components/common/Can'
import { ProChip, ProRowActions, type ProRowActionItem } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { QueryFilter, type QueryFilterItem } from '@/components/common/QueryFilter'
import {
  ANNOUNCEMENT_LEVEL_OPTIONS,
  ANNOUNCEMENT_PERMISSIONS,
  ANNOUNCEMENT_STATUS_META,
  ANNOUNCEMENT_VERSION_STATUS_META,
  ANNOUNCEMENTS_DEFAULT_PAGE,
  ANNOUNCEMENTS_DEFAULT_PAGE_SIZE,
  ANNOUNCEMENTS_PAGE_SIZE_OPTIONS,
  formatRatePercent,
  getAnnouncementEditHref,
  getAnnouncementNewHref,
  getAnnouncementStatsHref,
  type AnnouncementsWorkspace,
} from '@/features/announcements/constants'
import { RevokeAnnouncementModal } from '@/features/announcements/components/RevokeAnnouncementModal'
import {
  useAnnouncementsListQuery,
  useAnnouncementsSseSync,
  useCopyAnnouncementMutation,
  useDeleteAnnouncementDraftMutation,
} from '@/features/announcements/hooks'
import { NOTIFICATION_LEVEL_META } from '@/features/notifications/constants'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

const EMPTY_PERMISSIONS: readonly string[] = []

export interface AnnouncementsListPageProps {
  workspace: AnnouncementsWorkspace
  sessionManager?: SessionManager
}

export function AnnouncementsListPage({
  workspace,
  sessionManager = defaultSessionManager,
}: AnnouncementsListPageProps) {
  const router = useRouter()
  const perms = ANNOUNCEMENT_PERMISSIONS[workspace]
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions ?? EMPTY_PERMISSIONS)

  const canEdit = hasPermission(permissions, perms.edit)
  const canRevoke = hasPermission(permissions, perms.revoke)

  const [draftStatus, setDraftStatus] = useState<'' | AnnouncementStatus>('')
  const [draftLevel, setDraftLevel] = useState<'' | NotificationLevel>('')
  const [draftKeyword, setDraftKeyword] = useState('')

  const [appliedStatus, setAppliedStatus] = useState<'' | AnnouncementStatus>('')
  const [appliedLevel, setAppliedLevel] = useState<'' | NotificationLevel>('')
  const [appliedKeyword, setAppliedKeyword] = useState('')
  const [page, setPage] = useState(ANNOUNCEMENTS_DEFAULT_PAGE)
  const [pageSize, setPageSize] = useState(ANNOUNCEMENTS_DEFAULT_PAGE_SIZE)

  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)
  const [revokeTarget, setRevokeTarget] = useState<AnnouncementListItem | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<AnnouncementListItem | null>(null)
  const [copyingId, setCopyingId] = useState<string | null>(null)

  useAnnouncementsSseSync(workspace, { sessionManager })

  const listQuery = useAnnouncementsListQuery(
    workspace,
    {
      status: appliedStatus || undefined,
      level: appliedLevel || undefined,
      keyword: appliedKeyword.trim() || undefined,
      page,
      page_size: pageSize,
    },
    sessionManager,
  )

  const deleteMutation = useDeleteAnnouncementDraftMutation(workspace)
  const copyMutation = useCopyAnnouncementMutation(workspace)

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : null
  const items: readonly AnnouncementListItem[] = listData?.items ?? []
  const total = listData?.total ?? 0

  const handleCopy = async (item: AnnouncementListItem) => {
    setFeedback(null)
    setCopyingId(item.id)
    try {
      const response = await copyMutation.mutateAsync(item.id)
      if (response.status === 200) {
        const nextId = response.data.id
        void router.navigate({ href: getAnnouncementEditHref(workspace, nextId) })
      }
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }
      if (error instanceof ApiError) {
        setFeedback({ status: 'danger', message: error.response.message || '复制公告失败，请稍后重试' })
      } else {
        setFeedback({ status: 'danger', message: '网络异常，复制公告失败' })
      }
    } finally {
      setCopyingId(null)
    }
  }

  const handleConfirmDelete = async () => {
    if (!deleteTarget) {
      return
    }
    setFeedback(null)
    try {
      await deleteMutation.mutateAsync(deleteTarget.id)
      setFeedback({ status: 'success', message: `已删除草稿「${deleteTarget.title}」` })
      setDeleteTarget(null)
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }
      setDeleteTarget(null)
      if (error instanceof ApiError) {
        setFeedback({ status: 'danger', message: error.response.message || '删除草稿失败，请刷新后重试' })
      } else {
        setFeedback({ status: 'danger', message: '网络异常，删除草稿失败' })
      }
    }
  }

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'status',
        label: '公告状态',
        htmlFor: 'announcement-filter-status',
        className: 'min-w-[150px]',
        content: (
          <ProSelect
            id="announcement-filter-status"
            aria-label="公告状态"
            value={draftStatus}
            onChange={(nextValue) => {
              setDraftStatus(nextValue as '' | AnnouncementStatus)
            }}
            options={[
              { value: '', label: '全部状态' },
              { value: AnnouncementStatus.draft, label: '草稿' },
              { value: AnnouncementStatus.published, label: '已发布' },
              { value: AnnouncementStatus.revoked, label: '已撤回' },
            ]}
          />
        ),
      },
      {
        key: 'level',
        label: '提醒级别',
        htmlFor: 'announcement-filter-level',
        className: 'min-w-[150px]',
        content: (
          <ProSelect
            id="announcement-filter-level"
            aria-label="提醒级别"
            value={draftLevel}
            onChange={(nextValue) => {
              setDraftLevel(nextValue as '' | NotificationLevel)
            }}
            options={[
              { value: '', label: '全部级别' },
              ...ANNOUNCEMENT_LEVEL_OPTIONS.map((opt) => ({
                value: opt.value,
                label: opt.label,
              })),
            ]}
          />
        ),
      },
      {
        key: 'keyword',
        label: '关键词',
        htmlFor: 'announcement-filter-keyword',
        className: 'min-w-[220px] flex-1',
        content: (
          <Input
            id="announcement-filter-keyword"
            aria-label="搜索公告标题"
            placeholder="输入标题关键词"
            value={draftKeyword}
            onChange={(event) => {
              setDraftKeyword(event.target.value)
            }}
          />
        ),
      },
    ],
    [draftKeyword, draftLevel, draftStatus],
  )

  const columns = useMemo<readonly ProTableColumn<AnnouncementListItem>[]>(
    () => [
      {
        id: 'title',
        header: '标题',
        isRowHeader: true,
        cellClassName: 'min-w-[220px] max-w-[300px]',
        cell: (row) => (
          <div className="flex max-w-[280px] flex-col gap-0.5 py-0.5">
            <div className="flex items-center gap-1.5">
              {row.pinned ? (
                <ProChip tone="accent">
                  <span className="inline-flex items-center gap-0.5">
                    <Pin className="size-3" aria-hidden="true" />
                    置顶
                  </span>
                </ProChip>
              ) : null}
              <button
                type="button"
                onClick={() => {
                  void router.navigate({ href: getAnnouncementEditHref(workspace, row.id) })
                }}
                className="min-w-0 truncate rounded-sm text-left font-medium text-foreground hover:text-link hover:underline focus-visible:outline-2 focus-visible:outline-accent"
                title={row.title}
              >
                {row.title}
              </button>
            </div>
            {row.summary ? (
              <span className="truncate text-xs text-muted" title={row.summary}>
                {row.summary}
              </span>
            ) : null}
          </div>
        ),
      },
      {
        id: 'level',
        header: '级别',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => {
          const meta = NOTIFICATION_LEVEL_META[row.level]
          return (
            <ProChip tone={meta.chipTone} className="whitespace-nowrap">
              {meta.label}
            </ProChip>
          )
        },
      },
      {
        id: 'status',
        header: '状态',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => {
          const statusMeta = ANNOUNCEMENT_STATUS_META[row.status]
          const versionMeta = row.current_version_status
            ? ANNOUNCEMENT_VERSION_STATUS_META[row.current_version_status]
            : null
          return (
            <div className="flex flex-nowrap items-center gap-1">
              <ProChip tone={statusMeta.tone} className="whitespace-nowrap">
                {statusMeta.label}
              </ProChip>
              {versionMeta && row.status === AnnouncementStatus.published ? (
                <ProChip tone={versionMeta.tone} className="whitespace-nowrap">
                  {versionMeta.label}
                </ProChip>
              ) : null}
            </div>
          )
        },
      },
      {
        id: 'current_version_no',
        header: '当前版本',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap tabular-nums text-muted',
        cell: (row) => (row.current_version_no > 0 ? `v${formatNumber(row.current_version_no)}` : '未发布'),
      },
      {
        id: 'enforced',
        header: '强制',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (row) =>
          row.enforced ? (
            <ProChip tone="danger" className="whitespace-nowrap">
              强制
            </ProChip>
          ) : (
            <span className="text-xs text-muted">否</span>
          ),
      },
      {
        id: 'recipient_count',
        header: '收件人数',
        headerClassName: 'whitespace-nowrap text-right',
        cellClassName: 'whitespace-nowrap text-right tabular-nums',
        cell: (row) => (row.current_version_no > 0 ? formatNumber(row.recipient_count) : EMPTY_DISPLAY),
      },
      {
        id: 'read_ack_rate',
        header: '查看率 / 确认率',
        cellClassName: 'whitespace-nowrap text-xs tabular-nums',
        cell: (row) => {
          if (row.current_version_no === 0 || row.recipient_count === 0) {
            return <span className="text-muted">{EMPTY_DISPLAY}</span>
          }
          const viewRate = formatRatePercent(row.viewed_count / row.recipient_count)
          const ackRate =
            row.level === NotificationLevel.urgent
              ? formatRatePercent(row.acknowledged_count / row.recipient_count)
              : null
          return (
            <div className="flex flex-col gap-0.5">
              <span className="text-foreground">
                查看 {formatNumber(row.viewed_count)}/{formatNumber(row.recipient_count)}（{viewRate}）
              </span>
              {ackRate !== null ? (
                <span className="text-muted">
                  确认 {formatNumber(row.acknowledged_count)}/{formatNumber(row.recipient_count)}（{ackRate}）
                </span>
              ) : null}
            </div>
          )
        },
      },
      {
        id: 'activated_at',
        header: '生效时间',
        cellClassName: 'whitespace-nowrap text-muted tabular-nums',
        cell: (row) => {
          if (row.activated_at) {
            return formatDateTime(row.activated_at)
          }
          if (row.scheduled_at) {
            return `定时 ${formatDateTime(row.scheduled_at)}`
          }
          return EMPTY_DISPLAY
        },
      },
      {
        id: 'expires_at',
        header: '到期时间',
        cellClassName: 'whitespace-nowrap text-muted tabular-nums',
        cell: (row) => formatDateTime(row.expires_at),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (row) => {
          const actions: ProRowActionItem[] = [
            {
              key: 'edit',
              label:
                row.status === AnnouncementStatus.published
                  ? canEdit
                    ? '修订/详情'
                    : '查看'
                  : canEdit
                    ? '编辑'
                    : '查看',
              onPress: () => {
                void router.navigate({ href: getAnnouncementEditHref(workspace, row.id) })
              },
            },
          ]

          if (row.current_version_no > 0) {
            actions.push({
              key: 'stats',
              label: '阅读统计',
              onPress: () => {
                void router.navigate({
                  href: getAnnouncementStatsHref(workspace, row.id, row.current_version_id),
                })
              },
            })
          }

          if (canEdit) {
            actions.push({
              key: 'copy',
              label: copyingId === row.id ? '复制中…' : '复制新建',
              disabled: copyMutation.isPending,
              onPress: () => {
                void handleCopy(row)
              },
            })
          }

          if (canRevoke && row.status === AnnouncementStatus.published) {
            actions.push({
              key: 'revoke',
              label: '撤回',
              tone: 'danger',
              onPress: () => {
                setFeedback(null)
                setRevokeTarget(row)
              },
            })
          }

          if (canEdit && row.status === AnnouncementStatus.draft) {
            actions.push({
              key: 'delete',
              label: '删除草稿',
              tone: 'danger',
              onPress: () => {
                setFeedback(null)
                setDeleteTarget(row)
              },
            })
          }

          return <ProRowActions items={actions} />
        },
      },
    ],
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [workspace, canEdit, canRevoke, copyingId, copyMutation.isPending],
  )

  return (
    <div className="flex flex-col gap-3" data-testid="announcements-list-page">
      <Card className="rounded-lg border border-separator bg-surface p-0">
        <Card.Content className="flex flex-row flex-wrap items-center justify-between gap-3 px-4 py-3.5">
          <div className="flex items-center gap-3">
            <span
              aria-hidden="true"
              className="flex size-9 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
            >
              <Megaphone className="size-4" />
            </span>
            <div className="flex flex-col gap-0.5">
              <h1 className="text-base font-semibold text-foreground">
                {workspace === 'platform' ? '平台公告管理' : '公告管理'}
              </h1>
              <p className="text-xs text-muted">
                {workspace === 'platform'
                  ? '向全部或指定单位成员发布平台级系统公告，追踪查看与确认进度'
                  : '创建、修订、撤回本单位公告，并实时追踪收件人阅读与紧急确认情况'}
              </p>
            </div>
          </div>

          <Can permission={perms.edit} sessionManager={sessionManager}>
            <Button
              size="sm"
              variant="primary"
              onPress={() => {
                void router.navigate({ href: getAnnouncementNewHref(workspace) })
              }}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              新建公告
            </Button>
          </Can>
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
              aria-label="关闭公告操作提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <QueryFilter
        items={filterItems}
        isSubmitting={listQuery.isFetching}
        onSearch={() => {
          setAppliedStatus(draftStatus)
          setAppliedLevel(draftLevel)
          setAppliedKeyword(draftKeyword)
          setPage(1)
        }}
        onReset={() => {
          setDraftStatus('')
          setDraftLevel('')
          setDraftKeyword('')
          setAppliedStatus('')
          setAppliedLevel('')
          setAppliedKeyword('')
          setPage(1)
        }}
      />

      <ProTable
        title={workspace === 'platform' ? '平台公告列表' : '公告列表'}
        ariaLabel={workspace === 'platform' ? '平台公告列表' : '公告列表'}
        minTableWidthClassName="min-w-[1060px]"
        columns={columns}
        data={items}
        getRowId={(row) => row.id}
        total={total}
        totalLabel={(count) => `共 ${formatNumber(count)} 条公告`}
        isLoading={listQuery.isPending}
        loadingText="正在加载公告列表…"
        isFetching={listQuery.isFetching}
        errorMessage={listQuery.isError ? '加载公告列表失败，请稍后重试' : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        pagination={{
          page,
          pageSize,
          total,
          pageSizeOptions: ANNOUNCEMENTS_PAGE_SIZE_OPTIONS,
          onChange: (next) => {
            setPage(next.page)
            setPageSize(next.page_size)
          },
        }}
        emptyState={<p className="text-sm text-muted">暂无符合条件的公告</p>}
      />

      <RevokeAnnouncementModal
        key={revokeTarget?.id ?? 'revoke-closed'}
        workspace={workspace}
        announcementId={revokeTarget?.id ?? null}
        announcementTitle={revokeTarget?.title ?? ''}
        isOpen={revokeTarget !== null}
        onClose={() => {
          setRevokeTarget(null)
        }}
        onRevoked={(message) => {
          setRevokeTarget(null)
          setFeedback({ status: 'success', message })
        }}
      />

      <AlertDialog.Backdrop
        isOpen={deleteTarget !== null}
        isDismissable={!deleteMutation.isPending}
        isKeyboardDismissDisabled={deleteMutation.isPending}
        onOpenChange={(open) => {
          if (!open && !deleteMutation.isPending) {
            setDeleteTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px] rounded-lg">
            <AlertDialog.Header>
              <AlertDialog.Icon status="warning" />
              <AlertDialog.Heading>确认删除草稿</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body>
              <p className="text-sm leading-6 text-foreground">
                确定要删除草稿「{deleteTarget?.title ?? ''}」吗？删除后无法恢复。
              </p>
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                variant="outline"
                size="sm"
                isDisabled={deleteMutation.isPending}
                onPress={() => {
                  setDeleteTarget(null)
                }}
              >
                取消
              </Button>
              <Button
                variant="danger"
                size="sm"
                isPending={deleteMutation.isPending}
                onPress={() => {
                  void handleConfirmDelete()
                }}
              >
                确认删除
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </div>
  )
}
