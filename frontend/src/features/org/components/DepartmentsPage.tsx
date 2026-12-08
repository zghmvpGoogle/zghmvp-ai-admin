import { Alert, Button, Card, CloseButton, Spinner } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Building2, ChevronDown, ChevronRight, FolderSync, Pencil, Plus, RefreshCw, Trash2 } from 'lucide-react'
import { useMemo, useState } from 'react'

import type { DepartmentTreeNode } from '@/api/generated/model'
import { Can } from '@/components/common/Can'
import { ProChip } from '@/components/common/ProChip'
import {
  DeleteDepartmentDialog,
  DepartmentFormDrawer,
  MoveDepartmentModal,
  type DepartmentFormTarget,
} from '@/features/org/components/DepartmentDialogs'
import { ORG_PERMISSIONS } from '@/features/org/constants'
import { getGetDepartmentTreeQueryKey, useDepartmentTreeQuery } from '@/features/org/hooks'
import { flattenDepartmentTree, type FlatDepartmentNode } from '@/features/org/utils/department-tree'
import { EMPTY_DISPLAY, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface DepartmentsPageProps {
  sessionManager?: SessionManager
}

export function DepartmentsPage({ sessionManager = defaultSessionManager }: DepartmentsPageProps) {
  const queryClient = useQueryClient()
  const treeQuery = useDepartmentTreeQuery(sessionManager)

  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [collapsedIds, setCollapsedIds] = useState<Set<string>>(() => new Set())
  const [formTarget, setFormTarget] = useState<DepartmentFormTarget | null>(null)
  const [moveTarget, setMoveTarget] = useState<FlatDepartmentNode | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<DepartmentTreeNode | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const rootNode = treeQuery.data?.status === 200 ? treeQuery.data.data.root : null

  const flatNodes = useMemo(() => (rootNode ? flattenDepartmentTree(rootNode) : []), [rootNode])

  const selectedEntry: FlatDepartmentNode | null = useMemo(() => {
    if (flatNodes.length === 0) {
      return null
    }
    if (selectedId !== null) {
      const matched = flatNodes.find((entry) => entry.node.department_id === selectedId)
      if (matched) {
        return matched
      }
    }
    return flatNodes[0] ?? null
  }, [flatNodes, selectedId])

  const visibleTreeEntries = useMemo(() => {
    if (!rootNode) {
      return []
    }
    const entries: FlatDepartmentNode[] = []
    const walk = (
      node: DepartmentTreeNode,
      depth: number,
      parentId: string | null,
      parentName: string | null,
      ancestors: readonly string[],
    ) => {
      const pathNames = [...ancestors, node.name]
      entries.push({ node, depth, parentId, parentName, pathNames })
      if (!collapsedIds.has(node.department_id)) {
        for (const child of node.children ?? []) {
          walk(child, depth + 1, node.department_id, node.name, pathNames)
        }
      }
    }
    walk(rootNode, 0, null, null, [])
    return entries
  }, [collapsedIds, rootNode])

  const refreshTree = async () => {
    await queryClient.invalidateQueries({ queryKey: getGetDepartmentTreeQueryKey() })
  }

  const handleToggleCollapse = (departmentId: string) => {
    setCollapsedIds((prev) => {
      const next = new Set(prev)
      if (next.has(departmentId)) {
        next.delete(departmentId)
      } else {
        next.add(departmentId)
      }
      return next
    })
  }

  const isRootSelected = Boolean(rootNode && selectedEntry?.node.department_id === rootNode.department_id)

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
              aria-label="关闭部门提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      {treeQuery.isPending ? (
        <Card className="rounded-lg border border-separator bg-surface p-10">
          <div className="flex flex-col items-center justify-center gap-3 text-center">
            <Spinner size="md" />
            <p className="text-sm text-muted">正在加载部门组织树…</p>
          </div>
        </Card>
      ) : treeQuery.isError || !rootNode ? (
        <Card className="rounded-lg border border-separator bg-surface p-6">
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>加载部门树失败</Alert.Title>
              <Alert.Description>无法读取当前租户部门树，请检查网络或稍后重试。</Alert.Description>
            </Alert.Content>
            <Button
              size="sm"
              variant="outline"
              onPress={() => {
                void treeQuery.refetch()
              }}
            >
              重试
            </Button>
          </Alert>
        </Card>
      ) : (
        <div className="grid grid-cols-1 gap-3 @4xl:grid-cols-12">
          <Card className="min-w-0 overflow-hidden rounded-lg border border-separator bg-surface p-0 @4xl:col-span-5">
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-separator px-4 py-3">
              <div className="flex items-center gap-2">
                <h1 className="text-base font-semibold text-foreground">部门管理</h1>
                <span className="text-xs text-muted tabular-nums">共 {formatNumber(flatNodes.length)} 个部门</span>
              </div>

              <div className="flex items-center gap-1.5">
                <Button
                  size="sm"
                  variant="ghost"
                  className="px-2 text-xs text-link"
                  onPress={() => {
                    setCollapsedIds(new Set())
                  }}
                >
                  全部展开
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  isDisabled={treeQuery.isFetching}
                  onPress={() => {
                    void treeQuery.refetch()
                  }}
                >
                  <RefreshCw className={`size-3.5 ${treeQuery.isFetching ? 'animate-spin' : ''}`} aria-hidden="true" />
                  刷新
                </Button>
              </div>
            </div>

            <div
              role="tree"
              aria-label="部门树"
              className="flex max-h-[600px] flex-col gap-0.5 overflow-y-auto overscroll-contain p-2"
            >
              {visibleTreeEntries.map((entry) => {
                const hasChildren = (entry.node.children?.length ?? 0) > 0
                const isCollapsed = collapsedIds.has(entry.node.department_id)
                const isSelected = selectedEntry?.node.department_id === entry.node.department_id

                return (
                  <div
                    key={entry.node.department_id}
                    role="treeitem"
                    aria-expanded={hasChildren ? !isCollapsed : undefined}
                    aria-selected={isSelected}
                    style={{ paddingLeft: `${String(entry.depth * 18 + 6)}px` }}
                    className={`flex items-center justify-between gap-2 rounded-md py-1.5 pr-2.5 transition-colors motion-reduce:transition-none ${
                      isSelected
                        ? 'bg-accent-soft text-accent-soft-foreground'
                        : 'text-foreground hover:bg-surface-secondary'
                    }`}
                  >
                    <div className="flex min-w-0 flex-1 items-center gap-1">
                      {hasChildren ? (
                        <button
                          type="button"
                          aria-label={isCollapsed ? `展开 ${entry.node.name}` : `折叠 ${entry.node.name}`}
                          onClick={() => {
                            handleToggleCollapse(entry.node.department_id)
                          }}
                          className="flex size-5 shrink-0 items-center justify-center rounded-sm text-muted hover:bg-surface hover:text-foreground focus-visible:outline-2 focus-visible:outline-accent"
                        >
                          {isCollapsed ? (
                            <ChevronRight className="size-3.5" aria-hidden="true" />
                          ) : (
                            <ChevronDown className="size-3.5" aria-hidden="true" />
                          )}
                        </button>
                      ) : (
                        <span className="size-5 shrink-0" aria-hidden="true" />
                      )}

                      <button
                        type="button"
                        onClick={() => {
                          setSelectedId(entry.node.department_id)
                        }}
                        className="flex min-w-0 flex-1 items-center justify-between gap-2 rounded-sm py-0.5 text-left text-sm focus-visible:outline-2 focus-visible:outline-accent"
                      >
                        <span className={`truncate ${isSelected ? 'font-semibold' : 'font-normal'}`}>
                          {entry.node.name}
                        </span>
                        <span className="shrink-0 text-xs text-muted tabular-nums">
                          {formatNumber(entry.node.employee_count)} 人
                        </span>
                      </button>
                    </div>
                  </div>
                )
              })}
            </div>
          </Card>

          <Card className="min-w-0 overflow-hidden rounded-lg border border-separator bg-surface p-0 @4xl:col-span-7">
            {selectedEntry ? (
              <>
                <div className="flex flex-wrap items-center justify-between gap-3 border-b border-separator px-5 py-3.5">
                  <div className="flex min-w-0 items-center gap-2.5">
                    <span
                      aria-hidden="true"
                      className="flex size-8 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
                    >
                      <Building2 className="size-4" />
                    </span>
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <h2 className="truncate text-base font-semibold text-foreground">{selectedEntry.node.name}</h2>
                        {isRootSelected ? <ProChip tone="accent">根部门</ProChip> : null}
                      </div>
                      <p className="truncate text-xs text-muted">{selectedEntry.pathNames.join(' / ')}</p>
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    <Can permission={ORG_PERMISSIONS.create}>
                      <Button
                        size="sm"
                        variant="primary"
                        onPress={() => {
                          setFeedback(null)
                          setFormTarget({ mode: 'create', parent: selectedEntry.node })
                        }}
                      >
                        <Plus className="size-3.5" aria-hidden="true" />
                        新增子部门
                      </Button>
                    </Can>

                    <Can permission={ORG_PERMISSIONS.update}>
                      <Button
                        size="sm"
                        variant="outline"
                        onPress={() => {
                          setFeedback(null)
                          setFormTarget({
                            mode: 'edit',
                            node: selectedEntry.node,
                            parentName: selectedEntry.parentName,
                          })
                        }}
                      >
                        <Pencil className="size-3.5" aria-hidden="true" />
                        编辑
                      </Button>
                    </Can>

                    {!isRootSelected ? (
                      <Can permission={ORG_PERMISSIONS.update}>
                        <Button
                          size="sm"
                          variant="outline"
                          onPress={() => {
                            setFeedback(null)
                            setMoveTarget(selectedEntry)
                          }}
                        >
                          <FolderSync className="size-3.5" aria-hidden="true" />
                          移动
                        </Button>
                      </Can>
                    ) : null}

                    {!isRootSelected ? (
                      <Can permission={ORG_PERMISSIONS.delete}>
                        <Button
                          size="sm"
                          variant="danger"
                          onPress={() => {
                            setFeedback(null)
                            setDeleteTarget(selectedEntry.node)
                          }}
                        >
                          <Trash2 className="size-3.5" aria-hidden="true" />
                          删除
                        </Button>
                      </Can>
                    ) : null}
                  </div>
                </div>

                <div className="grid grid-cols-1 gap-4 p-5 sm:grid-cols-2">
                  <div className="rounded-md border border-separator bg-surface-secondary p-3.5">
                    <span className="text-xs text-muted">上级部门</span>
                    <p className="mt-1 text-sm font-medium text-foreground">
                      {selectedEntry.parentName ?? '无（租户根部门）'}
                    </p>
                  </div>

                  <div className="rounded-md border border-separator bg-surface-secondary p-3.5">
                    <span className="text-xs text-muted">主部门正式员工数</span>
                    <p className="mt-1 text-sm font-semibold text-foreground tabular-nums">
                      {formatNumber(selectedEntry.node.employee_count)} 人
                    </p>
                  </div>

                  <div className="rounded-md border border-separator bg-surface-secondary p-3.5">
                    <span className="text-xs text-muted">同级排序号</span>
                    <p className="mt-1 text-sm font-medium text-foreground tabular-nums">
                      {formatNumber(selectedEntry.node.sort_order)}
                    </p>
                  </div>

                  <div className="rounded-md border border-separator bg-surface-secondary p-3.5">
                    <span className="text-xs text-muted">钉钉部门 ID</span>
                    <p className="mt-1 font-mono text-sm text-foreground">
                      {selectedEntry.node.dingtalk_dept_id ?? EMPTY_DISPLAY}
                    </p>
                  </div>

                  <div className="rounded-md border border-separator bg-surface-secondary p-3.5 sm:col-span-2">
                    <span className="text-xs text-muted">直接下级部门数</span>
                    <p className="mt-1 text-sm font-medium text-foreground tabular-nums">
                      {formatNumber(selectedEntry.node.children?.length ?? 0)} 个
                    </p>
                  </div>
                </div>
              </>
            ) : null}
          </Card>
        </div>
      )}

      <DepartmentFormDrawer
        key={
          formTarget === null
            ? 'dept-form-closed'
            : formTarget.mode === 'create'
              ? `create:${formTarget.parent.department_id}`
              : `edit:${formTarget.node.department_id}:${String(formTarget.node.version)}`
        }
        target={formTarget}
        onClose={() => {
          setFormTarget(null)
        }}
        onSuccess={(mode, saved) => {
          setFormTarget(null)
          setSelectedId(saved.department_id)
          setFeedback({
            status: 'success',
            message: mode === 'create' ? `已新增子部门「${saved.name}」` : `已更新部门「${saved.name}」`,
          })
          void refreshTree()
        }}
        onConflictRefresh={(message) => {
          setFormTarget(null)
          setFeedback({ status: 'danger', message })
          void refreshTree()
        }}
      />

      <MoveDepartmentModal
        key={moveTarget ? `move:${moveTarget.node.department_id}:${String(moveTarget.node.version)}` : 'move-closed'}
        root={rootNode}
        target={moveTarget}
        onClose={() => {
          setMoveTarget(null)
        }}
        onSuccess={(moved) => {
          setMoveTarget(null)
          setSelectedId(moved.department_id)
          setFeedback({
            status: 'success',
            message: `已移动部门「${moved.name}」至新上级部门`,
          })
          void refreshTree()
        }}
        onConflictRefresh={(message) => {
          setMoveTarget(null)
          setFeedback({ status: 'danger', message })
          void refreshTree()
        }}
      />

      <DeleteDepartmentDialog
        key={deleteTarget ? `delete:${deleteTarget.department_id}` : 'delete-closed'}
        target={deleteTarget}
        onClose={() => {
          setDeleteTarget(null)
        }}
        onDeleted={(_deletedId, deletedName) => {
          const fallbackParentId = selectedEntry?.parentId ?? rootNode?.department_id ?? null
          setDeleteTarget(null)
          setSelectedId(fallbackParentId)
          setFeedback({
            status: 'success',
            message: `已删除部门「${deletedName}」`,
          })
          void refreshTree()
        }}
        onConflictRefresh={(message) => {
          setDeleteTarget(null)
          setFeedback({ status: 'danger', message })
          void refreshTree()
        }}
      />
    </div>
  )
}
