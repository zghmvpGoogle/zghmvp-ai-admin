import { Alert, AlertDialog, Button, Card, CloseButton, Tabs, TextArea } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Clock, Share2 } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  DelegationDisplayStatus,
  DelegationFilterStatus,
  TemporaryGrantSourceType,
  TemporaryGrantStatus,
  type DelegationItem,
  type TemporaryGrantItem,
} from '@/api/generated/model'
import { hasPermission } from '@/components/common/Can'
import { FormField } from '@/components/common/FormField'
import { ProChip, ProRowActions, type ProRowActionItem } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import {
  DELEGATION_STATUS_META,
  GRANT_FIELD_LEVEL_LABELS,
  GRANT_PERMISSIONS,
  GRANTS_DEFAULT_PAGE,
  GRANTS_PAGE_SIZE_OPTIONS,
  TEMP_GRANT_SOURCE_LABELS,
  TEMP_GRANT_STATUS_META,
} from '@/features/grants/constants'
import {
  getListDelegationsQueryKey,
  getListTemporaryGrantsQueryKey,
  useDelegationsListQuery,
  useRevokeDelegation,
  useRevokeTemporaryGrant,
  useTemporaryGrantsQuery,
} from '@/features/grants/hooks'
import { resolveGrantError, type TemporaryGrantsSearchParams } from '@/features/grants/utils/grant-helpers'
import { formatDateTime, formatNumber, formatRemainingDuration } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface TemporaryGrantsAndDelegationsPageProps {
  search: TemporaryGrantsSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: TemporaryGrantsSearchParams) => void
}

