import { Alert, AlertDialog, Button, CloseButton, Input } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { KeyRound, Plus } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useStore } from 'zustand'

import { ServiceAccountStatus, type ServiceAccountListItem } from '@/api/generated/model'
import { Can, hasPermission } from '@/components/common/Can'
import { ProChip, ProRowActions, ProStatusDot, type ProRowActionItem } from '@/components/common/ProChip'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { QueryFilter, type QueryFilterItem } from '@/components/common/QueryFilter'
import {
  OneTimeServiceAccountKeyModal,
  type OneTimeServiceAccountKeyMeta,
} from '@/features/service-accounts/components/OneTimeServiceAccountKeyModal'
import { ServiceAccountFormModal } from '@/features/service-accounts/components/ServiceAccountFormModal'
import { ServiceAccountKeysModal } from '@/features/service-accounts/components/ServiceAccountKeysModal'
import {
  MAX_ACTIVE_KEYS_PER_ACCOUNT,
  SERVICE_ACCOUNT_DEFAULT_PAGE,
  SERVICE_ACCOUNT_PAGE_SIZE_OPTIONS,
  SERVICE_ACCOUNT_PERMISSIONS,
  SERVICE_ACCOUNT_STATUS_META,
} from '@/features/service-accounts/constants'
import {
  getGetServiceAccountQueryKey,
  getListServiceAccountOptionsQueryKey,
  getListServiceAccountsQueryKey,
  useDisableServiceAccount,
  useEnableServiceAccount,
  useServiceAccountOptionsQuery,
  useServiceAccountsListQuery,
} from '@/features/service-accounts/hooks'
import {
  toListServiceAccountsApiParams,
  type ServiceAccountsSearchParams,
} from '@/features/service-accounts/utils/search-params'
import {
  flattenServiceAccountDepartments,
  resolveServiceAccountActionError,
  type FlatServiceDepartmentOption,
} from '@/features/service-accounts/utils/service-account-helpers'
import { formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface ServiceAccountsPageProps {
  search: ServiceAccountsSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: ServiceAccountsSearchParams) => void
}

interface ServiceAccountsFilterBarProps {
  search: ServiceAccountsSearchParams
  departments: readonly FlatServiceDepartmentOption[]
  isSubmitting: boolean
  onApply: (next: ServiceAccountsSearchParams) => void
  onReset: () => void
}

const STATUS_FILTER_OPTIONS: readonly ProSelectOption[] = [
  { value: '', label: '全部状态' },
  { value: ServiceAccountStatus.enabled, label: '已启用' },
  { value: ServiceAccountStatus.disabled, label: '已停用' },
]

function ServiceAccountsFilterBar({
  search,
  departments,
  isSubmitting,
  onApply,
  onReset,
}: ServiceAccountsFilterBarProps) {
  const [draftKeyword, setDraftKeyword] = useState(search.keyword ?? '')
  const [draftStatus, setDraftStatus] = useState<string>(search.status ?? '')
  const [draftDepartmentId, setDraftDepartmentId] = useState(search.department_id ?? '')

  const departmentFilterOptions = useMemo<readonly ProSelectOption[]>(
    () => [
      { value: '', label: '全部部门' },
      ...departments.map((dept) => ({
        value: dept.department_id,
        label: dept.label,
        disabled: !dept.selectable,
      })),
    ],
    [departments],
  )

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'keyword',
        label: '关键字',
        htmlFor: 'filter-sa-keyword',
        className: 'min-w-[200px]',
        content: (
          <Input
            id="filter-sa-keyword"
            value={draftKeyword}
            onChange={(event) => {
              setDraftKeyword(event.target.value)
            }}
            placeholder="编码 / 名称"
            className="h-8 text-xs"
          />
        ),
      },
      {
        key: 'status',
        label: '状态',
        htmlFor: 'filter-sa-status',
        className: 'min-w-[140px]',
        content: (
          <ProSelect
            id="filter-sa-status"
            aria-label="筛选状态"
            size="sm"
            value={draftStatus}
            options={STATUS_FILTER_OPTIONS}
            onChange={setDraftStatus}
          />
        ),
      },
      {
        key: 'department_id',
        label: '归属部门',
        htmlFor: 'filter-sa-department',
        className: 'min-w-[180px]',
        content: (
          <ProSelect
            id="filter-sa-department"
            aria-label="筛选归属部门"
            size="sm"
            value={draftDepartmentId}
            options={departmentFilterOptions}
            onChange={setDraftDepartmentId}
          />
        ),
      },
    ],
    [departmentFilterOptions, draftDepartmentId, draftKeyword, draftStatus],
  )

  return (
    <QueryFilter
      ariaLabel="服务账号筛选条件"
      items={filterItems}
      defaultVisibleCount={3}
      isSubmitting={isSubmitting}
      onSearch={() => {
        const kw = draftKeyword.trim()
        const status =
          draftStatus === ServiceAccountStatus.enabled || draftStatus === ServiceAccountStatus.disabled
            ? draftStatus
            : undefined
        onApply({
          page: SERVICE_ACCOUNT_DEFAULT_PAGE,
          page_size: search.page_size,
          ...(kw ? { keyword: kw } : {}),
          ...(status ? { status } : {}),
          ...(draftDepartmentId ? { department_id: draftDepartmentId } : {}),
        })
      }}
      onReset={() => {
        setDraftKeyword('')
        setDraftStatus('')
        setDraftDepartmentId('')
        onReset()
      }}
    />
  )
}

