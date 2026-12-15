import { Button, Chip, TextArea } from '@heroui/react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { CheckCircle2, Crosshair, MessageSquare, RefreshCw, RotateCcw, Send, Trash2 } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import type { AnalysisNodeCommentItem, Plan } from '@/api/generated/model'
import {
  createAnalysisNodeComment,
  deleteAnalysisNodeComment,
  getListAnalysisNodeCommentsQueryKey,
  listAnalysisNodeComments,
  updateAnalysisNodeComment,
} from '@/api/generated/react-query/analysis/analysis'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ApiError } from '@/lib/api-client'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { nodeDisplayName } from './model'
import type { Catalogue } from './schema'

export interface NodeCommentCountsSummary {
  total: number
  unresolved: number
  countsByNode: Record<string, number>
  unresolvedByNode: Record<string, number>
}

export interface NodeCommentsPanelProps {
  canvasId?: string
  tenant: string | null
  plan: Plan
  specs: Catalogue
  selectedNodeId?: string
  savedNodeIds?: ReadonlySet<string>
  enabled?: boolean
  onLocateNode: (nodeId: string) => void
  onRevoked?: () => void
  onCountsChange?: (counts: NodeCommentCountsSummary) => void
}

function isRevokedError(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 403 || error.status === 404)
}

function formatCommentError(error: unknown, fallback: string): string {
  if (error instanceof ApiError) return error.message
  if (error instanceof Error) return error.message
  return fallback
}

