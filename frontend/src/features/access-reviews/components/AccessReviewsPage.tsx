import { Alert, AlertDialog, Button, CloseButton, Input } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { ClipboardCheck, Plus } from 'lucide-react'
import { useCallback, useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  AccessReviewCampaignStatus,
  AccessReviewTriggerMode,
  type AccessReviewCampaignListItem,
} from '@/api/generated/model'
import { Can, hasPermission } from '@/components/common/Can'
import { ProChip, ProRowActions, ProStatusDot, type ProRowActionItem } from '@/components/common/ProChip'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { QueryFilter, type QueryFilterItem } from '@/components/common/QueryFilter'
import { AccessReviewDetailModal } from '@/features/access-reviews/components/AccessReviewDetailModal'
import { CreateAccessReviewModal } from '@/features/access-reviews/components/CreateAccessReviewModal'
import {
  ACCESS_REVIEW_CAMPAIGN_STATUS_META,
  ACCESS_REVIEW_DEFAULT_PAGE,
  ACCESS_REVIEW_PAGE_SIZE_OPTIONS,
  ACCESS_REVIEW_PERMISSIONS,
  ACCESS_REVIEW_TRIGGER_MODE_LABELS,
  resolveAccessReviewError,
} from '@/features/access-reviews/constants'
import {
  getListAccessReviewCampaignsQueryKey,
  useAccessReviewCampaignsQuery,
  useCancelAccessReviewCampaign,
} from '@/features/access-reviews/hooks'
import {
  toListAccessReviewCampaignsApiParams,
  type AccessReviewsSearchParams,
} from '@/features/access-reviews/utils/search-params'
import { formatDateTime, formatNumber, formatPercent } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AccessReviewsPageProps {
  search: AccessReviewsSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: AccessReviewsSearchParams) => void
}

const STATUS_FILTER_OPTIONS: readonly ProSelectOption[] = [
  { value: '', label: '全部状态' },
  { value: AccessReviewCampaignStatus.in_progress, label: '复核中' },
  { value: AccessReviewCampaignStatus.completed, label: '已完成' },
  { value: AccessReviewCampaignStatus.cancelled, label: '已取消' },
]

const TRIGGER_MODE_FILTER_OPTIONS: readonly ProSelectOption[] = [
  { value: '', label: '全部触发方式' },
  { value: AccessReviewTriggerMode.scheduled, label: '定时生成' },
  { value: AccessReviewTriggerMode.manual, label: '手动发起' },
]

interface AccessReviewsFilterBarProps {
  search: AccessReviewsSearchParams
  isSubmitting: boolean
  onApply: (next: AccessReviewsSearchParams) => void
  onReset: () => void
}

function AccessReviewsFilterBar({ search, isSubmitting, onApply, onReset }: AccessReviewsFilterBarProps) {
  const [draftKeyword, setDraftKeyword] = useState(search.keyword ?? '')
  const [draftStatus, setDraftStatus] = useState<string>(search.status ?? '')
  const [draftTriggerMode, setDraftTriggerMode] = useState<string>(search.trigger_mode ?? '')

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'keyword',
        label: '关键字',
        htmlFor: 'filter-ar-keyword',
        className: 'min-w-[200px]',
        content: (
          <Input
            id="filter-ar-keyword"
            value={draftKeyword}
            onChange={(event) => {
              setDraftKeyword(event.target.value)
            }}
            placeholder="周期编码 / 批次标题"
            className="h-8 text-xs"
          />
        ),
      },
      {
        key: 'status',
        label: '批次状态',
        htmlFor: 'filter-ar-status',
        className: 'min-w-[144px]',
        content: (
          <ProSelect
            id="filter-ar-status"
            aria-label="筛选批次状态"
            size="sm"
            value={draftStatus}
            options={STATUS_FILTER_OPTIONS}
            onChange={setDraftStatus}
          />
        ),
      },
      {
        key: 'trigger_mode',
        label: '触发方式',
        htmlFor: 'filter-ar-trigger-mode',
        className: 'min-w-[148px]',
        content: (
          <ProSelect
            id="filter-ar-trigger-mode"
            aria-label="筛选触发方式"
            size="sm"
            value={draftTriggerMode}
            options={TRIGGER_MODE_FILTER_OPTIONS}
            onChange={setDraftTriggerMode}
          />
        ),
      },
    ],
    [draftKeyword, draftStatus, draftTriggerMode],
  )

  return (
    <QueryFilter
      ariaLabel="权限复核批次筛选条件"
      items={filterItems}
      defaultVisibleCount={3}
      isSubmitting={isSubmitting}
      onSearch={() => {
        const kw = draftKeyword.trim()
        const status =
          draftStatus === AccessReviewCampaignStatus.in_progress ||
          draftStatus === AccessReviewCampaignStatus.completed ||
          draftStatus === AccessReviewCampaignStatus.cancelled
            ? draftStatus
            : undefined
        const triggerMode =
          draftTriggerMode === AccessReviewTriggerMode.scheduled || draftTriggerMode === AccessReviewTriggerMode.manual
            ? draftTriggerMode
            : undefined

        onApply({
          page: ACCESS_REVIEW_DEFAULT_PAGE,
          page_size: search.page_size,
          ...(search.campaign_id ? { campaign_id: search.campaign_id } : {}),
          ...(kw ? { keyword: kw } : {}),
          ...(status ? { status } : {}),
          ...(triggerMode ? { trigger_mode: triggerMode } : {}),
        })
      }}
      onReset={() => {
        setDraftKeyword('')
        setDraftStatus('')
        setDraftTriggerMode('')
        onReset()
      }}
    />
  )
}

