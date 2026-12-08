import { Alert, AlertDialog, Button, Card, CloseButton, Tabs, TextArea } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Plus, ShieldCheck } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import { SupportAccessFilterStatus, SupportAccessStatus, type SupportAccessGrantItem } from '@/api/generated/model'
import { Can, hasPermission } from '@/components/common/Can'
import { FormField } from '@/components/common/FormField'
import { ProChip, ProRowActions, type ProRowActionItem } from '@/components/common/ProChip'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { CreateSupportGrantDrawer } from '@/features/support/components/CreateSupportGrantDrawer'
import {
  SUPPORT_DEFAULT_PAGE,
  SUPPORT_MAX_FIELD_LEVEL_SHORT_LABELS,
  SUPPORT_PAGE_SIZE_OPTIONS,
  SUPPORT_PERMISSIONS,
  SUPPORT_STATUS_META,
} from '@/features/support/constants'
import {
  getListSupportAccessGrantsQueryKey,
  useRevokeSupportAccessGrant,
  useSupportAccessGrantsListQuery,
} from '@/features/support/hooks'
import { resolveSupportActionError, type SupportAccessSearchParams } from '@/features/support/utils/support-helpers'
import { formatDateTime, formatNumber, formatRemainingDuration } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface TenantSupportAccessPageProps {
  search: SupportAccessSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: SupportAccessSearchParams) => void
}

