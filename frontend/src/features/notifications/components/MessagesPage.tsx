import { Alert, Button, Card, CloseButton, Tabs } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import { Bell, CheckCheck, ExternalLink, Megaphone, Pin, RefreshCw } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  NotificationLevel,
  NotificationListStatus,
  type MyAnnouncementItem,
  type NotificationItem,
} from '@/api/generated/model'
import { ProChip, ProRowActions, ProSelect, ProTable, type ProTableColumn } from '@/components/common'
import {
  ANNOUNCEMENT_SOURCE_LABELS,
  MESSAGES_DEFAULT_PAGE,
  MESSAGES_DEFAULT_PAGE_SIZE,
  MESSAGES_PAGE_SIZE_OPTIONS,
  NOTIFICATION_LEVEL_META,
  type NotificationsWorkspace,
} from '@/features/notifications/constants'
import {
  useMarkNotificationsReadMutation,
  useMyAnnouncementsQuery,
  useMyNotificationsQuery,
  useNotificationSummaryQuery,
} from '@/features/notifications/hooks'
import { getAnnouncementReadHref, resolveNotificationLinkHref } from '@/features/notifications/link-targets'
import { ApiError, isStaleSessionResponseError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export type MessagesTab = 'notifications' | 'announcements'

export interface MessagesSearchParams {
  tab: MessagesTab
}

export function validateMessagesSearchParams(search: Record<string, unknown>): MessagesSearchParams {
  return {
    tab: search.tab === 'announcements' ? 'announcements' : 'notifications',
  }
}

export interface MessagesPageProps {
  workspace: NotificationsWorkspace
  activeTab?: MessagesTab
  onTabChange?: (nextTab: MessagesTab) => void
  sessionManager?: SessionManager
}

const LEVEL_FILTER_OPTIONS: ReadonlyArray<{ value: '' | NotificationLevel; label: string }> = [
  { value: '', label: '全部级别' },
  { value: NotificationLevel.urgent, label: '紧急' },
  { value: NotificationLevel.important, label: '重要' },
  { value: NotificationLevel.banner, label: '横幅' },
  { value: NotificationLevel.normal, label: '普通' },
  { value: NotificationLevel.silent, label: '静默' },
]

function getAnnouncementReadStatus(item: MyAnnouncementItem): {
  label: string
  tone: 'danger' | 'warning' | 'success' | 'default'
} {
  if (item.level === NotificationLevel.urgent) {
    if (item.acknowledged_at) {
      return { label: '已确认', tone: 'success' }
    }
    return { label: '待确认', tone: 'danger' }
  }
  if (item.first_viewed_at) {
    return { label: '已查看', tone: 'default' }
  }
  return { label: '未查看', tone: 'warning' }
}

export function MessagesPage({
  workspace,
  activeTab = 'notifications',
  onTabChange,
  sessionManager = defaultSessionManager,
}: MessagesPageProps) {
  const router = useRouter()
  const isSupportSession = useStore(sessionManager.store, (state) => state.session?.support != null)
  const supportsAnnouncementsTab = workspace === 'tenant' && !isSupportSession
  const currentTab: MessagesTab = supportsAnnouncementsTab ? activeTab : 'notifications'

  // 通知页签筛选与分页
  const [notifStatus, setNotifStatus] = useState<NotificationListStatus>(NotificationListStatus.all)
  const [notifLevel, setNotifLevel] = useState<'' | NotificationLevel>('')
  const [notifPage, setNotifPage] = useState(MESSAGES_DEFAULT_PAGE)
  const [notifPageSize, setNotifPageSize] = useState(MESSAGES_DEFAULT_PAGE_SIZE)

  // 公告页签筛选与分页
  const [unviewedOnly, setUnviewedOnly] = useState(false)
  const [annLevel, setAnnLevel] = useState<'' | NotificationLevel>('')
  const [annPage, setAnnPage] = useState(MESSAGES_DEFAULT_PAGE)
  const [annPageSize, setAnnPageSize] = useState(MESSAGES_DEFAULT_PAGE_SIZE)

  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)
  const [markingId, setMarkingId] = useState<string | null>(null)

  const summaryQuery = useNotificationSummaryQuery(sessionManager)
  const notificationsQuery = useMyNotificationsQuery(
    {
      status: notifStatus,
      level: notifLevel || undefined,
      page: notifPage,
      page_size: notifPageSize,
    },
    sessionManager,
    { enabled: currentTab === 'notifications' },
  )

  const myAnnouncementsQuery = useMyAnnouncementsQuery(
    {
      unviewed_only: unviewedOnly,
      level: annLevel || undefined,
      page: annPage,
      page_size: annPageSize,
    },
    sessionManager,
    { enabled: supportsAnnouncementsTab && currentTab === 'announcements' },
  )

  const unviewedCountQuery = useMyAnnouncementsQuery({ unviewed_only: true, page: 1, page_size: 1 }, sessionManager, {
    enabled: supportsAnnouncementsTab,
  })

  const markReadMutation = useMarkNotificationsReadMutation()

  const summaryData = summaryQuery.data?.status === 200 ? summaryQuery.data.data : null
  const unreadNotifCount = summaryData?.unread_count ?? 0
  const unviewedAnnCount =
    supportsAnnouncementsTab && unviewedCountQuery.data?.status === 200 ? unviewedCountQuery.data.data.total : 0

  const notificationsData = notificationsQuery.data?.status === 200 ? notificationsQuery.data.data : null
  const notificationItems: readonly NotificationItem[] = notificationsData?.items ?? []
  const notificationTotal = notificationsData?.total ?? 0

  const announcementsData = myAnnouncementsQuery.data?.status === 200 ? myAnnouncementsQuery.data.data : null
  const announcementItems: readonly MyAnnouncementItem[] = announcementsData?.items ?? []
  const announcementTotal = announcementsData?.total ?? 0

  const handleMarkSingleRead = async (item: NotificationItem) => {
    if (item.read_at) {
      return
    }
    setFeedback(null)
    setMarkingId(item.id)
    try {
      await markReadMutation.mutateAsync({ ids: [item.id] })
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      if (error instanceof ApiError) {
        setFeedback({ status: 'danger', message: error.response.message || '标记已读失败，请稍后重试' })
      } else {
        setFeedback({ status: 'danger', message: '网络异常，标记已读失败' })
      }
    } finally {
      setMarkingId(null)
    }
  }

  const handleMarkAllRead = async () => {
    setFeedback(null)
    try {
      const response = await markReadMutation.mutateAsync({ all: true })
      const updatedCount = response.status === 200 ? response.data.updated_count : 0
      setFeedback({
        status: 'success',
        message: updatedCount > 0 ? `已将 ${formatNumber(updatedCount)} 条未读通知标为已读` : '当前没有未读通知',
      })
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      if (error instanceof ApiError) {
        setFeedback({ status: 'danger', message: error.response.message || '全部标为已读失败，请稍后重试' })
      } else {
        setFeedback({ status: 'danger', message: '网络异常，全部标为已读失败' })
      }
    }
  }

  const handleOpenNotificationLink = (item: NotificationItem, href: string) => {
    if (!item.read_at) {
      void markReadMutation.mutateAsync({ ids: [item.id] }).catch(() => undefined)
    }
    void router.navigate({ href })
  }

  const notificationColumns = useMemo<readonly ProTableColumn<NotificationItem>[]>(
    () => [
      {
        id: 'title',
        header: '通知内容',
        isRowHeader: true,
        cellClassName: 'min-w-[240px] max-w-[380px]',
        cell: (row) => {
          const isUnread = !row.read_at
          return (
            <div className="flex flex-col gap-0.5 py-0.5">
              <div className="flex items-center gap-2">
                {isUnread ? <span className="size-2 shrink-0 rounded-full bg-accent" aria-label="未读" /> : null}
                <span
                  className={`min-w-0 truncate text-sm ${isUnread ? 'font-semibold text-foreground' : 'font-medium text-muted'}`}
                  title={row.title}
                >
                  {row.title}
                </span>
                {isUnread ? <ProChip tone="accent">未读</ProChip> : <ProChip tone="default">已读</ProChip>}
              </div>
              <p className="truncate text-xs leading-5 text-muted" title={row.body}>
                {row.body}
              </p>
            </div>
          )
        },
      },
      {
        id: 'level',
        header: '级别',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => {
          const meta = NOTIFICATION_LEVEL_META[row.level]
          return <ProChip tone={meta.chipTone}>{meta.label}</ProChip>
        },
      },
      {
        id: 'created_at',
        header: '发送时间',
        cellClassName: 'whitespace-nowrap text-muted tabular-nums',
        cell: (row) => formatDateTime(row.created_at),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (row) => {
          const href = resolveNotificationLinkHref(row.link, workspace)
          const rowActions = []
          if (href) {
            rowActions.push({
              key: 'open',
              label: '查看详情',
              onPress: () => {
                handleOpenNotificationLink(row, href)
              },
            })
          }
          if (!row.read_at) {
            rowActions.push({
              key: 'mark-read',
              label: markingId === row.id ? '处理中…' : '标为已读',
              disabled: markReadMutation.isPending,
              onPress: () => {
                void handleMarkSingleRead(row)
              },
            })
          }
          if (rowActions.length === 0) {
            return <span className="text-xs whitespace-nowrap text-muted">{EMPTY_DISPLAY}</span>
          }
          return <ProRowActions items={rowActions} />
        },
      },
    ],
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [workspace, markingId, markReadMutation.isPending],
  )

  const announcementColumns = useMemo<readonly ProTableColumn<MyAnnouncementItem>[]>(
    () => [
      {
        id: 'title',
        header: '公告标题',
        isRowHeader: true,
        cellClassName: 'min-w-[240px] max-w-[380px]',
        cell: (row) => {
          const isUnviewed = !row.first_viewed_at
          return (
            <div className="flex flex-col gap-0.5 py-0.5">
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
                    void router.navigate({ href: getAnnouncementReadHref(row.source, row.version_id) })
                  }}
                  title={row.title}
                  className={`min-w-0 truncate rounded-sm text-left text-sm hover:text-link hover:underline focus-visible:outline-2 focus-visible:outline-accent ${
                    isUnviewed ? 'font-semibold text-foreground' : 'font-medium text-foreground'
                  }`}
                >
                  {row.title}
                </button>
                {row.version_no > 1 ? <ProChip tone="default">v{formatNumber(row.version_no)}</ProChip> : null}
                {row.enforced ? <ProChip tone="danger">强制</ProChip> : null}
              </div>
              {row.summary ? (
                <p className="truncate text-xs text-muted" title={row.summary}>
                  {row.summary}
                </p>
              ) : null}
            </div>
          )
        },
      },
      {
        id: 'source',
        header: '来源',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => (
          <ProChip tone={row.source === 'platform' ? 'accent' : 'default'}>
            {ANNOUNCEMENT_SOURCE_LABELS[row.source]}
          </ProChip>
        ),
      },
      {
        id: 'level',
        header: '级别',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => {
          const meta = NOTIFICATION_LEVEL_META[row.level]
          return <ProChip tone={meta.chipTone}>{meta.label}</ProChip>
        },
      },
      {
        id: 'read_status',
        header: '阅读状态',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => {
          const status = getAnnouncementReadStatus(row)
          return <ProChip tone={status.tone}>{status.label}</ProChip>
        },
      },
      {
        id: 'activated_at',
        header: '生效时间',
        cellClassName: 'whitespace-nowrap text-muted tabular-nums',
        cell: (row) => formatDateTime(row.activated_at),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (row) => (
          <Button
            size="sm"
            variant="ghost"
            className="shrink-0 whitespace-nowrap text-link"
            onPress={() => {
              void router.navigate({ href: getAnnouncementReadHref(row.source, row.version_id) })
            }}
          >
            <ExternalLink className="size-3.5" aria-hidden="true" />
            查看公告
          </Button>
        ),
      },
    ],
    [router],
  )

  const renderNotificationsPanel = () => (
    <div className="flex flex-col gap-3">
      <Card className="rounded-lg border border-separator bg-surface p-0">
        <Card.Content className="flex flex-row flex-wrap items-center justify-between gap-3 px-4 py-3">
          <div className="flex flex-wrap items-center gap-2">
            <div className="inline-flex rounded-md border border-separator bg-surface-secondary p-0.5">
              <button
                type="button"
                aria-pressed={notifStatus === NotificationListStatus.all}
                onClick={() => {
                  setNotifStatus(NotificationListStatus.all)
                  setNotifPage(1)
                }}
                className={`rounded-sm px-2.5 py-1 text-xs font-medium transition-colors focus-visible:outline-2 focus-visible:outline-accent motion-reduce:transition-none ${
                  notifStatus === NotificationListStatus.all
                    ? 'bg-surface text-foreground shadow-xs'
                    : 'text-muted hover:text-foreground'
                }`}
              >
                全部通知
              </button>
              <button
                type="button"
                aria-pressed={notifStatus === NotificationListStatus.unread}
                onClick={() => {
                  setNotifStatus(NotificationListStatus.unread)
                  setNotifPage(1)
                }}
                className={`rounded-sm px-2.5 py-1 text-xs font-medium tabular-nums transition-colors focus-visible:outline-2 focus-visible:outline-accent motion-reduce:transition-none ${
                  notifStatus === NotificationListStatus.unread
                    ? 'bg-surface text-foreground shadow-xs'
                    : 'text-muted hover:text-foreground'
                }`}
              >
                仅看未读{unreadNotifCount > 0 ? ` (${formatNumber(unreadNotifCount)})` : ''}
              </button>
            </div>

            <div className="flex items-center gap-1.5 text-xs text-muted">
              <label htmlFor="messages-notif-level">级别</label>
              <ProSelect
                id="messages-notif-level"
                aria-label="按通知级别筛选"
                fullWidth={false}
                className="w-32"
                value={notifLevel}
                onChange={(nextValue) => {
                  setNotifLevel(nextValue as '' | NotificationLevel)
                  setNotifPage(1)
                }}
                options={LEVEL_FILTER_OPTIONS.map((opt) => ({
                  value: opt.value,
                  label: opt.label,
                }))}
              />
            </div>
          </div>

          <div className="flex items-center gap-2">
            <Button
              size="sm"
              variant="outline"
              isDisabled={unreadNotifCount === 0 || markReadMutation.isPending}
              isPending={markReadMutation.isPending && markingId === null}
              onPress={() => {
                void handleMarkAllRead()
              }}
            >
              <CheckCheck className="size-3.5" aria-hidden="true" />
              全部标为已读
            </Button>
            <Button
              size="sm"
              variant="ghost"
              aria-label="刷新通知列表"
              onPress={() => {
                void notificationsQuery.refetch()
                void summaryQuery.refetch()
              }}
            >
              <RefreshCw className="size-3.5" aria-hidden="true" />
              刷新
            </Button>
          </div>
        </Card.Content>
      </Card>

      <ProTable
        title="站内通知"
        ariaLabel="站内通知列表"
        minTableWidthClassName="min-w-[760px]"
        columns={notificationColumns}
        data={notificationItems}
        getRowId={(row) => row.id}
        total={notificationTotal}
        totalLabel={(count) => `共 ${formatNumber(count)} 条通知`}
        isLoading={notificationsQuery.isPending}
        loadingText="正在加载站内通知…"
        isFetching={notificationsQuery.isFetching}
        errorMessage={notificationsQuery.isError ? '加载通知列表失败，请稍后重试' : null}
        onRefresh={() => {
          void notificationsQuery.refetch()
        }}
        pagination={{
          page: notifPage,
          pageSize: notifPageSize,
          total: notificationTotal,
          pageSizeOptions: MESSAGES_PAGE_SIZE_OPTIONS,
          onChange: (next) => {
            setNotifPage(next.page)
            setNotifPageSize(next.page_size)
          },
        }}
        emptyState={
          <p className="text-sm text-muted">
            {notifStatus === NotificationListStatus.unread ? '暂无未读通知' : '暂无通知记录'}
          </p>
        }
      />
    </div>
  )

  const renderAnnouncementsPanel = () => (
    <div className="flex flex-col gap-3">
      <Card className="rounded-lg border border-separator bg-surface p-0">
        <Card.Content className="flex flex-row flex-wrap items-center justify-between gap-3 px-4 py-3">
          <div className="flex flex-wrap items-center gap-2">
            <div className="inline-flex rounded-md border border-separator bg-surface-secondary p-0.5">
              <button
                type="button"
                aria-pressed={!unviewedOnly}
                onClick={() => {
                  setUnviewedOnly(false)
                  setAnnPage(1)
                }}
                className={`rounded-sm px-2.5 py-1 text-xs font-medium transition-colors focus-visible:outline-2 focus-visible:outline-accent motion-reduce:transition-none ${
                  !unviewedOnly ? 'bg-surface text-foreground shadow-xs' : 'text-muted hover:text-foreground'
                }`}
              >
                全部公告
              </button>
              <button
                type="button"
                aria-pressed={unviewedOnly}
                onClick={() => {
                  setUnviewedOnly(true)
                  setAnnPage(1)
                }}
                className={`rounded-sm px-2.5 py-1 text-xs font-medium tabular-nums transition-colors focus-visible:outline-2 focus-visible:outline-accent motion-reduce:transition-none ${
                  unviewedOnly ? 'bg-surface text-foreground shadow-xs' : 'text-muted hover:text-foreground'
                }`}
              >
                仅看未查看{unviewedAnnCount > 0 ? ` (${formatNumber(unviewedAnnCount)})` : ''}
              </button>
            </div>

            <div className="flex items-center gap-1.5 text-xs text-muted">
              <label htmlFor="messages-ann-level">级别</label>
              <ProSelect
                id="messages-ann-level"
                aria-label="按公告级别筛选"
                fullWidth={false}
                className="w-32"
                value={annLevel}
                onChange={(nextValue) => {
                  setAnnLevel(nextValue as '' | NotificationLevel)
                  setAnnPage(1)
                }}
                options={LEVEL_FILTER_OPTIONS.map((opt) => ({
                  value: opt.value,
                  label: opt.label,
                }))}
              />
            </div>
          </div>

          <Button
            size="sm"
            variant="ghost"
            aria-label="刷新我的公告"
            onPress={() => {
              void myAnnouncementsQuery.refetch()
              void unviewedCountQuery.refetch()
            }}
          >
            <RefreshCw className="size-3.5" aria-hidden="true" />
            刷新
          </Button>
        </Card.Content>
      </Card>

      <ProTable
        title="发给我的公告"
        ariaLabel="发给我的公告列表"
        minTableWidthClassName="min-w-[820px]"
        columns={announcementColumns}
        data={announcementItems}
        getRowId={(row) => `${row.source}:${row.version_id}`}
        total={announcementTotal}
        totalLabel={(count) => `共 ${formatNumber(count)} 条公告`}
        isLoading={myAnnouncementsQuery.isPending}
        loadingText="正在加载我的公告…"
        isFetching={myAnnouncementsQuery.isFetching}
        errorMessage={myAnnouncementsQuery.isError ? '加载我的公告失败，请稍后重试' : null}
        onRefresh={() => {
          void myAnnouncementsQuery.refetch()
        }}
        pagination={{
          page: annPage,
          pageSize: annPageSize,
          total: announcementTotal,
          pageSizeOptions: MESSAGES_PAGE_SIZE_OPTIONS,
          onChange: (next) => {
            setAnnPage(next.page)
            setAnnPageSize(next.page_size)
          },
        }}
        emptyState={<p className="text-sm text-muted">{unviewedOnly ? '暂无未查看公告' : '暂无发给您的公告'}</p>}
      />
    </div>
  )

  return (
    <div className="flex flex-col gap-3" data-testid="messages-center-page">
      <Card className="rounded-lg border border-separator bg-surface p-0">
        <Card.Content className="flex flex-row flex-wrap items-center justify-between gap-3 px-4 py-3.5">
          <div className="flex items-center gap-3">
            <span
              aria-hidden="true"
              className="flex size-9 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
            >
              <Bell className="size-4" />
            </span>
            <div className="flex flex-col gap-0.5">
              <h1 className="text-base font-semibold text-foreground">消息中心</h1>
              <p className="text-xs text-muted">
                {supportsAnnouncementsTab ? '集中查看站内通知与发给本人的系统公告' : '集中查看平台管理工作区的站内通知'}
              </p>
            </div>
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
              aria-label="关闭消息中心提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      {supportsAnnouncementsTab ? (
        <Tabs
          selectedKey={currentTab}
          onSelectionChange={(key) => {
            const nextTab: MessagesTab = key === 'announcements' ? 'announcements' : 'notifications'
            onTabChange?.(nextTab)
          }}
        >
          <Tabs.ListContainer>
            <Tabs.List aria-label="消息中心页签">
              <Tabs.Tab id="notifications">
                <span className="inline-flex items-center gap-1.5">
                  <Bell className="size-3.5" aria-hidden="true" />
                  <span>通知</span>
                  {unreadNotifCount > 0 ? (
                    <span className="rounded-sm border border-danger-border bg-danger-soft px-1.5 py-0.5 text-[11px] font-semibold text-danger-soft-foreground tabular-nums">
                      {formatNumber(unreadNotifCount)}
                    </span>
                  ) : null}
                </span>
                <Tabs.Indicator />
              </Tabs.Tab>
              <Tabs.Tab id="announcements">
                <span className="inline-flex items-center gap-1.5">
                  <Megaphone className="size-3.5" aria-hidden="true" />
                  <span>公告</span>
                  {unviewedAnnCount > 0 ? (
                    <span className="rounded-sm border border-warning-border bg-warning-soft px-1.5 py-0.5 text-[11px] font-semibold text-warning-soft-foreground tabular-nums">
                      {formatNumber(unviewedAnnCount)}
                    </span>
                  ) : null}
                </span>
                <Tabs.Indicator />
              </Tabs.Tab>
            </Tabs.List>
          </Tabs.ListContainer>
          <Tabs.Panel id="notifications" className="pt-3">
            {renderNotificationsPanel()}
          </Tabs.Panel>
          <Tabs.Panel id="announcements" className="pt-3">
            {renderAnnouncementsPanel()}
          </Tabs.Panel>
        </Tabs>
      ) : (
        renderNotificationsPanel()
      )}
    </div>
  )
}
