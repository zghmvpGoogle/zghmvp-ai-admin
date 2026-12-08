import { Alert, AlertDialog, Button, CloseButton, Input, TextArea } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { UserCog } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import { PlatformAccountStatus, PlatformApprovalActionInput, type PlatformAccountListItem } from '@/api/generated/model'
import {
  getListPlatformAccountsQueryKey,
  useListPlatformAccounts,
  useUnbanPlatformAccount,
} from '@/api/generated/react-query/platform/platform'
import { hasPermission } from '@/components/common/Can'
import { FormField } from '@/components/common/FormField'
import { ProChip, ProRowActions, ProStatusDot, type ProRowActionItem } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { QueryFilter, type QueryFilterItem } from '@/components/common/QueryFilter'
import { CreateApprovalModal, type CreateApprovalTarget } from '@/features/approvals/components/CreateApprovalModal'
import {
  DEFAULT_PLATFORM_ADMINS_PAGE,
  PLATFORM_ACCOUNT_PERMISSIONS,
  PLATFORM_ADMINS_PAGE_SIZE_OPTIONS,
} from '@/features/platform/constants'
import type { PlatformAccountsSearch } from '@/features/platform/utils/search-params'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface PlatformAccountsPageProps {
  search: PlatformAccountsSearch
  sessionManager?: SessionManager
  onSearchChange: (next: PlatformAccountsSearch) => void
}