interface StatusToggleTarget {
  account: ServiceAccountListItem
  nextStatus: ServiceAccountStatus
}

export function ServiceAccountsPage({
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
}: ServiceAccountsPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canUpdate = hasPermission(permissions, SERVICE_ACCOUNT_PERMISSIONS.update)
  const canManageKeys = hasPermission(permissions, SERVICE_ACCOUNT_PERMISSIONS.keyManage)

  const [formState, setFormState] = useState<{ mode: 'create' | 'edit'; target: ServiceAccountListItem | null } | null>(
    null,
  )
  const [keysAccountId, setKeysAccountId] = useState<string | null>(null)
  const [statusTarget, setStatusTarget] = useState<StatusToggleTarget | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  // 一次性 API 密钥明文严格存放于可变 Ref 盒子中，绝不进入 React state/props
  const oneTimeKeyBoxRef = useRef<{ rawKey: string | null }>({ rawKey: null })
  const [oneTimeKeyMeta, setOneTimeKeyMeta] = useState<OneTimeServiceAccountKeyMeta | null>(null)

  useEffect(() => {
    const box = oneTimeKeyBoxRef.current
    return () => {
      box.rawKey = null
    }
  }, [])

  const readOneTimeRawKey = useCallback(() => oneTimeKeyBoxRef.current.rawKey, [])

  const handleCloseOneTimeKeyModal = useCallback(() => {
    oneTimeKeyBoxRef.current.rawKey = null
    setOneTimeKeyMeta(null)
  }, [])

  const apiParams = useMemo(() => toListServiceAccountsApiParams(search), [search])
  const listQuery = useServiceAccountsListQuery(apiParams, sessionManager)
  const optionsQuery = useServiceAccountOptionsQuery(sessionManager)
  const enableMutation = useEnableServiceAccount()
  const disableMutation = useDisableServiceAccount()

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: ServiceAccountListItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? search.page_size

  const optionsData = optionsQuery.data?.status === 200 ? optionsQuery.data.data : undefined
  const flatDepartments = useMemo(
    () => flattenServiceAccountDepartments(optionsData?.departments ?? []),
    [optionsData?.departments],
  )
  const assignableRoles = useMemo(() => optionsData?.roles ?? [], [optionsData?.roles])

  const refreshServiceAccounts = useCallback(
    async (serviceAccountId?: string) => {
      const tasks: Promise<unknown>[] = [
        queryClient.invalidateQueries({ queryKey: getListServiceAccountsQueryKey() }),
        queryClient.invalidateQueries({ queryKey: getListServiceAccountOptionsQueryKey() }),
      ]
      if (serviceAccountId) {
        tasks.push(queryClient.invalidateQueries({ queryKey: getGetServiceAccountQueryKey(serviceAccountId) }))
      }
      await Promise.all(tasks)
    },
    [queryClient],
  )

  const handleConfirmToggleStatus = async () => {
    if (!statusTarget) {
      return
    }
    const { account, nextStatus } = statusTarget
    setFeedback(null)
    try {
      const res =
        nextStatus === ServiceAccountStatus.disabled
          ? await disableMutation.mutateAsync({
              serviceAccountId: account.id,
              data: { expected_version: account.version },
            })
          : await enableMutation.mutateAsync({
              serviceAccountId: account.id,
              data: { expected_version: account.version },
            })
      if (res.status === 200) {
        setStatusTarget(null)
        setFeedback({
          status: 'success',
          message:
            nextStatus === ServiceAccountStatus.disabled
              ? `已停用服务账号「${account.name}」，其全部 API 密钥调用将立即被拒绝`
              : `已重新启用服务账号「${account.name}」`,
        })
        void refreshServiceAccounts(account.id)
      }
    } catch (error) {
      setStatusTarget(null)
      const resolved = resolveServiceAccountActionError(error)
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
        if (resolved.shouldRefresh) {
          void refreshServiceAccounts(account.id)
        }
      }
    }
  }

  const columns = useMemo<readonly ProTableColumn<ServiceAccountListItem>[]>(
    () => [
      {
        id: 'code',
        header: '账号编码',
        isRowHeader: true,
        cellClassName: 'font-mono font-medium whitespace-nowrap text-foreground',
        cell: (account) => account.code,
      },
      {
        id: 'name',
        header: '服务账号名称',
        cellClassName: 'min-w-[180px] max-w-[260px]',
        cell: (account) => (
          <div className="flex min-w-0 flex-col gap-0.5">
            <button
              type="button"
              onClick={() => {
                setFeedback(null)
                setKeysAccountId(account.id)
              }}
              className="truncate text-left font-medium text-link hover:underline focus-visible:outline-2 focus-visible:outline-accent"
            >
              {account.name}
            </button>
            {account.description ? (
              <span className="truncate text-xs text-muted" title={account.description}>
                {account.description}
              </span>
            ) : null}
          </div>
        ),
      },
      {
        id: 'primary_department_name',
        header: '归属主部门',
        cellClassName: 'whitespace-nowrap text-foreground',
        cell: (account) => account.primary_department_name,
      },
      {
        id: 'role_assignments',
        header: '角色与数据范围',
        cellClassName: 'min-w-[200px]',
        cell: (account) => {
          if (account.role_assignments.length === 0) {
            return <span className="text-xs text-muted">未授权</span>
          }
          const visible = account.role_assignments.slice(0, 2)
          const hidden = account.role_assignments.slice(2)
          const overflowTitle = hidden.map((role) => `${role.role_name} · ${role.department_name}`).join('、')
          return (
            <div className="flex flex-wrap items-center gap-1">
              {visible.map((role) => (
                <ProChip key={role.assignment_id} tone="default">
                  {role.role_name} · {role.department_name}
                </ProChip>
              ))}
              {hidden.length > 0 ? (
                <span title={overflowTitle} className="inline-flex">
                  <ProChip tone="accent">+{hidden.length}</ProChip>
                </span>
              ) : null}
            </div>
          )
        },
      },
      {
        id: 'active_key_count',
        header: '有效密钥',
        cellClassName: 'whitespace-nowrap tabular-nums text-foreground',
        cell: (account) => (
          <span>
            {formatNumber(account.active_key_count)} / {MAX_ACTIVE_KEYS_PER_ACCOUNT}
          </span>
        ),
      },
      {
        id: 'status',
        header: '状态',
        cellClassName: 'whitespace-nowrap',
        cell: (account) => {
          const meta = SERVICE_ACCOUNT_STATUS_META[account.status]
          return <ProStatusDot tone={meta.tone} label={meta.label} />
        },
      },
      {
        id: 'updated_at',
        header: '更新时间',
        cellClassName: 'text-xs whitespace-nowrap text-muted tabular-nums',
        cell: (account) => formatDateTime(account.updated_at),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (account) => {
          const actions: ProRowActionItem[] = [
            {
              key: 'keys',
              label: '密钥管理',
              onPress: () => {
                setFeedback(null)
                setKeysAccountId(account.id)
              },
            },
          ]
          if (canUpdate) {
            actions.push({
              key: 'edit',
              label: '编辑',
              onPress: () => {
                setFeedback(null)
                setFormState({ mode: 'edit', target: account })
              },
            })
            if (account.status === ServiceAccountStatus.enabled) {
              actions.push({
                key: 'disable',
                label: '停用',
                tone: 'danger',
                onPress: () => {
                  setFeedback(null)
                  setStatusTarget({ account, nextStatus: ServiceAccountStatus.disabled })
                },
              })
            } else {
              actions.push({
                key: 'enable',
                label: '启用',
                onPress: () => {
                  setFeedback(null)
                  setStatusTarget({ account, nextStatus: ServiceAccountStatus.enabled })
                },
              })
            }
          }
          return <ProRowActions items={actions} />
        },
      },
    ],
    [canUpdate],
  )

  const filterBarKey = `${search.keyword ?? ''}|${search.status ?? ''}|${search.department_id ?? ''}`
  const isTogglingStatus = enableMutation.isPending || disableMutation.isPending

  return (
    <div className="flex flex-col gap-3">
      <ServiceAccountsFilterBar
        key={filterBarKey}
        search={search}
        departments={flatDepartments}
        isSubmitting={listQuery.isFetching}
        onApply={onSearchChange}
        onReset={() => {
          onSearchChange({
            page: SERVICE_ACCOUNT_DEFAULT_PAGE,
            page_size: search.page_size,
          })
        }}
      />

      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭服务账号提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="服务账号管理"
        description="面向外部系统集成的租户级非人类主体，统一复用角色权限、数据范围与字段脱敏策略，支持 API 密钥有效期与来源 IP 白名单控制"
        ariaLabel="服务账号列表"
        minTableWidthClassName="min-w-[960px]"
        columns={columns}
        data={items}
        getRowId={(account) => account.id}
        totalLabel={(count) => `共 ${formatNumber(count)} 个服务账号`}
        isLoading={listQuery.isPending}
        loadingText="正在加载服务账号列表…"
        isFetching={listQuery.isFetching}
        errorMessage={listQuery.isError ? '加载服务账号列表失败，请重试' : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        primaryActions={
          <Can permission={SERVICE_ACCOUNT_PERMISSIONS.create}>
            <Button
              type="button"
              size="sm"
              variant="primary"
              onPress={() => {
                setFeedback(null)
                setFormState({ mode: 'create', target: null })
              }}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              新建服务账号
            </Button>
          </Can>
        }
        pagination={{
          page: search.page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: SERVICE_ACCOUNT_PAGE_SIZE_OPTIONS,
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
            <KeyRound className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无服务账号</p>
            <p className="text-xs text-muted">
              可点击右上角「新建服务账号」创建程序对接账号并按最小权限签发 API 密钥。
            </p>
          </div>
        }
      />

      <ServiceAccountFormModal
        mode={formState?.mode ?? 'create'}
        target={formState?.target ?? null}
        isOpen={formState !== null}
        departments={flatDepartments}
        roles={assignableRoles}
        optionsLoading={optionsQuery.isPending}
        onClose={() => {
          setFormState(null)
        }}
        onSaved={(detail, savedMode) => {
          setFormState(null)
          setFeedback({
            status: 'success',
            message:
              savedMode === 'create'
                ? `已创建服务账号「${detail.name}（${detail.code}）」，可点击「密钥管理」签发 API 密钥`
                : `已更新服务账号「${detail.name}（${detail.code}）」`,
          })
          void refreshServiceAccounts(detail.id)
        }}
        onVersionConflict={() => {
          void refreshServiceAccounts(formState?.target?.id)
        }}
      />

      <ServiceAccountKeysModal
        serviceAccountId={keysAccountId}
        canManageKeys={canManageKeys}
        sessionManager={sessionManager}
        onClose={() => {
          setKeysAccountId(null)
        }}
        onKeyIssued={(meta, rawKey) => {
          oneTimeKeyBoxRef.current.rawKey = rawKey
          setKeysAccountId(null)
          setOneTimeKeyMeta(meta)
          setFeedback({
            status: 'success',
            message: `已为服务账号「${meta.serviceAccountName}」签发 API 密钥「${meta.keyName}」`,
          })
          void refreshServiceAccounts()
        }}
      />

      <OneTimeServiceAccountKeyModal
        meta={oneTimeKeyMeta}
        readRawKey={readOneTimeRawKey}
        onClose={handleCloseOneTimeKeyModal}
      />

      <AlertDialog.Backdrop
        isOpen={statusTarget !== null}
        onOpenChange={(open) => {
          if (!open && !isTogglingStatus) {
            setStatusTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px] rounded-lg">
            <AlertDialog.Header>
              <AlertDialog.Icon
                status={statusTarget?.nextStatus === ServiceAccountStatus.disabled ? 'danger' : 'warning'}
              />
              <AlertDialog.Heading>
                {statusTarget?.nextStatus === ServiceAccountStatus.disabled
                  ? '确认停用服务账号？'
                  : '确认启用服务账号？'}
              </AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body>
              <p className="text-xs leading-5 text-muted">
                {statusTarget === null
                  ? ''
                  : statusTarget.nextStatus === ServiceAccountStatus.disabled
                    ? `停用服务账号「${statusTarget.account.name}（${statusTarget.account.code}）」后，该账号下所有 API 密钥调用将立即被拒绝（返回 401），已签发密钥配置会保留，后续可随时重新启用。`
                    : `重新启用服务账号「${statusTarget.account.name}（${statusTarget.account.code}）」后，其名下未过期且未吊销的 API 密钥将恢复访问权限。`}
              </p>
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                isDisabled={isTogglingStatus}
                onPress={() => {
                  setStatusTarget(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant={statusTarget?.nextStatus === ServiceAccountStatus.disabled ? 'danger' : 'primary'}
                isPending={isTogglingStatus}
                onPress={() => {
                  void handleConfirmToggleStatus()
                }}
              >
                {statusTarget?.nextStatus === ServiceAccountStatus.disabled ? '确认停用' : '确认启用'}
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </div>
  )
}
