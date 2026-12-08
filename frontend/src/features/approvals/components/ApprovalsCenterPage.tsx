import { Alert, Button, Card, CloseButton, Tabs } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Download, ShieldAlert } from 'lucide-react'
import { useCallback, useMemo, useState } from 'react'
import { useStore } from 'zustand'

import { ApprovalScope, ApprovalStatus, TenantApprovalActionInput, type ApprovalListItem } from '@/api/generated/model'
import { hasPermission } from '@/components/common/Can'
import { ProChip, ProRowActions, type ProRowActionItem } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { ApprovalDetailDrawer } from '@/features/approvals/components/ApprovalDetailDrawer'
import { CreateApprovalModal, type CreateApprovalTarget } from '@/features/approvals/components/CreateApprovalModal'
import {
  APPROVAL_ACTION_LABELS,
  APPROVAL_MODE_META,
  APPROVAL_PERMISSIONS,
  APPROVAL_SCOPE_LABELS,
  APPROVAL_STATUS_META,
  APPROVALS_DEFAULT_PAGE,
  APPROVALS_PAGE_SIZE_OPTIONS,
} from '@/features/approvals/constants'
import {
  getGetPlatformApprovalQueryKey,
  getGetTenantApprovalQueryKey,
  getListPlatformApprovalsQueryKey,
  getListTenantApprovalsQueryKey,
  usePlatformApprovalsListQuery,
  useTenantApprovalsListQuery,
} from '@/features/approvals/hooks'
import {
  formatApprovalTargetSummary,
  tabToMineFilter,
  type ApprovalsSearchParams,
  type ApprovalsTabKey,
} from '@/features/approvals/utils/approval-helpers'
import { formatDateTime, formatNumber, formatRemainingDuration } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface ApprovalsCenterPageProps {
  surface: 'platform' | 'tenant'
  search: ApprovalsSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: ApprovalsSearchParams) => void
}