export function PlatformAccountsPage({
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
}: PlatformAccountsPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const currentAccountId = useStore(sessionManager.store, (state) => state.session?.account.account_id ?? null)
  const canBan = hasPermission(permissions, PLATFORM_ACCOUNT_PERMISSIONS.ban)

  const [draftKeyword, setDraftKeyword] = useState(search.keyword ?? '')
  const [draftStatus, setDraftStatus] = useState<string>(search.status ?? '')
  const [banApprovalTarget, setBanApprovalTarget] = useState<CreateApprovalTarget | null>(null)
  const [unbanTarget, setUnbanTarget] = useState<PlatformAccountListItem | null>(null)
  const [unbanReason, setUnbanReason] = useState('')
  const [unbanReasonError, setUnbanReasonError] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const listQuery = useListPlatformAccounts({
    ...(search.keyword ? { keyword: search.keyword } : {}),
    ...(search.status ? { status: search.status } : {}),
    page: search.page,
    page_size: search.page_size,
  })
  const unbanMutation = useUnbanPlatformAccount()

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: PlatformAccountListItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? search.page_size

  const refreshAccounts = async () => {
    await queryClient.invalidateQueries({ queryKey: getListPlatformAccountsQueryKey() })
  }

  const handleApplyFilter = () => {
    const trimmed = draftKeyword.trim()
    const validStatus =
      draftStatus === PlatformAccountStatus.active || draftStatus === PlatformAccountStatus.banned
        ? draftStatus
        : undefined
    onSearchChange({
      page: DEFAULT_PLATFORM_ADMINS_PAGE,
      page_size: search.page_size,
      ...(trimmed ? { keyword: trimmed } : {}),
      ...(validStatus ? { status: validStatus } : {}),
    })
  }

  const handleResetFilter = () => {
    setDraftKeyword('')
    setDraftStatus('')
    onSearchChange({
      page: DEFAULT_PLATFORM_ADMINS_PAGE,
      page_size: search.page_size,
    })
  }

  const handleConfirmUnban = async () => {
    if (!unbanTarget) {
      return
    }
    const trimmed = unbanReason.trim()
    if (trimmed.length === 0 || trimmed.length > 200) {
      setUnbanReasonError('请填写 1–200 个字符的解封原因')
      return
    }
    setUnbanReasonError(null)
    try {
      const res = await unbanMutation.mutateAsync({
        accountId: unbanTarget.account_id,
        data: { reason: trimmed },
      })
      if (res.status === 200) {
        setUnbanTarget(null)
        setUnbanReason('')
        setFeedback({
          status: 'success',
          message: `已解封平台账号「${res.data.display_name}（${res.data.username}）」，该账号需重新登录`,
        })
        void refreshAccounts()
      }
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }
      setUnbanTarget(null)
      if (error instanceof ApiError) {
        setFeedback({ status: 'danger', message: error.response.message || '解封平台账号失败' })
      } else {
        setFeedback({ status: 'danger', message: '网络连接异常，解封平台账号失败' })
      }
      void refreshAccounts()
    }
  }

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'keyword',
        label: '关键字',
        htmlFor: 'filter-platform-account-keyword',
        className: 'min-w-[220px]',
        content: (
          <Input
            id="filter-platform-account-keyword"
            value={draftKeyword}
            onChange={(event) => {
              setDraftKeyword(event.target.value)
            }}
            placeholder="用户名 / 姓名 / 邮箱"
            className="h-8 text-xs"
          />
        ),
      },
      {
        key: 'status',
        label: '账号状态',
        htmlFor: 'filter-platform-account-status',
        className: 'min-w-[150px]',
        content: (
          <ProSelect
            id="filter-platform-account-status"
            aria-label="账号状态"
            value={draftStatus}
            onChange={(nextValue) => {
              setDraftStatus(nextValue)
            }}
            options={[
              { value: '', label: '全部状态' },
              { value: PlatformAccountStatus.active, label: '正常' },
              { value: PlatformAccountStatus.banned, label: '已封禁' },
            ]}
          />
        ),
      },
    ],
    [draftKeyword, draftStatus],
  )

  const columns = useMemo<readonly ProTableColumn<PlatformAccountListItem>[]>(
    () => [
      {
        id: 'username',
        header: '用户名',
        isRowHeader: true,
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'font-mono font-medium whitespace-nowrap text-foreground',
        cell: (account) => account.username,
      },
      {
        id: 'display_name',
        header: '姓名',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (account) => (
          <div className="flex items-center gap-1.5">
            <span className="font-medium text-foreground">{account.display_name}</span>
            {account.is_platform_admin ? <ProChip tone="accent">平台管理员</ProChip> : null}
          </div>
        ),
      },
      {
        id: 'email',
        header: '邮箱',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-muted',
        cell: (account) => account.email,
      },
      {
        id: 'tenant_count',
        header: '关联租户数',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap tabular-nums text-xs',
        cell: (account) => `${formatNumber(account.tenant_count)} 个`,
      },
      {
        id: 'status',
        header: '状态',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (account) => (
          <div className="flex items-center gap-1.5">
            <ProStatusDot
              tone={account.status === PlatformAccountStatus.active ? 'success' : 'danger'}
              label={account.status === PlatformAccountStatus.active ? '正常' : '已封禁'}
            />
            {account.pending_ban_approval_id ? <ProChip tone="warning">封禁审批中</ProChip> : null}
          </div>
        ),
      },
      {
        id: 'banned_at',
        header: '封禁时间',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-xs text-muted tabular-nums',
        cell: (account) => formatDateTime(account.banned_at),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (account) => {
          const actions: ProRowActionItem[] = []
          const isSelf = currentAccountId !== null && account.account_id === currentAccountId

          if (
            canBan &&
            account.status === PlatformAccountStatus.active &&
            !isSelf &&
            !account.pending_ban_approval_id
          ) {
            actions.push({
              key: 'ban',
              label: '申请封禁',
              tone: 'danger',
              onPress: () => {
                setFeedback(null)
                setBanApprovalTarget({
                  surface: 'platform',
                  action: PlatformApprovalActionInput.ban_platform_account,
                  targetId: account.account_id,
                  targetLabel: `${account.display_name}（${account.username}）`,
                })
              },
            })
          }

          if (canBan && account.status === PlatformAccountStatus.banned) {
            actions.push({
              key: 'unban',
              label: '解封',
              onPress: () => {
                setFeedback(null)
                setUnbanReason('')
                setUnbanReasonError(null)
                setUnbanTarget(account)
              },
            })
          }

          return <ProRowActions items={actions} />
        },
      },
    ],
    [canBan, currentAccountId],
  )

  return (
    <div className="flex flex-col gap-3">
      <QueryFilter
        ariaLabel="平台账号筛选条件"
        items={filterItems}
        defaultVisibleCount={2}
        isSubmitting={listQuery.isFetching}
        onSearch={handleApplyFilter}
        onReset={handleResetFilter}
      />

      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭平台账号提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="平台账号管理"
        description="查看全局平台账号状态，发起平台一级封禁高危审批或对已封禁账号执行解封"
        ariaLabel="平台账号列表"
        minTableWidthClassName="min-w-[880px]"
        columns={columns}
        data={items}
        getRowId={(account) => account.account_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 个平台账号`}
        isLoading={listQuery.isPending}
        loadingText="正在加载平台账号列表…"
        isFetching={listQuery.isFetching}
        errorMessage={listQuery.isError ? '加载平台账号列表失败，请重试' : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        pagination={{
          page: search.page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: PLATFORM_ADMINS_PAGE_SIZE_OPTIONS,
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
            <UserCog className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无符合条件的平台账号</p>
            <p className="text-xs text-muted">可调整上方筛选条件后重试。</p>
          </div>
        }
      />

      <CreateApprovalModal
        key={banApprovalTarget ? `ban:${banApprovalTarget.action}` : 'ban-closed'}
        target={banApprovalTarget}
        onClose={() => {
          setBanApprovalTarget(null)
        }}
        onCreated={(created) => {
          setFeedback({ status: 'success', message: `已提交封禁平台账号高危审批单（${created.approval_id}）` })
          void refreshAccounts()
        }}
      />

      <AlertDialog.Backdrop
        isOpen={unbanTarget !== null}
        onOpenChange={(open) => {
          if (!open && !unbanMutation.isPending) {
            setUnbanTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px]">
            <AlertDialog.Header>
              <AlertDialog.Icon status="warning" />
              <AlertDialog.Heading>确认解封平台账号</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body className="flex flex-col gap-3">
              <p className="text-xs leading-5 text-muted">
                即将解封平台账号「{unbanTarget?.display_name}（{unbanTarget?.username}
                ）」。解封后该账号可重新登录系统，本次操作将记入平台审计日志。
              </p>
              <FormField label="解封原因" htmlFor="unban-account-reason" required error={unbanReasonError ?? undefined}>
                <TextArea
                  id="unban-account-reason"
                  rows={3}
                  value={unbanReason}
                  disabled={unbanMutation.isPending}
                  placeholder="请说明解封原因（1–200 字）"
                  onChange={(event) => {
                    setUnbanReason(event.target.value)
                    if (unbanReasonError) {
                      setUnbanReasonError(null)
                    }
                  }}
                />
              </FormField>
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                isDisabled={unbanMutation.isPending}
                onPress={() => {
                  setUnbanTarget(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="primary"
                isPending={unbanMutation.isPending}
                onPress={() => {
                  void handleConfirmUnban()
                }}
              >
                确认解封
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </div>
  )
}
