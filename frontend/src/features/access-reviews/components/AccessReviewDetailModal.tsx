import { Alert, Button, CloseButton, Label, Meter, Modal, Spinner, TextArea } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { CheckCircle2, ClipboardCheck, ShieldAlert } from 'lucide-react'
import { useCallback, useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  AccessReviewCampaignStatus,
  AccessReviewDecision,
  AccessReviewGrantKind,
  DecideAccessReviewItemRequestDecision,
  type AccessReviewItemView,
} from '@/api/generated/model'
import { hasPermission } from '@/components/common/Can'
import { FormField } from '@/components/common/FormField'
import { ProChip, ProRowActions, ProStatusDot, type ProRowActionItem } from '@/components/common/ProChip'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import {
  ACCESS_REVIEW_CAMPAIGN_STATUS_META,
  ACCESS_REVIEW_DECISION_META,
  ACCESS_REVIEW_GRANT_KIND_LABELS,
  ACCESS_REVIEW_PERMISSIONS,
  ACCESS_REVIEW_TRIGGER_MODE_LABELS,
  getSubjectTypeLabel,
  resolveAccessReviewError,
} from '@/features/access-reviews/constants'
import {
  getGetAccessReviewCampaignQueryKey,
  getListAccessReviewCampaignsQueryKey,
  getListAccessReviewItemsQueryKey,
  useAccessReviewCampaignDetailQuery,
  useAccessReviewItemsQuery,
  useDecideAccessReviewItem,
} from '@/features/access-reviews/hooks'
import { EMPTY_DISPLAY, formatDateTime, formatNumber, formatPercent } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AccessReviewDetailModalProps {
  campaignId: string | null
  sessionManager?: SessionManager
  onClose: () => void
  onChanged?: () => void
}

interface PendingDecisionAction {
  item: AccessReviewItemView
  decision: DecideAccessReviewItemRequestDecision
}

const DECISION_FILTER_OPTIONS: readonly ProSelectOption[] = [
  { value: '', label: '全部复核状态' },
  { value: AccessReviewDecision.pending, label: '待复核' },
  { value: AccessReviewDecision.retain, label: '已保留' },
  { value: AccessReviewDecision.revoke, label: '已收回' },
]

const GRANT_KIND_FILTER_OPTIONS: readonly ProSelectOption[] = [
  { value: '', label: '全部授权来源' },
  { value: AccessReviewGrantKind.role_assignment, label: '角色授权' },
  { value: AccessReviewGrantKind.group_membership, label: '用户组成员' },
  { value: AccessReviewGrantKind.direct_grant, label: '直接授权' },
]

const DETAIL_PAGE_SIZE_OPTIONS = [10, 20, 50] as const

interface DecideConfirmDialogProps {
  action: PendingDecisionAction | null
  isPending: boolean
  errorMessage: string | null
  onCancel: () => void
  onConfirm: (note: string) => void
}