export function AccessReviewsPage({
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
}: AccessReviewsPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canManage = hasPermission(permissions, ACCESS_REVIEW_PERMISSIONS.manage)

  const [isCreateOpen, setIsCreateOpen] = useState(false)
  const [selectedCampaignId, setSelectedCampaignId] = useState<string | null>(null)
  const [cancelTarget, setCancelTarget] = useState<AccessReviewCampaignListItem | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const activeCampaignId = selectedCampaignId ?? search.campaign_id ?? null

  const apiParams = useMemo(() => toListAccessReviewCampaignsApiParams(search), [search])
  const listQuery = useAccessReviewCampaignsQuery(apiParams, sessionManager)
  const cancelMutation = useCancelAccessReviewCampaign()

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: AccessReviewCampaignListItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? search.page_size

  const refreshCampaigns = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey: getListAccessReviewCampaignsQueryKey() })
  }, [queryClient])

  const handleCloseDetail = useCallback(() => {
    setSelectedCampaignId(null)
    if (search.campaign_id) {
      const nextSearch: AccessReviewsSearchParams = {
        page: search.page,
        page_size: search.page_size,
        ...(search.keyword ? { keyword: search.keyword } : {}),
        ...(search.status ? { status: search.status } : {}),
        ...(search.trigger_mode ? { trigger_mode: search.trigger_mode } : {}),
      }
      onSearchChange(nextSearch)
    }
  }, [onSearchChange, search])

  const handleConfirmCancel = async () => {
    if (!cancelTarget) {
      return
    }
    try {
      const response = await cancelMutation.mutateAsync({
        campaignId: cancelTarget.campaign_id,
        data: { expected_version: cancelTarget.version },
      })
      if (response.status === 200) {
        const title = cancelTarget.title
        setCancelTarget(null)
        setFeedback({ status: 'success', message: `已取消权限复核批次「${title}」` })
        await refreshCampaigns()
      }
    } catch (error) {
      setCancelTarget(null)
      setFeedback({
        status: 'danger',
        message: resolveAccessReviewError(error, '取消复核批次失败，请刷新后重试'),
      })
      await refreshCampaigns()
    }
  }

  const columns = useMemo<readonly ProTableColumn<AccessReviewCampaignListItem>[]>(
    () => [
      {
        id: 'period_code',
        header: '周期编码',
        isRowHeader: true,
        headerClassName: 'whitespace-nowrap min-w-[116px]',
        cellClassName: 'whitespace-nowrap font-mono text-xs font-medium text-foreground tabular-nums',
        cell: (row) => row.period_code,
      },
      {
        id: 'title',
        header: '复核批次标题',
        headerClassName: 'whitespace-nowrap min-w-[200px]',
        cellClassName: 'min-w-[200px] max-w-[280px]',
        cell: (row) => (
          <span className="block truncate font-medium text-foreground" title={row.title}>
            {row.title}
          </span>
        ),
      },
      {
        id: 'trigger_mode',
        header: '触发方式',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => (
          <ProChip tone={row.trigger_mode === AccessReviewTriggerMode.scheduled ? 'accent' : 'default'}>
            {ACCESS_REVIEW_TRIGGER_MODE_LABELS[row.trigger_mode]}
          </ProChip>
        ),
      },
      {
        id: 'progress',
        header: '复核进度',
        headerClassName: 'whitespace-nowrap min-w-[148px]',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => {
          const ratio = row.total_items > 0 ? Math.min(1, row.decided_items / row.total_items) : 1
          return (
            <div className="flex items-center gap-2 tabular-nums">
              <span className="text-xs font-medium text-foreground">
                {formatNumber(row.decided_items)} / {formatNumber(row.total_items)}
              </span>
              <span className="text-xs text-muted">（{formatPercent(ratio)}）</span>
            </div>
          )
        },
      },
      {
        id: 'status',
        header: '状态',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => {
          const meta = ACCESS_REVIEW_CAMPAIGN_STATUS_META[row.status]
          return (
            <div className="inline-flex items-center gap-1.5">
              <ProStatusDot tone={meta.dotTone} label="" />
              <ProChip tone={meta.chipTone}>{meta.label}</ProChip>
            </div>
          )
        },
      },
      {
        id: 'created_by',
        header: '发起人',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-foreground',
        cell: (row) => row.created_by_display_name ?? '系统定时任务',
      },
      {
        id: 'created_at',
        header: '发起时间',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-xs text-muted tabular-nums',
        cell: (row) => formatDateTime(row.created_at),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => {
          const actions: ProRowActionItem[] = [
            {
              key: 'view',
              label: row.status === AccessReviewCampaignStatus.in_progress ? '查看复核' : '查看明细',
              onPress: () => {
                setSelectedCampaignId(row.campaign_id)
              },
            },
          ]
          if (canManage && row.status === AccessReviewCampaignStatus.in_progress) {
            actions.push({
              key: 'cancel',
              label: '取消批次',
              tone: 'danger',
              onPress: () => {
                setCancelTarget(row)
              },
            })
          }
          return <ProRowActions items={actions} />
        },
      },
    ],
    [canManage],
  )

  const filterSignature = `${search.keyword ?? ''}|${search.status ?? ''}|${search.trigger_mode ?? ''}`

  return (
    <div className="flex flex-col gap-3">
      <AccessReviewsFilterBar
        key={filterSignature}
        search={search}
        isSubmitting={listQuery.isFetching}
        onApply={(next) => {
          setFeedback(null)
          onSearchChange(next)
        }}
        onReset={() => {
          setFeedback(null)
          onSearchChange({
            page: ACCESS_REVIEW_DEFAULT_PAGE,
            page_size: search.page_size,
          })
        }}
      />

      {feedback ? (
        <div role="status">
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭操作提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="季度权限复核"
        description="按季度或专项发起权限复核快照，部门负责人核实保留或收回权限；长期未登录成员关系由系统定期自动停用"
        ariaLabel="权限复核批次列表"
        minTableWidthClassName="min-w-[960px]"
        columns={columns}
        data={items}
        getRowId={(row) => row.campaign_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 个复核批次`}
        isLoading={listQuery.isPending}
        loadingText="正在加载权限复核批次…"
        isFetching={listQuery.isFetching}
        errorMessage={listQuery.isError ? '加载权限复核批次失败，请重试' : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        primaryActions={
          <Can permission={ACCESS_REVIEW_PERMISSIONS.manage} sessionManager={sessionManager}>
            <Button
              type="button"
              size="sm"
              variant="primary"
              onPress={() => {
                setIsCreateOpen(true)
              }}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              发起权限复核
            </Button>
          </Can>
        }
        pagination={{
          page: search.page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: ACCESS_REVIEW_PAGE_SIZE_OPTIONS,
          onChange: (next) => {
            onSearchChange({
              ...search,
              page: next.page,
              page_size: next.page_size,
            })
          },
        }}
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
            <ClipboardCheck className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无权限复核批次</p>
            <p className="text-xs text-muted">
              系统将在每季度首日自动发起例行权限复核，也可由管理员点击右上角「发起权限复核」手动启动。
            </p>
          </div>
        }
      />

      <CreateAccessReviewModal
        isOpen={isCreateOpen}
        onClose={() => {
          setIsCreateOpen(false)
        }}
        onCreated={(campaign) => {
          setIsCreateOpen(false)
          setFeedback({
            status: 'success',
            message: `已发起权限复核批次「${campaign.title}」（共 ${formatNumber(campaign.total_items)} 条授权快照）`,
          })
          setSelectedCampaignId(campaign.campaign_id)
          void refreshCampaigns()
        }}
      />

      <AccessReviewDetailModal
        campaignId={activeCampaignId}
        sessionManager={sessionManager}
        onClose={handleCloseDetail}
        onChanged={() => {
          void refreshCampaigns()
        }}
      />

      <AlertDialog.Backdrop
        isOpen={cancelTarget !== null}
        onOpenChange={(open) => {
          if (!open) {
            setCancelTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px] rounded-lg">
            <AlertDialog.Header>
              <AlertDialog.Icon status="danger" />
              <AlertDialog.Heading>确认取消该复核批次？</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body>
              <p className="text-sm text-foreground">
                取消后，批次「{cancelTarget?.title}
                」中尚未复核的条目将无法继续确认或收回；此前已执行的收回决定不会回滚。
              </p>
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                isDisabled={cancelMutation.isPending}
                onPress={() => {
                  setCancelTarget(null)
                }}
              >
                保留批次
              </Button>
              <Button
                type="button"
                size="sm"
                variant="danger"
                isPending={cancelMutation.isPending}
                onPress={() => {
                  void handleConfirmCancel()
                }}
              >
                确认取消批次
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </div>
  )
}
