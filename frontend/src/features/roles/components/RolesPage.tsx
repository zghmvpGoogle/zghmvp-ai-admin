import { Alert, Button, CloseButton } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { KeyRound, Plus } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import type { RoleListItem } from '@/api/generated/model'
import { Can, hasPermission } from '@/components/common/Can'
import { ProChip, ProRowActions, type ProRowActionItem } from '@/components/common/ProChip'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { DeleteRoleDialog } from '@/features/roles/components/DeleteRoleDialog'
import { RoleFormDrawer, type RoleDrawerTarget } from '@/features/roles/components/RoleFormDrawer'
import { DATA_SCOPE_LABELS, ROLE_PERMISSIONS, ROLES_PAGE_SIZE_OPTIONS } from '@/features/roles/constants'
import { getGetRoleQueryKey, getListRolesQueryKey, useRolesListQuery } from '@/features/roles/hooks'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface RolesPageProps {
  page: number
  pageSize: number
  sessionManager?: SessionManager
  onPaginationChange: (next: { page: number; page_size: number }) => void
}

export function RolesPage({
  page,
  pageSize,
  sessionManager = defaultSessionManager,
  onPaginationChange,
}: RolesPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)

  const canReadRole = hasPermission(permissions, ROLE_PERMISSIONS.read)
  const canUpdateRole = hasPermission(permissions, ROLE_PERMISSIONS.update)
  const canDeleteRole = hasPermission(permissions, ROLE_PERMISSIONS.delete)

  const [drawerTarget, setDrawerTarget] = useState<RoleDrawerTarget | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<RoleListItem | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const listQuery = useRolesListQuery({ page, page_size: pageSize }, sessionManager)
  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: RoleListItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? pageSize

  const refreshRoles = async (roleId?: string) => {
    await queryClient.invalidateQueries({ queryKey: getListRolesQueryKey() })
    if (roleId) {
      await queryClient.invalidateQueries({ queryKey: getGetRoleQueryKey(roleId) })
    }
  }

  const columns = useMemo<readonly ProTableColumn<RoleListItem>[]>(
    () => [
      {
        id: 'code',
        header: '角色编码',
        isRowHeader: true,
        cellClassName: 'font-mono font-medium whitespace-nowrap text-foreground',
        cell: (role) => role.code,
      },
      {
        id: 'name',
        header: '角色名称',
        cellClassName: 'whitespace-nowrap',
        cell: (role) => (
          <div className="inline-flex flex-nowrap items-center gap-1.5 whitespace-nowrap">
            <span className="font-medium text-foreground">{role.name}</span>
            {role.has_deprecated_permissions ? <ProChip tone="danger">含已废弃权限码</ProChip> : null}
            {(role.deny_rule_count ?? 0) > 0 ? (
              <ProChip tone="warning">含 {formatNumber(role.deny_rule_count)} 条拒绝</ProChip>
            ) : null}
          </div>
        ),
      },
      {
        id: 'builtin',
        header: '类型',
        cellClassName: 'whitespace-nowrap',
        cell: (role) =>
          role.builtin ? <ProChip tone="accent">系统内置</ProChip> : <ProChip tone="default">自定义</ProChip>,
      },
      {
        id: 'parent_role',
        header: '上级角色',
        cellClassName: 'whitespace-nowrap',
        cell: (role) =>
          role.parent_role ? (
            <span className="text-xs text-foreground">
              {role.parent_role.name}（<span className="font-mono text-muted">{role.parent_role.code}</span>）
            </span>
          ) : (
            <span className="text-xs text-muted">{EMPTY_DISPLAY}</span>
          ),
      },
      {
        id: 'data_scope_type',
        header: '数据范围',
        cellClassName: 'whitespace-nowrap',
        cell: (role) => <ProChip tone="default">{DATA_SCOPE_LABELS[role.data_scope_type]}</ProChip>,
      },
      {
        id: 'permission_count',
        header: '权限码数',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (role) => formatNumber(role.permission_count),
      },
      {
        id: 'assignment_count',
        header: '已分配数',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (role) => formatNumber(role.assignment_count),
      },
      {
        id: 'updated_at',
        header: '更新时间',
        cellClassName: 'whitespace-nowrap',
        cell: (role) => <span className="text-muted tabular-nums">{formatDateTime(role.updated_at)}</span>,
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (role) => {
          const actions: ProRowActionItem[] = []
          if (role.builtin) {
            if (canReadRole) {
              actions.push({
                key: 'view',
                label: '查看',
                onPress: () => {
                  setFeedback(null)
                  setDrawerTarget({ mode: 'edit', roleId: role.role_id })
                },
              })
            }
            return <ProRowActions items={actions} />
          }

          if (canUpdateRole || canReadRole) {
            actions.push({
              key: 'edit',
              label: canUpdateRole ? '编辑' : '查看',
              onPress: () => {
                setFeedback(null)
                setDrawerTarget({ mode: 'edit', roleId: role.role_id })
              },
            })
          }
          if (canDeleteRole) {
            actions.push({
              key: 'delete',
              label: '删除',
              tone: 'danger',
              onPress: () => {
                setFeedback(null)
                setDeleteTarget(role)
              },
            })
          }
          return <ProRowActions items={actions} />
        },
      },
    ],
    [canDeleteRole, canReadRole, canUpdateRole],
  )

  return (
    <div className="flex flex-col gap-3">
      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭角色提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="角色权限"
        description="配置租户自定义角色、功能权限继承、数据范围与敏感字段策略"
        ariaLabel="角色列表"
        minTableWidthClassName="min-w-[980px]"
        columns={columns}
        data={items}
        getRowId={(role) => role.role_id}
        getRowTone={(role) => (role.has_deprecated_permissions ? 'danger' : 'default')}
        totalLabel={(count) => `共 ${formatNumber(count)} 个角色`}
        isLoading={listQuery.isPending}
        loadingText="正在加载角色列表…"
        isFetching={listQuery.isFetching}
        errorMessage={listQuery.isError ? '加载角色列表失败，请重试' : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        primaryActions={
          <Can permission={ROLE_PERMISSIONS.create}>
            <Button
              size="sm"
              variant="primary"
              onPress={() => {
                setFeedback(null)
                setDrawerTarget({ mode: 'create' })
              }}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              新建角色
            </Button>
          </Can>
        }
        pagination={{
          page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: ROLES_PAGE_SIZE_OPTIONS,
          onChange: onPaginationChange,
        }}
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
            <KeyRound className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无角色数据</p>
            <p className="text-xs text-muted">可点击右上角新建自定义角色或重新加载列表。</p>
          </div>
        }
      />

      <RoleFormDrawer
        key={
          drawerTarget === null
            ? 'role-drawer-closed'
            : drawerTarget.mode === 'create'
              ? 'role-drawer-create'
              : `role-drawer-edit:${drawerTarget.roleId}`
        }
        target={drawerTarget}
        sessionManager={sessionManager}
        onClose={() => {
          setDrawerTarget(null)
        }}
        onSaved={(mode, role) => {
          setDrawerTarget(null)
          setFeedback({
            status: 'success',
            message:
              mode === 'create'
                ? `已创建角色「${role.name}（${role.code}）」`
                : `已更新角色「${role.name}（${role.code}）」`,
          })
          void refreshRoles(role.role_id)
        }}
        onConflictRefresh={(message) => {
          setDrawerTarget(null)
          setFeedback({ status: 'danger', message })
          void refreshRoles(drawerTarget?.mode === 'edit' ? drawerTarget.roleId : undefined)
        }}
      />

      <DeleteRoleDialog
        key={deleteTarget ? `delete-role:${deleteTarget.role_id}` : 'delete-role-closed'}
        role={deleteTarget}
        onClose={() => {
          setDeleteTarget(null)
        }}
        onDeleted={(deleted) => {
          setDeleteTarget(null)
          setFeedback({
            status: 'success',
            message: `已删除角色「${deleted.name}（${deleted.code}）」`,
          })
          void refreshRoles()
        }}
        onConflictRefresh={(message) => {
          setDeleteTarget(null)
          setFeedback({ status: 'danger', message })
          void refreshRoles()
        }}
      />
    </div>
  )
}