function DecideConfirmDialogContent({
  action,
  isPending,
  errorMessage,
  onCancel,
  onConfirm,
}: Omit<DecideConfirmDialogProps, 'action'> & { action: PendingDecisionAction }) {
  const [note, setNote] = useState('')
  const isRevoke = action.decision === DecideAccessReviewItemRequestDecision.revoke

  return (
    <>
      <Modal.Header className="shrink-0">
        <Modal.Icon
          className={
            isRevoke ? 'bg-danger-soft text-danger-soft-foreground' : 'bg-success-soft text-success-soft-foreground'
          }
        >
          {isRevoke ? (
            <ShieldAlert className="size-5" aria-hidden="true" />
          ) : (
            <CheckCircle2 className="size-5" aria-hidden="true" />
          )}
        </Modal.Icon>
        <Modal.Heading>{isRevoke ? '确认收回该权限条目' : '确认保留该权限条目'}</Modal.Heading>
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3.5 overflow-y-auto overscroll-contain">
        <div className="rounded-md border border-separator bg-surface-secondary p-3 text-xs">
          <dl className="grid grid-cols-[76px_minmax(0,1fr)] gap-y-1.5">
            <dt className="text-muted">授权主体</dt>
            <dd className="font-medium text-foreground">
              {action.item.subject_display_name}（{getSubjectTypeLabel(action.item.subject_type)}）
            </dd>
            <dt className="text-muted">生效部门</dt>
            <dd className="text-foreground">{action.item.department_name}</dd>
            <dt className="text-muted">授权来源</dt>
            <dd className="text-foreground">{ACCESS_REVIEW_GRANT_KIND_LABELS[action.item.grant_kind]}</dd>
            <dt className="text-muted">授权内容</dt>
            <dd className="break-words text-foreground">{action.item.grant_label}</dd>
          </dl>
        </div>

        {isRevoke ? (
          <Alert status="warning">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>
                确认收回后将立即删除该主体的底层授权记录并使新权限生效；若目标为租户最后一名可用管理员的内置管理员角色，系统将自动拦截。
              </Alert.Description>
            </Alert.Content>
          </Alert>
        ) : (
          <p className="text-xs text-muted">确认保留后将记录本次复核留痕，不改变该主体当前的有效权限。</p>
        )}

        {errorMessage ? (
          <div role="alert">
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Description>{errorMessage}</Alert.Description>
              </Alert.Content>
            </Alert>
          </div>
        ) : null}

        <FormField
          htmlFor="access-review-decision-note"
          label="复核备注"
          description="可选，最多 200 字，记录保留理由或收回说明以便审计留痕"
        >
          <TextArea
            id="access-review-decision-note"
            rows={2}
            maxLength={200}
            value={note}
            disabled={isPending}
            placeholder={isRevoke ? '例如：岗位已调整，不再需要该部门权限' : '例如：本季度仍负责对应业务，核实保留'}
            onChange={(event) => {
              setNote(event.target.value)
            }}
          />
        </FormField>
      </Modal.Body>

      <Modal.Footer className="shrink-0">
        <Button type="button" size="sm" variant="outline" isDisabled={isPending} onPress={onCancel}>
          取消
        </Button>
        <Button
          type="button"
          size="sm"
          variant={isRevoke ? 'danger' : 'primary'}
          isPending={isPending}
          onPress={() => {
            onConfirm(note.trim())
          }}
        >
          {isRevoke ? '确认收回权限' : '确认保留权限'}
        </Button>
      </Modal.Footer>
    </>
  )
}