export function ApprovalsCenterPage({
  surface,
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
}: ApprovalsCenterPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)

  const [detailApprovalId, setDetailApprovalId] = useState<string | null>(null)
  const [createTarget, setCreateTarget] = useState<CreateApprovalTarget | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)
  const activeDetailApprovalId = detailApprovalId ?? search.approval_id ?? null

  const mine = tabToMineFilter(search.tab)

  const platformListQuery = usePlatformApprovalsListQuery(
    {
      ...(search.scope ? { scope: search.scope } : {}),
      ...(search.status ? { status: search.status } : {}),
      ...(mine ? { mine } : {}),
      page: search.page,
      page_size: search.page_size,
    },
    { enabled: surface === 'platform' },
  )

  const tenantListQuery = useTenantApprovalsListQuery(
    {
      ...(search.status ? { status: search.status } : {}),
      ...(mine ? { mine } : {}),
      page: search.page,
      page_size: search.page_size,
    },
    sessionManager,
    { enabled: surface === 'tenant' },
  )

  const listQuery = surface === 'platform' ? platformListQuery : tenantListQuery
  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: ApprovalListItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? search.page_size

  const canRequestTenantFullExport =
    surface === 'tenant' &&
    hasPermission(permissions, APPROVAL_PERMISSIONS.tenantRead) &&
    hasPermission(permissions, APPROVAL_PERMISSIONS.tenantExport)

  const refreshApprovals = useCallback(
    async (approvalId?: string) => {
      if (surface === 'platform') {
        await queryClient.invalidateQueries({ queryKey: getListPlatformApprovalsQueryKey() })
        if (approvalId) {
          await queryClient.invalidateQueries({ queryKey: getGetPlatformApprovalQueryKey(approvalId) })
        }
      } else {
        await queryClient.invalidateQueries({ queryKey: getListTenantApprovalsQueryKey() })
        if (approvalId) {
          await queryClient.invalidateQueries({ queryKey: getGetTenantApprovalQueryKey(approvalId) })
        }
      }
    },
    [queryClient, surface],
  )

  const columns = useMemo<readonly ProTableColumn<ApprovalListItem>[]>(
    () => [
      {
        id: 'action',
        header: '高危动作',
        isRowHeader: true,
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap font-medium text-foreground',
        cell: (item) => (
          <div className="flex flex-col gap-0.5">
            <span>{APPROVAL_ACTION_LABELS[item.action]}</span>
            {surface === 'platform' ? (
              <span className="text-[11px] text-muted">{APPROVAL_SCOPE_LABELS[item.scope]}</span>
            ) : null}
          </div>
        ),
      },
      {
        id: 'target',
        header: '操作目标',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'min-w-[180px] max-w-[280px]',
        cell: (item) => {
          const targetSummary = formatApprovalTargetSummary(item)
          return (
            <div className="flex flex-col gap-0.5">
              <span className="truncate text-foreground" title={targetSummary}>
                {targetSummary}
              </span>
              {surface === 'platform' && item.tenant_name ? (
                <span
                  className="truncate text-[11px] text-muted"
                  title={`${item.tenant_name}（${item.tenant_code ?? ''}）`}
                >
                  租户：{item.tenant_name}（<span className="font-mono">{item.tenant_code}</span>）
                </span>
              ) : null}
            </div>
          )
        },
      },
      {
        id: 'mode',
        header: '复核模式',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <ProChip tone={APPROVAL_MODE_META[item.mode].tone}>{APPROVAL_MODE_META[item.mode].label}</ProChip>
        ),
      },
      {
        id: 'status',
        header: '状态',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <div className="flex items-center gap-1.5">
            <ProChip tone={APPROVAL_STATUS_META[item.status].tone}>{APPROVAL_STATUS_META[item.status].label}</ProChip>
            {item.status === ApprovalStatus.pending && item.can_approve ? (
              <ProChip tone="accent">可审批</ProChip>
            ) : null}
          </div>
        ),
      },
      {
        id: 'initiator',
        header: '发起人',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <span className="text-xs text-foreground">
            {item.initiator.display_name}（<span className="font-mono text-muted">{item.initiator.username}</span>）
          </span>
        ),
      },
      {
        id: 'expires_at',
        header: '有效期至',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <div className="flex flex-col gap-0.5 text-xs tabular-nums">
            <span className="text-foreground">{formatDateTime(item.expires_at)}</span>
            {item.status === ApprovalStatus.pending ? (
              <span className="text-[11px] text-muted">{formatRemainingDuration(item.expires_at)}</span>
            ) : null}
          </div>
        ),
      },
      {
        id: 'created_at',
        header: '发起时间',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-xs text-muted tabular-nums',
        cell: (item) => formatDateTime(item.created_at),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => {
          const actions: ProRowActionItem[] = [
            {
              key: 'detail',
              label: item.status === ApprovalStatus.pending && item.can_approve ? '去审批' : '查看详情',
              onPress: () => {
                setFeedback(null)
                setDetailApprovalId(item.approval_id)
              },
            },
          ]
          return <ProRowActions items={actions} />
        },
      },
    ],
    [surface],
  )

  return (
    <div className="flex flex-col gap-3">
      <Card className="rounded-lg border border-separator bg-surface p-3.5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <Tabs
            selectedKey={search.tab}
            onSelectionChange={(key) => {
              const nextTab = String(key) as ApprovalsTabKey
              onSearchChange({
                ...search,
                tab: nextTab,
                page: APPROVALS_DEFAULT_PAGE,
              })
            }}
          >
            <Tabs.ListContainer>
              <Tabs.List aria-label="审批视角切换">
                <Tabs.Tab id="to_review">
                  待我审批
                  <Tabs.Indicator />
                </Tabs.Tab>
                <Tabs.Tab id="initiated">
                  我发起的
                  <Tabs.Indicator />
                </Tabs.Tab>
                <Tabs.Tab id="all">
                  全部
                  <Tabs.Indicator />
                </Tabs.Tab>
              </Tabs.List>
            </Tabs.ListContainer>
          </Tabs>

          <div className="flex flex-wrap items-center gap-2">
            {surface === 'platform' ? (
              <ProSelect
                aria-label="按审批范围筛选"
                fullWidth={false}
                className="w-40"
                value={search.scope ?? ''}
                onChange={(nextValue) => {
                  const val = nextValue as ApprovalScope | ''
                  const next: ApprovalsSearchParams = {
                    ...search,
                    page: APPROVALS_DEFAULT_PAGE,
                  }
                  if (val) {
                    next.scope = val
                  } else {
                    delete next.scope
                  }
                  onSearchChange(next)
                }}
                options={[
                  { value: '', label: '全部范围' },
                  { value: ApprovalScope.platform, label: '平台一级' },
                  { value: ApprovalScope.tenant, label: '租户跨层级补位' },
                ]}
              />
            ) : null}

            <ProSelect
              aria-label="按审批状态筛选"
              fullWidth={false}
              className="w-36"
              value={search.status ?? ''}
              onChange={(nextValue) => {
                const val = nextValue as ApprovalStatus | ''
                const next: ApprovalsSearchParams = {
                  ...search,
                  page: APPROVALS_DEFAULT_PAGE,
                }
                if (val) {
                  next.status = val
                } else {
                  delete next.status
                }
                onSearchChange(next)
              }}
              options={[
                { value: '', label: '全部状态' },
                ...Object.values(ApprovalStatus).map((statusVal) => ({
                  value: statusVal,
                  label: APPROVAL_STATUS_META[statusVal].label,
                })),
              ]}
            />
          </div>
        </div>
      </Card>

      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭审批提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title={surface === 'platform' ? '平台高危审批中心' : '租户高危审批中心'}
        description={
          surface === 'platform'
            ? '集中复核平台一级高危申请（封禁平台账号、删除已停用租户）与单租户管理员跨层级补位申请'
            : '集中复核租户级高危申请（授予租户管理员、租户全量归档导出），支持查看执行结果与一次性下载'
        }
        ariaLabel="高危审批单列表"
        minTableWidthClassName="min-w-[960px]"
        columns={columns}
        data={items}
        getRowId={(item) => item.approval_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 张审批单`}
        isLoading={listQuery.isPending}
        loadingText="正在加载审批单列表…"
        isFetching={listQuery.isFetching}
        errorMessage={listQuery.isError ? '加载审批单列表失败，请重试' : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        primaryActions={
          canRequestTenantFullExport ? (
            <Button
              type="button"
              size="sm"
              variant="primary"
              onPress={() => {
                setFeedback(null)
                setCreateTarget({
                  surface: 'tenant',
                  action: TenantApprovalActionInput.tenant_full_export,
                  dataSource: 'users.employees',
                  targetLabel: '全租户员工数据（users.employees）',
                })
              }}
            >
              <Download className="size-3.5" aria-hidden="true" />
              申请全量导出
            </Button>
          ) : undefined
        }
        pagination={{
          page: search.page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: APPROVALS_PAGE_SIZE_OPTIONS,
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
            <ShieldAlert className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无高危审批单</p>
            <p className="text-xs text-muted">可切换上方视角或状态筛选查看历史记录。</p>
          </div>
        }
      />

      <ApprovalDetailDrawer
        key={activeDetailApprovalId ?? 'approval-detail-closed'}
        surface={surface}
        approvalId={activeDetailApprovalId}
        sessionManager={sessionManager}
        onClose={() => {
          setDetailApprovalId(null)
          if (search.approval_id) {
            onSearchChange({
              ...search,
              approval_id: undefined,
            })
          }
        }}
        onChanged={(message, updated) => {
          setFeedback({ status: 'success', message })
          void refreshApprovals(updated?.approval_id ?? activeDetailApprovalId ?? undefined)
        }}
        onRefreshNeeded={(message) => {
          if (message) {
            setFeedback({ status: 'danger', message })
          }
          void refreshApprovals(activeDetailApprovalId ?? undefined)
        }}
      />

      <CreateApprovalModal
        key={createTarget ? `create-approval:${createTarget.action}` : 'create-approval-closed'}
        target={createTarget}
        onClose={() => {
          setCreateTarget(null)
        }}
        onCreated={(created) => {
          setFeedback({ status: 'success', message: `已提交高危审批单（${created.approval_id}）` })
          void refreshApprovals(created.approval_id)
        }}
      />
    </div>
  )
}
