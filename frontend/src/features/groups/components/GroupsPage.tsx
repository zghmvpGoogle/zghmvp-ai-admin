import { Alert, AlertDialog, Button, CloseButton, Input } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Plus, UsersRound } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import type { UserGroupListItem } from '@/api/generated/model'
import { Can, hasPermission } from '@/components/common/Can'
import { ProRowActions, type ProRowActionItem } from '@/components/common/ProChip'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { QueryFilter, type QueryFilterItem } from '@/components/common/QueryFilter'
import { GroupDetailDrawer } from '@/features/groups/components/GroupDetailDrawer'
import { GroupFormModal, type GroupFormTarget } from '@/features/groups/components/GroupFormModal'
import { GROUP_PERMISSIONS, GROUPS_DEFAULT_PAGE, GROUPS_PAGE_SIZE_OPTIONS } from '@/features/groups/constants'
import {
  getGetUserGroupQueryKey,
  getListUserGroupsQueryKey,
  useDeleteUserGroup,
  useUserGroupsListQuery,
} from '@/features/groups/hooks'
import { resolveGroupError, type GroupsSearchParams } from '@/features/groups/utils/group-helpers'
import { formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface GroupsPageProps {
  search: GroupsSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: GroupsSearchParams) => void
}

export function GroupsPage({ search, sessionManager = defaultSessionManager, onSearchChange }: GroupsPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canUpdate = hasPermission(permissions, GROUP_PERMISSIONS.update)
  const canDelete = hasPermission(permissions, GROUP_PERMISSIONS.delete)

  const [draftKeyword, setDraftKeyword] = useState(search.keyword ?? '')
  const [formTarget, setFormTarget] = useState<GroupFormTarget | null>(null)
  const [detailGroupId, setDetailGroupId] = useState<string | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<UserGroupListItem | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const listQuery = useUserGroupsListQuery(
    {
      ...(search.keyword ? { keyword: search.keyword } : {}),
      page: search.page,
      page_size: search.page_size,
    },
    sessionManager,
  )
  const deleteMutation = useDeleteUserGroup()

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: UserGroupListItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? search.page_size

  const refreshGroups = async (groupId?: string) => {
    await queryClient.invalidateQueries({ queryKey: getListUserGroupsQueryKey() })
    if (groupId) {
      await queryClient.invalidateQueries({ queryKey: getGetUserGroupQueryKey(groupId) })
    }
  }

  const handleDeleteGroup = async () => {
    if (!deleteTarget) {
      return
    }
    try {
      const res = await deleteMutation.mutateAsync({ groupId: deleteTarget.group_id })
      if (res.status === 204) {
        setFeedback({ status: 'success', message: `已删除用户组「${deleteTarget.name}」` })
        setDeleteTarget(null)
        void refreshGroups()
      }
    } catch (error) {
      setDeleteTarget(null)
      const resolved = resolveGroupError(error)
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
      }
      void refreshGroups()
    }
  }

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'keyword',
        label: '关键字',
        htmlFor: 'filter-group-keyword',
        className: 'min-w-[220px]',
        content: (
          <Input
            id="filter-group-keyword"
            value={draftKeyword}
            onChange={(event) => {
              setDraftKeyword(event.target.value)
            }}
            placeholder="编码 / 名称"
            className="h-8 text-xs"
          />
        ),
      },
    ],
    [draftKeyword],
  )

  const columns = useMemo<readonly ProTableColumn<UserGroupListItem>[]>(
    () => [
      {
        id: 'code',
        header: '用户组编码',
        isRowHeader: true,
        cellClassName: 'font-mono font-medium whitespace-nowrap text-foreground',
        cell: (group) => group.code,
      },
      {
        id: 'name',
        header: '用户组名称',
        cellClassName: 'whitespace-nowrap',
        cell: (group) => (
          <button
            type="button"
            onClick={() => {
              setFeedback(null)
              setDetailGroupId(group.group_id)
            }}
            className="rounded-sm font-medium text-link hover:underline focus-visible:outline-2 focus-visible:outline-accent"
          >
            {group.name}
          </button>
        ),
      },
      {
        id: 'member_count',
        header: '成员数',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (group) => formatNumber(group.member_count),
      },
      {
        id: 'role_assignment_count',
        header: '组角色授权数',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (group) => formatNumber(group.role_assignment_count),
      },
      {
        id: 'updated_at',
        header: '更新时间',
        cellClassName: 'text-xs whitespace-nowrap text-muted tabular-nums',
        cell: (group) => formatDateTime(group.updated_at),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (group) => {
          const actions: ProRowActionItem[] = [
            {
              key: 'detail',
              label: '成员与授权',
              onPress: () => {
                setFeedback(null)
                setDetailGroupId(group.group_id)
              },
            },
          ]
          if (canUpdate) {
            actions.push({
              key: 'edit',
              label: '编辑',
              onPress: () => {
                setFeedback(null)
                setFormTarget({
                  mode: 'edit',
                  groupId: group.group_id,
                  code: group.code,
                  name: group.name,
                })
              },
            })
          }
          if (canDelete) {
            actions.push({
              key: 'delete',
              label: '删除',
              tone: 'danger',
              onPress: () => {
                setFeedback(null)
                setDeleteTarget(group)
              },
            })
          }
          return <ProRowActions items={actions} />
        },
      },
    ],
    [canDelete, canUpdate],
  )

  return (
    <div className="flex flex-col gap-3">
      <QueryFilter
        ariaLabel="用户组筛选条件"
        items={filterItems}
        defaultVisibleCount={1}
        isSubmitting={listQuery.isFetching}
        onSearch={() => {
          const kw = draftKeyword.trim()
          onSearchChange({
            page: GROUPS_DEFAULT_PAGE,
            page_size: search.page_size,
            ...(kw ? { keyword: kw } : {}),
          })
        }}
        onReset={() => {
          setDraftKeyword('')
          onSearchChange({
            page: GROUPS_DEFAULT_PAGE,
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
              aria-label="关闭用户组提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="用户组管理"
        description="按业务小组批量归集员工并统一授予部门域角色（支持设置临时到期时间）"
        ariaLabel="用户组列表"
        minTableWidthClassName="min-w-[820px]"
        columns={columns}
        data={items}
        getRowId={(group) => group.group_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 个用户组`}
        isLoading={listQuery.isPending}
        loadingText="正在加载用户组列表…"
        isFetching={listQuery.isFetching}
        errorMessage={listQuery.isError ? '加载用户组列表失败，请重试' : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        primaryActions={
          <Can permission={GROUP_PERMISSIONS.create}>
            <Button
              type="button"
              size="sm"
              variant="primary"
              onPress={() => {
                setFeedback(null)
                setFormTarget({ mode: 'create' })
              }}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              新建用户组
            </Button>
          </Can>
        }
        pagination={{
          page: search.page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: GROUPS_PAGE_SIZE_OPTIONS,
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
            <UsersRound className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无用户组</p>
            <p className="text-xs text-muted">可点击右上角「新建用户组」创建第一个按组授权集合。</p>
          </div>
        }
      />

      <GroupFormModal
        key={formTarget ? (formTarget.mode === 'create' ? 'create' : `edit:${formTarget.groupId}`) : 'closed'}
        target={formTarget}
        sessionManager={sessionManager}
        onClose={() => {
          setFormTarget(null)
        }}
        onSaved={(mode, group) => {
          setFormTarget(null)
          setFeedback({
            status: 'success',
            message: mode === 'create' ? `已创建用户组「${group.name}」` : `已更新用户组「${group.name}」`,
          })
          void refreshGroups(group.group_id)
        }}
        onConflictRefresh={(message) => {
          setFormTarget(null)
          setFeedback({ status: 'danger', message })
          void refreshGroups()
        }}
      />

      <GroupDetailDrawer
        key={detailGroupId ?? 'group-detail-closed'}
        groupId={detailGroupId}
        sessionManager={sessionManager}
        onClose={() => {
          setDetailGroupId(null)
        }}
        onChanged={() => {
          void refreshGroups(detailGroupId ?? undefined)
        }}
      />

      <AlertDialog.Backdrop
        isOpen={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open && !deleteMutation.isPending) {
            setDeleteTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px]">
            <AlertDialog.Header>
              <AlertDialog.Icon status="danger" />
              <AlertDialog.Heading>确认删除用户组</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body>
              <p className="text-xs leading-5 text-muted">
                删除用户组「{deleteTarget?.name}（{deleteTarget?.code}
                ）」将同时移除组内所有成员关联与组角色授权，组内成员将立即失去经该组获得的权限。若仍被权限模板引用，系统将拦截删除并显示引用数量。
              </p>
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                isDisabled={deleteMutation.isPending}
                onPress={() => {
                  setDeleteTarget(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="danger-soft"
                isPending={deleteMutation.isPending}
                onPress={() => {
                  void handleDeleteGroup()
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