export function TemporaryGrantsAndDelegationsPage({
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
}: TemporaryGrantsAndDelegationsPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)

  const canRevokeTemp = hasPermission(permissions, GRANT_PERMISSIONS.ruleUpdate)
  const canReadDelegations = hasPermission(permissions, GRANT_PERMISSIONS.delegationRead)
  const canRevokeDelegations = hasPermission(permissions, GRANT_PERMISSIONS.delegationRevoke)

  const [revokeTempTarget, setRevokeTempTarget] = useState<TemporaryGrantItem | null>(null)
  const [revokeDelegTarget, setRevokeDelegTarget] = useState<DelegationItem | null>(null)
  const [revokeReason, setRevokeReason] = useState('')
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const activeTab = search.tab === 'delegations' && canReadDelegations ? 'delegations' : 'temporary'

  const tempQuery = useTemporaryGrantsQuery(
    {
      ...(search.temp_status ? { status: search.temp_status } : {}),
      ...(search.source_type ? { source_type: search.source_type } : {}),
      page: search.page,
      page_size: search.page_size,
    },
    sessionManager,
    { enabled: activeTab === 'temporary' },
  )

  const delegQuery = useDelegationsListQuery(
    {
      ...(search.delegation_status ? { status: search.delegation_status } : {}),
      page: search.page,
      page_size: search.page_size,
    },
    sessionManager,
    { enabled: activeTab === 'delegations' && canReadDelegations },
  )

  const revokeTempMutation = useRevokeTemporaryGrant()
  const revokeDelegMutation = useRevokeDelegation()

  const handleConfirmRevokeTemp = async () => {
    if (!revokeTempTarget) {
      return
    }
    try {
      const res = await revokeTempMutation.mutateAsync({
        sourceType: revokeTempTarget.source_type,
        sourceId: revokeTempTarget.source_id,
      })
      if (res.status === 204) {
        setRevokeTempTarget(null)
        setFeedback({ status: 'success', message: '已提前收回并清理该临时授权记录' })
        await queryClient.invalidateQueries({ queryKey: getListTemporaryGrantsQueryKey() })
      }
    } catch (error) {
      setRevokeTempTarget(null)
      const resolved = resolveGrantError(error)
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
      }
    }
  }

  const handleConfirmRevokeDeleg = async () => {
    if (!revokeDelegTarget) {
      return
    }
    try {
      const res = await revokeDelegMutation.mutateAsync({
        delegationId: revokeDelegTarget.delegation_id,
        data: {
          version: revokeDelegTarget.version,
          reason: revokeReason.trim() || null,
        },
      })
      if (res.status === 200) {
        setRevokeDelegTarget(null)
        setRevokeReason('')
        setFeedback({ status: 'success', message: '已撤销该权限委托，被委托人立即失去委托权限' })
        await queryClient.invalidateQueries({ queryKey: getListDelegationsQueryKey() })
      }
    } catch (error) {
      setRevokeDelegTarget(null)
      const resolved = resolveGrantError(error)
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
      }
      await queryClient.invalidateQueries({ queryKey: getListDelegationsQueryKey() })
    }
  }

  const tempColumns = useMemo<readonly ProTableColumn<TemporaryGrantItem>[]>(
    () => [
      {
        id: 'target',
        header: '授权对象',
        isRowHeader: true,
        cellClassName: 'whitespace-nowrap',
        cell: (item) =>
          item.target_employee ? (
            <div className="flex flex-col gap-0.5 text-xs">
              <span className="font-medium text-foreground">{item.target_employee.display_name}</span>
              <span className="text-muted">员工</span>
            </div>
          ) : item.target_group ? (
            <div className="flex flex-col gap-0.5 text-xs">
              <span className="font-medium text-foreground">{item.target_group.name}</span>
              <span className="font-mono text-muted">用户组 · {item.target_group.code}</span>
            </div>
          ) : (
            '—'
          ),
      },
      {
        id: 'source_type',
        header: '来源类型',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <ProChip tone={item.source_type === TemporaryGrantSourceType.direct_grant ? 'warning' : 'accent'}>
            {TEMP_GRANT_SOURCE_LABELS[item.source_type]}
          </ProChip>
        ),
      },
      {
        id: 'content',
        header: '授予内容',
        cellClassName: 'whitespace-nowrap',
        cell: (item) =>
          item.role ? (
            <span className="text-xs font-medium text-foreground">角色：{item.role.name}</span>
          ) : item.permission_code ? (
            <span className="text-xs font-medium text-foreground">
              权限：{item.permission_title ?? item.permission_code}
            </span>
          ) : item.field_key ? (
            <span className="text-xs font-medium text-foreground">
              字段：{item.field_title ?? item.field_key} →{' '}
              {item.field_level ? GRANT_FIELD_LEVEL_LABELS[item.field_level] : '—'}
            </span>
          ) : (
            '—'
          ),
      },
      {
        id: 'department',
        header: '部门域',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => <ProChip>{item.department.name}</ProChip>,
      },
      {
        id: 'status',
        header: '状态',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <ProChip tone={TEMP_GRANT_STATUS_META[item.status].tone}>{TEMP_GRANT_STATUS_META[item.status].label}</ProChip>
        ),
      },
      {
        id: 'expires_at',
        header: '到期时间',
        cellClassName: 'whitespace-nowrap text-xs tabular-nums',
        cell: (item) => (
          <div className="flex flex-col gap-0.5">
            <span className="text-foreground">{formatDateTime(item.expires_at)}</span>
            <span className="text-[11px] text-muted">{formatRemainingDuration(item.expires_at)}</span>
          </div>
        ),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (item) => {
          const actions: ProRowActionItem[] = []
          if (canRevokeTemp) {
            actions.push({
              key: 'revoke',
              label: item.status === TemporaryGrantStatus.expired ? '清理' : '提前收回',
              tone: 'danger',
              onPress: () => {
                setFeedback(null)
                setRevokeTempTarget(item)
              },
            })
          }
          return <ProRowActions items={actions} />
        },
      },
    ],
    [canRevokeTemp],
  )

  const delegColumns = useMemo<readonly ProTableColumn<DelegationItem>[]>(
    () => [
      {
        id: 'parties',
        header: '委托人 → 被委托人',
        isRowHeader: true,
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <span className="text-xs font-medium text-foreground">
            {item.delegator.display_name} → {item.delegatee.display_name}
          </span>
        ),
      },
      {
        id: 'permissions',
        header: '委托权限码',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <div className="inline-flex flex-nowrap items-center gap-1 whitespace-nowrap">
            {item.permission_codes.map((p) => (
              <ProChip key={p.code} tone="accent">
                {p.title}
              </ProChip>
            ))}
          </div>
        ),
      },
      {
        id: 'departments',
        header: '部门范围',
        cellClassName: 'whitespace-nowrap',
        cell: (item) =>
          item.departments.length === 0 ? (
            <span className="text-xs whitespace-nowrap text-muted">委托人全部生效域</span>
          ) : (
            <div className="inline-flex flex-nowrap items-center gap-1 whitespace-nowrap">
              {item.departments.map((d) => (
                <ProChip key={d.department_id}>{d.name}</ProChip>
              ))}
            </div>
          ),
      },
      {
        id: 'status',
        header: '状态',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <ProChip tone={DELEGATION_STATUS_META[item.status].tone}>{DELEGATION_STATUS_META[item.status].label}</ProChip>
        ),
      },
      {
        id: 'window',
        header: '生效时间窗口',
        cellClassName: 'whitespace-nowrap text-xs tabular-nums',
        cell: (item) => (
          <div className="flex flex-col gap-0.5">
            <span className="text-foreground">
              {formatDateTime(item.starts_at)} 至 {formatDateTime(item.ends_at)}
            </span>
            {item.status === DelegationDisplayStatus.active || item.status === DelegationDisplayStatus.scheduled ? (
              <span className="text-[11px] text-muted">{formatRemainingDuration(item.ends_at)}</span>
            ) : null}
          </div>
        ),
      },
      {
        id: 'reason',
        header: '原因',
        cellClassName: 'min-w-[180px] max-w-[280px] text-xs text-muted',
        cell: (item) => (
          <span className="block truncate" title={item.reason}>
            {item.reason}
          </span>
        ),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (item) => {
          const actions: ProRowActionItem[] = []
          if (
            canRevokeDelegations &&
            (item.status === DelegationDisplayStatus.active || item.status === DelegationDisplayStatus.scheduled)
          ) {
            actions.push({
              key: 'revoke',
              label: '撤销',
              tone: 'danger',
              onPress: () => {
                setFeedback(null)
                setRevokeReason('')
                setRevokeDelegTarget(item)
              },
            })
          }
          return <ProRowActions items={actions} />
        },
      },
    ],
    [canRevokeDelegations],
  )

  const tempData = tempQuery.data?.status === 200 ? tempQuery.data.data : undefined
  const delegData = delegQuery.data?.status === 200 ? delegQuery.data.data : undefined

  return (
    <div className="flex flex-col gap-3">
      <Card className="rounded-lg border border-separator bg-surface p-3.5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <Tabs
            selectedKey={activeTab}
            onSelectionChange={(key) => {
              onSearchChange({
                ...search,
                tab: String(key) === 'delegations' ? 'delegations' : 'temporary',
                page: GRANTS_DEFAULT_PAGE,
              })
            }}
          >
            <Tabs.ListContainer>
              <Tabs.List aria-label="临时授权与委托切换">
                <Tabs.Tab id="temporary">
                  临时授权总览
                  <Tabs.Indicator />
                </Tabs.Tab>
                {canReadDelegations ? (
                  <Tabs.Tab id="delegations">
                    委托管理
                    <Tabs.Indicator />
                  </Tabs.Tab>
                ) : null}
              </Tabs.List>
            </Tabs.ListContainer>
          </Tabs>

          {activeTab === 'temporary' ? (
            <div className="flex flex-wrap items-center gap-2">
              <ProSelect
                aria-label="临时授权状态筛选"
                fullWidth={false}
                className="w-40"
                value={search.temp_status ?? ''}
                onChange={(nextValue) => {
                  const val = nextValue as TemporaryGrantStatus | ''
                  const next: TemporaryGrantsSearchParams = { ...search, page: GRANTS_DEFAULT_PAGE }
                  if (val) {
                    next.temp_status = val
                  } else {
                    delete next.temp_status
                  }
                  onSearchChange(next)
                }}
                options={[
                  { value: '', label: '全部状态' },
                  { value: TemporaryGrantStatus.active, label: '生效中' },
                  { value: TemporaryGrantStatus.expiring, label: '24 小时内到期' },
                  { value: TemporaryGrantStatus.expired, label: '已到期' },
                ]}
              />
              <ProSelect
                aria-label="临时授权来源筛选"
                fullWidth={false}
                className="w-40"
                value={search.source_type ?? ''}
                onChange={(nextValue) => {
                  const val = nextValue as TemporaryGrantSourceType | ''
                  const next: TemporaryGrantsSearchParams = { ...search, page: GRANTS_DEFAULT_PAGE }
                  if (val) {
                    next.source_type = val
                  } else {
                    delete next.source_type
                  }
                  onSearchChange(next)
                }}
                options={[
                  { value: '', label: '全部来源' },
                  { value: TemporaryGrantSourceType.role_assignment, label: '角色分配' },
                  { value: TemporaryGrantSourceType.group_role_assignment, label: '用户组角色授权' },
                  { value: TemporaryGrantSourceType.direct_grant, label: '直接授权' },
                ]}
              />
            </div>
          ) : (
            <ProSelect
              aria-label="委托状态筛选"
              fullWidth={false}
              className="w-36"
              value={search.delegation_status ?? ''}
              onChange={(nextValue) => {
                const val = nextValue as DelegationFilterStatus | ''
                const next: TemporaryGrantsSearchParams = { ...search, page: GRANTS_DEFAULT_PAGE }
                if (val) {
                  next.delegation_status = val
                } else {
                  delete next.delegation_status
                }
                onSearchChange(next)
              }}
              options={[
                { value: '', label: '全部状态' },
                { value: DelegationFilterStatus.active, label: '生效中' },
                { value: DelegationFilterStatus.scheduled, label: '未开始' },
                { value: DelegationFilterStatus.ended, label: '已结束' },
              ]}
            />
          )}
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
              aria-label="关闭提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      {activeTab === 'temporary' ? (
        <ProTable
          title="临时授权总览"
          description="汇总角色分配、用户组授权与直接授权中设置了有效期的临时授权，支持按到期状态筛选与提前收回"
          ariaLabel="临时授权列表"
          minTableWidthClassName="min-w-[920px]"
          columns={tempColumns}
          data={tempData?.items ?? []}
          getRowId={(item) => `${item.source_type}:${item.source_id}`}
          totalLabel={(count) => `共 ${formatNumber(count)} 条临时授权`}
          isLoading={tempQuery.isPending}
          loadingText="正在加载临时授权…"
          isFetching={tempQuery.isFetching}
          errorMessage={tempQuery.isError ? '加载临时授权失败，请重试' : null}
          onRefresh={() => {
            void tempQuery.refetch()
          }}
          pagination={{
            page: search.page,
            pageSize: tempData?.page_size ?? search.page_size,
            total: tempData?.total ?? 0,
            pageSizeOptions: GRANTS_PAGE_SIZE_OPTIONS,
            onChange: (next) => {
              onSearchChange({ ...search, page: next.page, page_size: next.page_size })
            },
          }}
          emptyState={
            <div className="flex flex-col items-center justify-center gap-2 text-center">
              <Clock className="size-8 text-muted" aria-hidden="true" />
              <p className="text-sm font-medium text-foreground">暂无符合条件的临时授权</p>
            </div>
          }
        />
      ) : (
        <ProTable
          title="委托管理"
          description="查看与撤销管辖范围内的员工权限委托；委托权限实时按委托人当前有效权限封顶"
          ariaLabel="委托列表"
          minTableWidthClassName="min-w-[980px]"
          columns={delegColumns}
          data={delegData?.items ?? []}
          getRowId={(item) => item.delegation_id}
          totalLabel={(count) => `共 ${formatNumber(count)} 条委托记录`}
          isLoading={delegQuery.isPending}
          loadingText="正在加载委托记录…"
          isFetching={delegQuery.isFetching}
          errorMessage={delegQuery.isError ? '加载委托记录失败，请重试' : null}
          onRefresh={() => {
            void delegQuery.refetch()
          }}
          pagination={{
            page: search.page,
            pageSize: delegData?.page_size ?? search.page_size,
            total: delegData?.total ?? 0,
            pageSizeOptions: GRANTS_PAGE_SIZE_OPTIONS,
            onChange: (next) => {
              onSearchChange({ ...search, page: next.page, page_size: next.page_size })
            },
          }}
          emptyState={
            <div className="flex flex-col items-center justify-center gap-2 text-center">
              <Share2 className="size-8 text-muted" aria-hidden="true" />
              <p className="text-sm font-medium text-foreground">暂无符合条件的委托记录</p>
            </div>
          }
        />
      )}

      <AlertDialog.Backdrop
        isOpen={revokeTempTarget !== null}
        onOpenChange={(open) => {
          if (!open && !revokeTempMutation.isPending) {
            setRevokeTempTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px]">
            <AlertDialog.Header>
              <AlertDialog.Icon status="danger" />
              <AlertDialog.Heading>确认提前收回临时授权</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body>
              <p className="text-xs leading-5 text-muted">
                收回后该临时授权记录将被立即删除，相关员工将立即失去对应授权。
              </p>
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  setRevokeTempTarget(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="danger-soft"
                isPending={revokeTempMutation.isPending}
                onPress={() => {
                  void handleConfirmRevokeTemp()
                }}
              >
                确认收回
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>

      <AlertDialog.Backdrop
        isOpen={revokeDelegTarget !== null}
        onOpenChange={(open) => {
          if (!open && !revokeDelegMutation.isPending) {
            setRevokeDelegTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px]">
            <AlertDialog.Header>
              <AlertDialog.Icon status="danger" />
              <AlertDialog.Heading>确认撤销权限委托</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body className="flex flex-col gap-3">
              <p className="text-xs leading-5 text-muted">
                撤销「{revokeDelegTarget?.delegator.display_name} → {revokeDelegTarget?.delegatee.display_name}
                」的委托后，被委托人将立即失去该委托授予的全部权限。
              </p>
              <FormField label="撤销原因（选填）" htmlFor="admin-revoke-delegation-reason">
                <TextArea
                  id="admin-revoke-delegation-reason"
                  rows={2}
                  value={revokeReason}
                  disabled={revokeDelegMutation.isPending}
                  placeholder="可填写撤销原因"
                  onChange={(e) => {
                    setRevokeReason(e.target.value)
                  }}
                />
              </FormField>
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  setRevokeDelegTarget(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="danger-soft"
                isPending={revokeDelegMutation.isPending}
                onPress={() => {
                  void handleConfirmRevokeDeleg()
                }}
              >
                确认撤销
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </div>
  )
}