export function NodeCommentsPanel({
  canvasId,
  tenant,
  plan,
  specs,
  selectedNodeId,
  savedNodeIds,
  enabled = true,
  onLocateNode,
  onRevoked,
  onCountsChange,
}: NodeCommentsPanelProps) {
  const queryClient = useQueryClient()
  const [viewScope, setViewScope] = useState<'node' | 'all'>(() => (selectedNodeId ? 'node' : 'all'))
  const [includeResolved, setIncludeResolved] = useState(true)
  const [body, setBody] = useState('')
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null)

  const effectiveScope: 'node' | 'all' = selectedNodeId ? viewScope : 'all'
  const queryKey = withTenantQueryKey(
    getListAnalysisNodeCommentsQueryKey(canvasId ?? '', { include_resolved: true }),
    tenant,
  )

  const commentsQuery = useQuery({
    queryKey,
    enabled: Boolean(enabled && tenant && canvasId),
    queryFn: async ({ signal }) => {
      if (!canvasId) return Promise.reject(new Error('画布尚未保存'))
      const res = await listAnalysisNodeComments(canvasId, { include_resolved: true }, { signal })
      if (res.status !== 200) throw new Error('评论加载失败')
      return res.data
    },
    refetchOnMount: 'always',
    retry: false,
  })

  useEffect(() => {
    if (commentsQuery.isError && isRevokedError(commentsQuery.error)) {
      onRevoked?.()
    }
  }, [commentsQuery.isError, commentsQuery.error, onRevoked])

  const data = enabled && canvasId ? commentsQuery.data : undefined

  const countsSummary = useMemo<NodeCommentCountsSummary>(() => {
    const countsByNode = data?.counts_by_node ?? {}
    const unresolvedByNode = data?.unresolved_counts_by_node ?? {}
    const total = Object.values(countsByNode).reduce((sum, n) => sum + n, 0)
    const unresolved = Object.values(unresolvedByNode).reduce((sum, n) => sum + n, 0)
    return { total, unresolved, countsByNode, unresolvedByNode }
  }, [data])

  useEffect(() => {
    onCountsChange?.(countsSummary)
  }, [countsSummary, onCountsChange])

  const visibleItems = useMemo(() => {
    const allItems = data?.items ?? []
    return allItems.filter((item) => {
      if (effectiveScope === 'node' && selectedNodeId && item.node_id !== selectedNodeId) return false
      if (!includeResolved && item.resolved) return false
      return true
    })
  }, [data?.items, effectiveScope, selectedNodeId, includeResolved])

  const createMutation = useMutation({
    mutationFn: async () => {
      if (!canvasId || !selectedNodeId) throw new Error('请先选择画布节点')
      const clean = body.trim()
      if (!clean) throw new Error('请输入评论内容')
      const res = await createAnalysisNodeComment(canvasId, { node_id: selectedNodeId, body: clean })
      if (res.status !== 200) throw new Error('发表评论失败')
      return res.data
    },
    onSuccess: async () => {
      setBody('')
      await queryClient.invalidateQueries({ queryKey })
    },
    onError: (err) => {
      if (isRevokedError(err)) onRevoked?.()
    },
  })

  const resolveMutation = useMutation({
    mutationFn: async ({ commentId, resolved }: { commentId: string; resolved: boolean }) => {
      if (!canvasId) throw new Error('画布尚未保存')
      const res = await updateAnalysisNodeComment(canvasId, commentId, { resolved })
      if (res.status !== 200) throw new Error('更新评论状态失败')
      return res.data
    },
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey })
    },
    onError: (err) => {
      if (isRevokedError(err)) onRevoked?.()
    },
  })

  const deleteMutation = useMutation({
    mutationFn: async (commentId: string) => {
      if (!canvasId) throw new Error('画布尚未保存')
      const res = await deleteAnalysisNodeComment(canvasId, commentId)
      if (res.status !== 200) throw new Error('删除评论失败')
      return res.data
    },
    onSuccess: async () => {
      setConfirmDeleteId(null)
      await queryClient.invalidateQueries({ queryKey })
    },
    onError: (err) => {
      if (isRevokedError(err)) onRevoked?.()
    },
  })

  if (!canvasId) {
    return (
      <div className="grid gap-2 py-6 text-center text-xs text-muted">
        <MessageSquare size={20} className="mx-auto text-muted" aria-hidden />
        <p className="font-medium text-foreground">保存画布后即可开启节点协作评论</p>
        <p>选中任意计算步骤发表核查说明、标记已解决或回溯讨论记录。</p>
      </div>
    )
  }

  const selectedNodeName = selectedNodeId ? nodeDisplayName(plan, selectedNodeId, specs) : ''
  const selectedNodeSaved = Boolean(selectedNodeId && (!savedNodeIds || savedNodeIds.has(selectedNodeId)))
  const selectedNodeTotal = selectedNodeId ? (countsSummary.countsByNode[selectedNodeId] ?? 0) : 0
  const canComment = data?.can_comment ?? false
  const actionError =
    createMutation.error ??
    resolveMutation.error ??
    deleteMutation.error ??
    (commentsQuery.isError ? commentsQuery.error : null)
  const mutating = createMutation.isPending || resolveMutation.isPending || deleteMutation.isPending

  const renderCommentCard = (item: AnalysisNodeCommentItem) => {
    const label = nodeDisplayName(plan, item.node_id, specs)
    const isConfirmingDelete = confirmDeleteId === item.id
    return (
      <li
        key={item.id}
        className={`grid gap-1.5 rounded-md border p-2.5 text-xs ${
          item.resolved
            ? 'border-separator/70 bg-surface-secondary/40 text-muted'
            : 'border-separator bg-surface text-foreground'
        }`}
      >
        <div className="flex flex-wrap items-center justify-between gap-1.5">
          <div className="flex min-w-0 items-center gap-1.5">
            <span className="truncate font-semibold text-foreground">{item.author_name}</span>
            <span className="shrink-0 text-[11px] text-muted tabular-nums">
              {formatDateTimeMinute(item.created_at)}
            </span>
          </div>
          {item.resolved && (
            <Chip size="sm" variant="soft" color="success" className="h-5 px-1.5 text-[10px]">
              <CheckCircle2 size={10} className="me-0.5 inline" aria-hidden />
              已解决
            </Chip>
          )}
        </div>

        {effectiveScope === 'all' && (
          <div>
            <button
              type="button"
              onClick={() => {
                onLocateNode(item.node_id)
              }}
              className="inline-flex max-w-full items-center gap-1 rounded-sm border border-separator bg-surface-secondary px-1.5 py-0.5 text-[11px] text-link hover:underline"
            >
              <Crosshair size={11} className="shrink-0" aria-hidden />
              <span className="truncate">节点：{label}</span>
            </button>
          </div>
        )}

        <p className="leading-relaxed break-words whitespace-pre-wrap text-foreground">{item.body}</p>

        {item.resolved && item.resolved_at && (
          <p className="text-[11px] text-muted tabular-nums">
            由 {item.resolved_by_name ?? '协作者'} 于 {formatDateTimeMinute(item.resolved_at)} 标记解决
          </p>
        )}

        {(item.can_resolve || item.can_delete) && (
          <div className="flex flex-wrap items-center justify-end gap-1 border-t border-separator/60 pt-1.5">
            {item.can_resolve && (
              <Button
                size="sm"
                variant="ghost"
                className="h-6 px-2 text-xs"
                isDisabled={mutating}
                onPress={() => {
                  resolveMutation.mutate({ commentId: item.id, resolved: !item.resolved })
                }}
              >
                {item.resolved ? (
                  <>
                    <RotateCcw size={11} aria-hidden />
                    重新打开
                  </>
                ) : (
                  <>
                    <CheckCircle2 size={11} aria-hidden />
                    标记已解决
                  </>
                )}
              </Button>
            )}
            {item.can_delete &&
              (isConfirmingDelete ? (
                <>
                  <Button
                    size="sm"
                    variant="danger"
                    className="h-6 px-2 text-xs"
                    isDisabled={mutating}
                    onPress={() => {
                      deleteMutation.mutate(item.id)
                    }}
                  >
                    确认删除
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    className="h-6 px-2 text-xs"
                    isDisabled={mutating}
                    onPress={() => {
                      setConfirmDeleteId(null)
                    }}
                  >
                    取消
                  </Button>
                </>
              ) : (
                <Button
                  size="sm"
                  variant="ghost"
                  className="h-6 px-2 text-xs text-danger"
                  isDisabled={mutating}
                  onPress={() => {
                    setConfirmDeleteId(item.id)
                  }}
                >
                  <Trash2 size={11} aria-hidden />
                  删除
                </Button>
              ))}
          </div>
        )}
      </li>
    )
  }

  return (
    <section aria-label="节点协作评论" className="flex min-h-0 flex-1 flex-col gap-2.5 text-xs">
      {/* 顶部筛选栏：当前节点 / 全部节点 + 刷新 + 已解决过滤 */}
      <div className="grid gap-2 border-b border-separator pb-2">
        <div className="flex items-center justify-between gap-1.5">
          <div className="flex items-center gap-1 rounded-md border border-separator bg-surface-secondary/50 p-0.5">
            <Button
              size="sm"
              variant={effectiveScope === 'node' ? 'secondary' : 'ghost'}
              className="h-6 px-2 text-xs"
              isDisabled={!selectedNodeId}
              aria-pressed={effectiveScope === 'node'}
              onPress={() => {
                setViewScope('node')
              }}
            >
              当前节点
              {selectedNodeId ? ` (${formatNumber(selectedNodeTotal)})` : ''}
            </Button>
            <Button
              size="sm"
              variant={effectiveScope === 'all' ? 'secondary' : 'ghost'}
              className="h-6 px-2 text-xs"
              aria-pressed={effectiveScope === 'all'}
              onPress={() => {
                setViewScope('all')
              }}
            >
              全部 ({formatNumber(countsSummary.total)})
            </Button>
          </div>
          <Button
            size="sm"
            variant="ghost"
            isIconOnly
            className="size-6 min-w-6"
            aria-label="刷新节点评论"
            isDisabled={commentsQuery.isFetching}
            onPress={() => {
              void commentsQuery.refetch()
            }}
          >
            <RefreshCw
              size={12}
              className={commentsQuery.isFetching ? 'animate-spin motion-reduce:animate-none' : ''}
              aria-hidden
            />
          </Button>
        </div>

        <div className="flex items-center justify-between gap-2">
          <ProCheckbox label="显示已解决评论" checked={includeResolved} onChange={setIncludeResolved} />
          {countsSummary.unresolved > 0 && (
            <Chip size="sm" variant="soft" color="warning" className="h-5 px-1.5 text-[10px] tabular-nums">
              待处理 {formatNumber(countsSummary.unresolved)}
            </Chip>
          )}
        </div>
      </div>

      {actionError && (
        <div
          role="alert"
          className="rounded-md border border-danger-border bg-danger-soft px-2.5 py-2 text-xs text-danger-soft-foreground"
        >
          {formatCommentError(actionError, '评论加载或操作失败，请稍后重试')}
        </div>
      )}

      {/* 评论列表 */}
      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
        {commentsQuery.isLoading ? (
          <p role="status" className="py-6 text-center text-xs text-muted">
            正在加载节点评论…
          </p>
        ) : visibleItems.length === 0 ? (
          <p className="py-6 text-center text-xs text-muted">
            {effectiveScope === 'node' && selectedNodeName
              ? `节点「${selectedNodeName}」暂无${includeResolved ? '' : '未解决'}评论。`
              : `当前画布暂无${includeResolved ? '' : '未解决'}评论。`}
          </p>
        ) : (
          <ul aria-label="评论列表" className="grid gap-2">
            {visibleItems.map(renderCommentCard)}
          </ul>
        )}
      </div>

      {/* 发表评论输入区 */}
      <div className="grid shrink-0 gap-1.5 border-t border-separator pt-2.5">
        {!selectedNodeId ? (
          <p className="text-muted">请先在画布中单击选择一个节点，即可针对该步骤发表评论。</p>
        ) : !selectedNodeSaved ? (
          <p className="rounded-md bg-warning-soft px-2.5 py-2 text-warning-soft-foreground">
            节点「{selectedNodeName}」为当前草稿新增步骤，正式保存画布后即可发表评论。
          </p>
        ) : !canComment && data ? (
          <p className="rounded-md bg-surface-secondary px-2.5 py-2 text-muted">当前项目已归档，仅支持查看历史评论。</p>
        ) : (
          <>
            <div className="flex items-center justify-between gap-2 text-[11px] text-muted">
              <span className="truncate font-medium text-foreground" title={selectedNodeName}>
                评论节点：{selectedNodeName}
              </span>
              <span className="shrink-0 tabular-nums">{formatNumber(body.trim().length)} / 2,000</span>
            </div>
            <TextArea
              aria-label="发表节点评论"
              placeholder={`针对「${selectedNodeName}」写下核查意见或协作说明…`}
              rows={3}
              maxLength={2000}
              disabled={mutating || commentsQuery.isError}
              value={body}
              onChange={(e) => {
                setBody(e.target.value)
                if (createMutation.error) createMutation.reset()
              }}
            />
            <div className="flex justify-end">
              <Button
                size="sm"
                variant="primary"
                isDisabled={mutating || commentsQuery.isError || !body.trim()}
                isPending={createMutation.isPending}
                onPress={() => {
                  createMutation.mutate()
                }}
              >
                <Send size={12} aria-hidden />
                发表评论
              </Button>
            </div>
          </>
        )}
      </div>
    </section>
  )
}