export function TenantSupportAccessPage({
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
}: TenantSupportAccessPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canManage = hasPermission(permissions, SUPPORT_PERMISSIONS.manage)

  const [isCreateOpen, setIsCreateOpen] = useState(false)
  const [revokeTarget, setRevokeTarget] = useState<SupportAccessGrantItem | null>(null)
  const [revokeReason, setRevokeReason] = useState('')
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const listQuery = useSupportAccessGrantsListQuery(
    {
      ...(search.status ? { status: search.status } : {}),
      page: search.page,
      page_size: search.page_size,
    },
    sessionManager,
  )
  const revokeMutation = useRevokeSupportAccessGrant()

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: SupportAccessGrantItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? search.page_size

  const refreshList = async () => {
    await queryClient.invalidateQueries({ queryKey: getListSupportAccessGrantsQueryKey() })
  }

  const handleConfirmRevoke = async () => {
    if (!revokeTarget) {
      return
    }
    try {
      const res = await revokeMutation.mutateAsync({
        grantId: revokeTarget.grant_id,
        data: { reason: revokeReason.trim() || null },
      })
      if (res.status === 200) {
        setRevokeTarget(null)
        setRevokeReason('')
        setFeedback({
          status: 'success',
          message: `已撤销平台管理员「${revokeTarget.platform_admin.display_name}」的排障授权并终止其关联排障会话`,
        })
        void refreshList()
      }
    } catch (error) {
      setRevokeTarget(null)
      const resolved = resolveSupportActionError(error)
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
      }
      void refreshList()
    }
  }

  const columns = useMemo<readonly ProTableColumn<SupportAccessGrantItem>[]>(
    () => [
      {
        id: 'platform_admin',
        header: '被授权平台管理员',
        isRowHeader: true,
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <div className="flex flex-col gap-0.5">
            <span className="font-medium text-foreground">{item.platform_admin.display_name}</span>
            <span className="font-mono text-xs text-muted">{item.platform_admin.username}</span>
          </div>
        ),
      },
      {
        id: 'permissions',
        header: '只读权限码',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <div className="inline-flex flex-nowrap items-center gap-1 whitespace-nowrap">
            {item.permission_codes.map((perm) => (
              <ProChip key={perm.code} tone="accent">
                {perm.title}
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
            <span className="text-xs whitespace-nowrap text-muted">授权人全部生效域</span>
          ) : (
            <div className="inline-flex flex-nowrap items-center gap-1 whitespace-nowrap">
              {item.departments.map((dept) => (
                <ProChip key={dept.department_id}>{dept.name}</ProChip>
              ))}
            </div>
          ),
      },
      {
        id: 'max_field_level',
        header: '字段上限',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => <ProChip tone="warning">{SUPPORT_MAX_FIELD_LEVEL_SHORT_LABELS[item.max_field_level]}</ProChip>,
      },
      {
        id: 'status',
        header: '状态',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <ProChip tone={SUPPORT_STATUS_META[item.status].tone}>{SUPPORT_STATUS_META[item.status].label}</ProChip>
        ),
      },
      {
        id: 'expires_at',
        header: '有效期至',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-xs tabular-nums',
        cell: (item) => (
          <div className="flex flex-col gap-0.5">
            <span className="text-foreground">{formatDateTime(item.expires_at)}</span>
            {item.status === SupportAccessStatus.active ? (
              <span className="text-[11px] text-muted">{formatRemainingDuration(item.expires_at)}</span>
            ) : null}
          </div>
        ),
      },
      {
        id: 'grantor',
        header: '授权人 / 原因',
        cellClassName: 'min-w-[180px] max-w-[260px]',
        cell: (item) => (
          <div className="flex flex-col gap-0.5 text-xs">
            <span className="truncate font-medium text-foreground">{item.grantor.display_name}</span>
            <span className="truncate text-muted" title={item.reason}>
              {item.reason}
            </span>
          </div>
        ),
      },
      {
        id: 'last_used_at',
        header: '最近使用',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-xs text-muted tabular-nums',
        cell: (item) => formatDateTime(item.last_used_at, { emptyText: '尚未使用' }),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => {
          const actions: ProRowActionItem[] = []
          if (canManage && item.status === SupportAccessStatus.active) {
            actions.push({
              key: 'revoke',
              label: '撤销',
              tone: 'danger',
              onPress: () => {
                setFeedback(null)
                setRevokeReason('')
                setRevokeTarget(item)
              },
            })
          }
          return <ProRowActions items={actions} />
        },
      },
    ],
    [canManage],
  )

  const selectedTab = search.status ?? 'all'

  return (
    <div className="flex flex-col gap-3">
      <Card className="rounded-lg border border-separator bg-surface p-3.5">
        <Tabs
          selectedKey={selectedTab}
          onSelectionChange={(key) => {
            const val = String(key)
            const next: SupportAccessSearchParams = {
              page: SUPPORT_DEFAULT_PAGE,
              page_size: search.page_size,
            }
            if (val === SupportAccessFilterStatus.active || val === SupportAccessFilterStatus.ended) {
              next.status = val
            }
            onSearchChange(next)
          }}
        >
          <Tabs.ListContainer>
            <Tabs.List aria-label="排障授权状态筛选">
              <Tabs.Tab id="all">
                全部
                <Tabs.Indicator />
              </Tabs.Tab>
              <Tabs.Tab id={SupportAccessFilterStatus.active}>
                生效中
                <Tabs.Indicator />
              </Tabs.Tab>
              <Tabs.Tab id={SupportAccessFilterStatus.ended}>
                已结束
                <Tabs.Indicator />
              </Tabs.Tab>
            </Tabs.List>
          </Tabs.ListContainer>
        </Tabs>
      </Card>

      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭排障授权提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="平台排障限时授权"
        description="向指定平台管理员授予限时只读访问权限，到期自动失效，也可随时立即撤销并终止关联会话"
        ariaLabel="平台排障授权列表"
        minTableWidthClassName="min-w-[1060px]"
        columns={columns}
        data={items}
        getRowId={(item) => item.grant_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 条排障授权`}
        isLoading={listQuery.isPending}
        loadingText="正在加载排障授权列表…"
        isFetching={listQuery.isFetching}
        errorMessage={listQuery.isError ? '加载排障授权列表失败，请重试' : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        primaryActions={
          <Can permission={SUPPORT_PERMISSIONS.manage}>
            <Button
              type="button"
              size="sm"
              variant="primary"
              onPress={() => {
                setFeedback(null)
                setIsCreateOpen(true)
              }}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              发起排障授权
            </Button>
          </Can>
        }
        pagination={{
          page: search.page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: SUPPORT_PAGE_SIZE_OPTIONS,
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
            <ShieldCheck className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无平台排障授权记录</p>
            <p className="text-xs text-muted">需要平台工程师排查租户问题时，可点击右上角发起限时只读授权。</p>
          </div>
        }
      />

      <CreateSupportGrantDrawer
        key={isCreateOpen ? 'create-support-open' : 'create-support-closed'}
        isOpen={isCreateOpen}
        sessionManager={sessionManager}
        onClose={() => {
          setIsCreateOpen(false)
        }}
        onCreated={(grant) => {
          setIsCreateOpen(false)
          setFeedback({
            status: 'success',
            message: `已向平台管理员「${grant.platform_admin.display_name}」授予限时排障权限（有效期至 ${formatDateTime(grant.expires_at)}）`,
          })
          void refreshList()
        }}
      />

      <AlertDialog.Backdrop
        isOpen={revokeTarget !== null}
        onOpenChange={(open) => {
          if (!open && !revokeMutation.isPending) {
            setRevokeTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px]">
            <AlertDialog.Header>
              <AlertDialog.Icon status="danger" />
              <AlertDialog.Heading>确认撤销排障授权</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body className="flex flex-col gap-3">
              <p className="text-xs leading-5 text-muted">
                撤销后将立即终止平台管理员「{revokeTarget?.platform_admin.display_name}
                」当前使用该授权的排障会话，且不可恢复。
              </p>
              <FormField label="撤销原因（选填）" htmlFor="revoke-support-reason">
                <TextArea
                  id="revoke-support-reason"
                  rows={2}
                  value={revokeReason}
                  disabled={revokeMutation.isPending}
                  placeholder="如：排障已完成，提前收回权限"
                  onChange={(event) => {
                    setRevokeReason(event.target.value)
                  }}
                />
              </FormField>
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                isDisabled={revokeMutation.isPending}
                onPress={() => {
                  setRevokeTarget(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="danger-soft"
                isPending={revokeMutation.isPending}
                onPress={() => {
                  void handleConfirmRevoke()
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