function DecideConfirmDialog(props: DecideConfirmDialogProps) {
  const { action, onCancel } = props
  return (
    <Modal.Backdrop
      isOpen={action !== null}
      onOpenChange={(open) => {
        if (!open) {
          onCancel()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[480px] flex-col overflow-hidden rounded-lg">
          {action !== null ? (
            <DecideConfirmDialogContent key={`${action.item.item_id}-${action.decision}`} {...props} action={action} />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

function AccessReviewDetailModalContent({
  campaignId,
  sessionManager = defaultSessionManager,
  onClose,
  onChanged,
}: Omit<AccessReviewDetailModalProps, 'campaignId'> & { campaignId: string }) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canDecide = hasPermission(permissions, ACCESS_REVIEW_PERMISSIONS.decide)

  const [decisionFilter, setDecisionFilter] = useState<string>('')
  const [grantKindFilter, setGrantKindFilter] = useState<string>('')
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [pendingAction, setPendingAction] = useState<PendingDecisionAction | null>(null)
  const [decideError, setDecideError] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const itemsParams = useMemo(() => {
    const decision =
      decisionFilter === AccessReviewDecision.pending ||
      decisionFilter === AccessReviewDecision.retain ||
      decisionFilter === AccessReviewDecision.revoke
        ? decisionFilter
        : undefined
    const grantKind =
      grantKindFilter === AccessReviewGrantKind.role_assignment ||
      grantKindFilter === AccessReviewGrantKind.group_membership ||
      grantKindFilter === AccessReviewGrantKind.direct_grant
        ? grantKindFilter
        : undefined
    return {
      ...(decision ? { decision } : {}),
      ...(grantKind ? { grant_kind: grantKind } : {}),
      page,
      page_size: pageSize,
    }
  }, [decisionFilter, grantKindFilter, page, pageSize])

  const detailQuery = useAccessReviewCampaignDetailQuery(campaignId, sessionManager)
  const itemsQuery = useAccessReviewItemsQuery(campaignId, itemsParams, sessionManager)
  const decideMutation = useDecideAccessReviewItem()

  const detail = detailQuery.data?.status === 200 ? detailQuery.data.data : undefined
  const itemsData = itemsQuery.data?.status === 200 ? itemsQuery.data.data : undefined
  const items = itemsData?.items ?? []
  const total = itemsData?.total ?? 0

  const progressRatio = detail && detail.total_items > 0 ? Math.min(1, detail.decided_items / detail.total_items) : 1
  const progressPercent = Math.round(progressRatio * 100)

  const invalidateAll = useCallback(async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: getGetAccessReviewCampaignQueryKey(campaignId) }),
      queryClient.invalidateQueries({ queryKey: getListAccessReviewItemsQueryKey(campaignId) }),
      queryClient.invalidateQueries({ queryKey: getListAccessReviewCampaignsQueryKey() }),
    ])
    onChanged?.()
  }, [campaignId, onChanged, queryClient])

  const handleConfirmDecision = async (note: string) => {
    if (!pendingAction) {
      return
    }
    setDecideError(null)
    try {
      const response = await decideMutation.mutateAsync({
        campaignId,
        itemId: pendingAction.item.item_id,
        data: {
          decision: pendingAction.decision,
          note: note || null,
        },
      })
      if (response.status === 200) {
        const isRevoke = pendingAction.decision === DecideAccessReviewItemRequestDecision.revoke
        const subjectName = pendingAction.item.subject_display_name
        setPendingAction(null)
        setFeedback({
          status: 'success',
          message: isRevoke ? `已收回「${subjectName}」的对应权限` : `已确认保留「${subjectName}」的对应权限`,
        })
        await invalidateAll()
      }
    } catch (error) {
      setDecideError(resolveAccessReviewError(error, '提交复核决定失败，请稍后重试'))
    }
  }

  const columns = useMemo<readonly ProTableColumn<AccessReviewItemView>[]>(
    () => [
      {
        id: 'subject',
        header: '被复核主体',
        isRowHeader: true,
        headerClassName: 'whitespace-nowrap min-w-[160px]',
        cellClassName: 'min-w-[160px]',
        cell: (item) => (
          <div className="flex items-center gap-1.5 whitespace-nowrap">
            <span className="font-medium text-foreground">{item.subject_display_name}</span>
            <ProChip tone={item.subject_type === 'service' ? 'accent' : 'default'}>
              {getSubjectTypeLabel(item.subject_type)}
            </ProChip>
          </div>
        ),
      },
      {
        id: 'department_name',
        header: '生效部门域',
        headerClassName: 'whitespace-nowrap min-w-[120px]',
        cellClassName: 'whitespace-nowrap text-foreground',
        cell: (item) => item.department_name,
      },
      {
        id: 'grant_kind',
        header: '授权来源',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => <ProChip tone="accent">{ACCESS_REVIEW_GRANT_KIND_LABELS[item.grant_kind]}</ProChip>,
      },
      {
        id: 'grant_label',
        header: '授权内容',
        headerClassName: 'whitespace-nowrap min-w-[180px]',
        cellClassName: 'min-w-[180px] max-w-[260px]',
        cell: (item) => (
          <span className="block truncate text-foreground" title={item.grant_label}>
            {item.grant_label}
          </span>
        ),
      },
      {
        id: 'decision',
        header: '复核结果',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => {
          const meta = ACCESS_REVIEW_DECISION_META[item.decision]
          return (
            <div className="inline-flex items-center gap-1.5">
              <ProStatusDot tone={meta.dotTone} label="" />
              <ProChip tone={meta.chipTone}>{meta.label}</ProChip>
            </div>
          )
        },
      },
      {
        id: 'decision_meta',
        header: '复核人 / 备注',
        headerClassName: 'whitespace-nowrap min-w-[180px]',
        cellClassName: 'min-w-[180px] max-w-[240px] text-xs text-muted',
        cell: (item) => {
          if (item.decision === AccessReviewDecision.pending) {
            return EMPTY_DISPLAY
          }
          const reviewer = item.decided_by_display_name ?? '系统自动保底'
          const detailText = item.decision_note ? `${reviewer}：${item.decision_note}` : reviewer
          return (
            <span className="block truncate" title={detailText}>
              {detailText}
            </span>
          )
        },
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => {
          if (item.decision !== AccessReviewDecision.pending) {
            return (
              <span className="text-xs text-muted tabular-nums">
                {formatDateTime(item.decided_at, { emptyText: '已处理' })}
              </span>
            )
          }
          if (!detail || detail.status !== AccessReviewCampaignStatus.in_progress) {
            return <span className="text-xs text-muted">批次已结束</span>
          }
          if (!canDecide) {
            return <span className="text-xs text-muted">仅查看</span>
          }
          if (!item.can_decide) {
            return (
              <span className="text-xs text-muted" title="不能复核本人的权限条目">
                不可自审
              </span>
            )
          }
          const actions: ProRowActionItem[] = [
            {
              key: 'retain',
              label: '保留',
              onPress: () => {
                setDecideError(null)
                setPendingAction({ item, decision: DecideAccessReviewItemRequestDecision.retain })
              },
            },
            {
              key: 'revoke',
              label: '收回',
              tone: 'danger',
              onPress: () => {
                setDecideError(null)
                setPendingAction({ item, decision: DecideAccessReviewItemRequestDecision.revoke })
              },
            },
          ]
          return <ProRowActions items={actions} />
        },
      },
    ],
    [canDecide, detail],
  )

  const statusMeta = detail ? ACCESS_REVIEW_CAMPAIGN_STATUS_META[detail.status] : null

  return (
    <>
      <Modal.Header className="shrink-0">
        <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
          <ClipboardCheck className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <Modal.Heading className="truncate">{detail ? detail.title : '权限复核批次详情'}</Modal.Heading>
          {detail ? (
            <div className="flex flex-wrap items-center gap-2 text-xs text-muted">
              <span className="font-mono tabular-nums">{detail.period_code}</span>
              <span>·</span>
              <span>{ACCESS_REVIEW_TRIGGER_MODE_LABELS[detail.trigger_mode]}</span>
              {statusMeta ? (
                <>
                  <span>·</span>
                  <ProChip tone={statusMeta.chipTone}>{statusMeta.label}</ProChip>
                </>
              ) : null}
            </div>
          ) : null}
        </div>
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3.5 overflow-y-auto overscroll-contain">
        {detailQuery.isPending ? (
          <div className="flex items-center gap-2 py-4 text-xs text-muted">
            <Spinner size="sm" />
            <span>正在加载批次详情…</span>
          </div>
        ) : detailQuery.isError ? (
          <div role="alert">
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Description>加载复核批次详情失败，请关闭后重试。</Alert.Description>
              </Alert.Content>
            </Alert>
          </div>
        ) : detail ? (
          <div className="flex flex-col gap-3 rounded-lg border border-separator bg-surface-secondary p-3.5">
            <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
              <div className="flex flex-col gap-0.5 rounded-md border border-separator bg-surface px-3 py-2">
                <span className="text-xs text-muted">总进度</span>
                <span
                  data-testid="review-detail-progress"
                  className="text-sm font-semibold text-foreground tabular-nums"
                >
                  {formatNumber(detail.decided_items)} / {formatNumber(detail.total_items)}
                </span>
              </div>
              <div className="flex flex-col gap-0.5 rounded-md border border-separator bg-surface px-3 py-2">
                <span className="text-xs text-muted">管辖内待复核</span>
                <span className="text-sm font-semibold text-warning-soft-foreground tabular-nums">
                  {formatNumber(detail.visible_pending_items)}
                </span>
              </div>
              <div className="flex flex-col gap-0.5 rounded-md border border-separator bg-surface px-3 py-2">
                <span className="text-xs text-muted">管辖内已保留</span>
                <span className="text-sm font-semibold text-success-soft-foreground tabular-nums">
                  {formatNumber(detail.visible_retained_items)}
                </span>
              </div>
              <div className="flex flex-col gap-0.5 rounded-md border border-separator bg-surface px-3 py-2">
                <span className="text-xs text-muted">管辖内已收回</span>
                <span className="text-sm font-semibold text-danger-soft-foreground tabular-nums">
                  {formatNumber(detail.visible_revoked_items)}
                </span>
              </div>
            </div>

            <Meter
              aria-label="批次复核完成进度"
              color={detail.status === AccessReviewCampaignStatus.completed ? 'success' : 'accent'}
              size="sm"
              value={progressPercent}
              valueLabel={formatPercent(progressRatio)}
              className="w-full"
            >
              <div className="flex items-center justify-between text-xs">
                <Label className="text-xs text-muted">
                  发起时间：{formatDateTime(detail.created_at)}
                  {detail.completed_at ? ` · 完成时间：${formatDateTime(detail.completed_at)}` : ''}
                </Label>
                <Meter.Output className="font-medium text-foreground tabular-nums" />
              </div>
              <Meter.Track className="rounded-xs">
                <Meter.Fill className="rounded-xs" />
              </Meter.Track>
            </Meter>
          </div>
        ) : null}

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

        <div className="flex flex-wrap items-center gap-2.5">
          <div className="w-[156px]">
            <ProSelect
              id="review-items-decision-filter"
              aria-label="按复核状态筛选"
              size="sm"
              value={decisionFilter}
              options={DECISION_FILTER_OPTIONS}
              onChange={(next) => {
                setDecisionFilter(next)
                setPage(1)
              }}
            />
          </div>
          <div className="w-[156px]">
            <ProSelect
              id="review-items-grant-kind-filter"
              aria-label="按授权来源筛选"
              size="sm"
              value={grantKindFilter}
              options={GRANT_KIND_FILTER_OPTIONS}
              onChange={(next) => {
                setGrantKindFilter(next)
                setPage(1)
              }}
            />
          </div>
        </div>

        <ProTable
          title="复核条目清单"
          description="按您的部门管理范围展示可复核的授权快照；禁止复核本人的权限条目"
          ariaLabel="权限复核明细清单"
          minTableWidthClassName="min-w-[820px]"
          columns={columns}
          data={items}
          getRowId={(row) => row.item_id}
          totalLabel={(count) => `共 ${formatNumber(count)} 条`}
          isLoading={itemsQuery.isPending}
          loadingText="正在加载复核条目…"
          isFetching={itemsQuery.isFetching}
          errorMessage={itemsQuery.isError ? '加载复核条目失败，请重试' : null}
          onRefresh={() => {
            void detailQuery.refetch()
            void itemsQuery.refetch()
          }}
          pagination={{
            page,
            pageSize,
            total,
            pageSizeOptions: DETAIL_PAGE_SIZE_OPTIONS,
            onChange: (next) => {
              setPage(next.page)
              setPageSize(next.page_size)
            },
          }}
          emptyState={
            <div className="flex flex-col items-center justify-center gap-1.5 py-4 text-center">
              <ClipboardCheck className="size-7 text-muted" aria-hidden="true" />
              <p className="text-sm font-medium text-foreground">当前筛选条件下暂无复核条目</p>
              <p className="text-xs text-muted">可切换复核状态或授权来源查看其他条目。</p>
            </div>
          }
        />
      </Modal.Body>

      <Modal.Footer className="shrink-0">
        <Button type="button" size="sm" variant="outline" onPress={onClose}>
          关闭
        </Button>
      </Modal.Footer>

      <DecideConfirmDialog
        action={pendingAction}
        isPending={decideMutation.isPending}
        errorMessage={decideError}
        onCancel={() => {
          setPendingAction(null)
          setDecideError(null)
        }}
        onConfirm={(note) => {
          void handleConfirmDecision(note)
        }}
      />
    </>
  )
}

export function AccessReviewDetailModal(props: AccessReviewDetailModalProps) {
  const { campaignId, onClose } = props
  return (
    <Modal.Backdrop
      isOpen={campaignId !== null}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[880px] flex-col overflow-hidden rounded-lg">
          {campaignId !== null ? (
            <AccessReviewDetailModalContent key={campaignId} {...props} campaignId={campaignId} />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
