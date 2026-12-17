/**
 * 统一分析模型访问记录受权审阅弹窗（Q2-10 / #385）。
 *
 * 按需懒加载（React.lazy），遵循 DESIGN.md §6.4 居中弹窗与语义令牌规范：
 * - 普通成员仅可查看本人在当前受权画布与来源下的访问记录；
 * - 具备 audit:log:read 权限的合规审核员可切换「全租户受权审阅」（后端仍逐条校验当前画布与来源读权）；
 * - 明确区分主用成功、主备切换、上游失败/取消与调用前拦截（零外发、零字节、零 Token）；
 * - 严格按租户+身份+每次打开周期隔离查询，重开/切换身份不闪现未复核缓存（含统计），403/404 时完全隐藏旧数据；
 * - 零密钥、零业务原始行、零隐藏列名、零被抑制单元格数值。
 */

import { Alert, Button, Chip, Modal, Spinner } from '@heroui/react'
import {
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Shuffle,
  XCircle,
} from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  ErrorCode,
  type DatasetModelAccessLevel,
  type ListAnalysisModelAccessRecordsAccessScope,
  type ListAnalysisModelAccessRecordsParams,
  type ListAnalysisModelAccessRecordsRecheckResult,
  type ListAnalysisModelAccessRecordsScope,
  type ModelAccessRecordItem,
  type ModelAccessRecordItemAccessScope,
  type ModelAccessRecordItemAttempt,
  type ModelAccessRecordItemOutcome,
  type ModelAccessRecordItemRecheckResult,
} from '@/api/generated/model'
import {
  getListAnalysisModelAccessRecordsQueryKey,
  useListAnalysisModelAccessRecords,
} from '@/api/generated/react-query/analysis/analysis'
import { ProSelect } from '@/components/common/ProSelect'
import { ApiError } from '@/lib/api-client'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import { modelAccessLevelLabel } from './assistant'

export interface ModelAccessRecordsModalProps {
  isOpen: boolean
  onClose: () => void
  tenant: string | null
  /** 显式身份隔离键（accountId:employeeId:sessionVersion）；未传时自动读取 sessionManager 当前身份。 */
  actorKey?: string | null
  canvasId?: string | null
  canvasName?: string | null
  taskId?: string | null
  conversationId?: string | null
}

type ContextFilterMode = 'task' | 'conversation' | 'canvas' | 'all'

const ACCESS_SCOPE_LABELS: Readonly<Record<ModelAccessRecordItemAccessScope, string>> = {
  analysis_chat: '分析对话',
  autonomous_explore: '自主探索',
  proactive_insight: '主动洞察',
  rule_recommend: '规则映射推荐',
  dashboard_propose: 'AI 仪表盘提案',
}

const ATTEMPT_LABELS: Readonly<Record<ModelAccessRecordItemAttempt, string>> = {
  primary: '主模型',
  fallback: '备选切换',
  preflight: '流前门禁',
}

const OUTCOME_LABELS: Readonly<Record<ModelAccessRecordItemOutcome, string>> = {
  ok: '调用成功',
  timeout: '上游超时',
  rate_limited: '上游限流',
  server_error: '上游服务错误',
  auth_failed: '上游鉴权失败',
  bad_request: '上游请求错误',
  network: '上游网络异常',
  cancelled: '已取消',
  blocked: '调用前拦截',
}

const RECHECK_LABELS: Readonly<Record<ModelAccessRecordItemRecheckResult, string>> = {
  passed: '重验通过',
  fallback_denied: '备切重验拒绝',
  denied_tier: '档位不足拦截',
  denied_auth: '权限撤权拦截',
  denied_budget: '预算上限拦截',
  denied_quota: '套餐配额拦截',
  denied_stale: '基线过期拦截',
  cancelled: '执行已取消',
  upstream_failed: '上游异常',
}

const ACCESS_SCOPE_OPTIONS = [
  { value: '', label: '全部子场景' },
  { value: 'analysis_chat', label: '分析对话' },
  { value: 'autonomous_explore', label: '自主探索' },
  { value: 'proactive_insight', label: '主动洞察' },
  { value: 'rule_recommend', label: '规则映射推荐' },
  { value: 'dashboard_propose', label: 'AI 仪表盘提案' },
] as const

const RECHECK_OPTIONS = [
  { value: '', label: '全部门禁状态' },
  { value: 'passed', label: '重验通过' },
  { value: 'fallback_denied', label: '备切重验拒绝' },
  { value: 'denied_tier', label: '档位不足拦截' },
  { value: 'denied_auth', label: '权限撤权拦截' },
  { value: 'denied_budget', label: '预算上限拦截' },
  { value: 'denied_quota', label: '套餐配额拦截' },
  { value: 'denied_stale', label: '基线过期拦截' },
] as const

const LEVEL_OPTIONS = [
  { value: '', label: '全部发送档位' },
  { value: 'none', label: '禁止外发（零外发）' },
  { value: 'schema', label: '结构' },
  { value: 'summary', label: '汇总' },
  { value: 'sample', label: '样本' },
  { value: 'detail', label: '明细' },
] as const

function formatBytes(bytes: number): string {
  if (bytes <= 0) return '0 B'
  if (bytes < 1024) return `${formatNumber(bytes)} B`
  return `${(bytes / 1024).toFixed(1)} KB`
}

function formatCostCny(raw: string): string {
  const num = Number(raw)
  if (!Number.isFinite(num) || num <= 0) return '¥0.0000'
  return `¥${num.toFixed(4)}`
}

function formatRecordError(error: unknown, nonOkStatus?: number): string {
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.PERMISSION_DENIED:
        return '当前账号无权查看该范围的模型访问记录（可能已撤回画布、数据集或合规审计权限）。'
      case ErrorCode.NOT_FOUND:
        return '目标画布、任务或分析会话不存在，或您已不再具备访问权限。'
      case ErrorCode.RATE_LIMITED:
        return '查询过于频繁，请稍后重试。'
      default:
        return '加载模型访问记录失败，请稍后重试。'
    }
  }
  if (nonOkStatus === 403) {
    return '当前账号无权查看该范围的模型访问记录（可能已撤回画布、数据集或合规审计权限）。'
  }
  if (nonOkStatus === 404) {
    return '目标画布、任务或分析会话不存在，或您已不再具备访问权限。'
  }
  if (nonOkStatus === 429) {
    return '查询过于频繁，请稍后重试。'
  }
  return '网络异常或服务暂不可用，请稍后重试。'
}

function RecordStatusChip({ record }: { record: ModelAccessRecordItem }) {
  if (!record.dispatched_to_provider) {
    return (
      <Chip
        size="sm"
        variant="soft"
        color="warning"
        data-testid={`record-blocked-badge-${String(record.id)}`}
        className="h-5 gap-1 text-[11px] font-medium"
      >
        <ShieldAlert className="size-3" aria-hidden="true" />
        调用前拦截（零外发）
      </Chip>
    )
  }
  if (record.outcome === 'ok') {
    return (
      <Chip
        size="sm"
        variant="soft"
        color="success"
        data-testid={`record-dispatched-ok-${String(record.id)}`}
        className="h-5 gap-1 text-[11px] font-medium"
      >
        <CheckCircle2 className="size-3" aria-hidden="true" />
        已外发成功
      </Chip>
    )
  }
  return (
    <Chip
      size="sm"
      variant="soft"
      color="danger"
      data-testid={`record-dispatched-err-${String(record.id)}`}
      className="h-5 gap-1 text-[11px] font-medium"
    >
      <XCircle className="size-3" aria-hidden="true" />
      已外发 · {OUTCOME_LABELS[record.outcome]}
    </Chip>
  )
}

export function ModelAccessRecordsModal(props: ModelAccessRecordsModalProps) {
  const session = useStore(sessionManager.store, (s) => s.session)
  const sessionVersion = useStore(sessionManager.store, (s) => s.sessionVersion)
  const resolvedActorKey =
    props.actorKey ??
    `${session?.account.account_id ?? 'anon'}:${session?.employee?.employee_id ?? 'none'}:${String(sessionVersion)}`

  // 关闭时卸载内容，每次重新打开或身份/租户切换时以全新挂载周期强制重验，绝不闪现未复核缓存（含统计与审核视角）。
  if (!props.isOpen) return null
  return (
    <ModelAccessRecordsModalContent
      key={`${props.tenant ?? ''}:${resolvedActorKey}:${props.canvasId ?? ''}:${props.taskId ?? ''}:${props.conversationId ?? ''}`}
      {...props}
      resolvedActorKey={resolvedActorKey}
    />
  )
}

function ModelAccessRecordsModalContent({
  onClose,
  tenant,
  resolvedActorKey,
  canvasId,
  canvasName,
  taskId,
  conversationId,
}: ModelAccessRecordsModalProps & { resolvedActorKey: string }) {
  const defaultContextMode: ContextFilterMode = taskId
    ? 'task'
    : conversationId
      ? 'conversation'
      : canvasId
        ? 'canvas'
        : 'all'

  // 每次打开弹窗或手动刷新使用独立周期标记，避免 TanStack Query 复用上次关闭前的任何旧缓存。
  const [openEpoch, setOpenEpoch] = useState<string>(() => crypto.randomUUID())
  const [contextMode, setContextMode] = useState<ContextFilterMode>(defaultContextMode)
  const [auditScope, setAuditScope] = useState<ListAnalysisModelAccessRecordsScope>('mine')
  const [accessScope, setAccessScope] = useState<string>('')
  const [recheckFilter, setRecheckFilter] = useState<string>('')
  const [levelFilter, setLevelFilter] = useState<string>('')
  // BL-043：使用游标分页栈替代深页 offset，保障大租户翻页稳定不漏不重
  const [cursorStack, setCursorStack] = useState<Array<{ createdAt: string; id: number } | null>>([null])
  const [pageIndex, setPageIndex] = useState<number>(0)
  const pageSize = 20

  const resetPagination = () => {
    setCursorStack([null])
    setPageIndex(0)
  }

  const activeCursor = cursorStack[pageIndex] ?? null
  const displayPage = pageIndex + 1

  const queryParams = useMemo<ListAnalysisModelAccessRecordsParams>(() => {
    const params: ListAnalysisModelAccessRecordsParams = {
      scope: auditScope,
      page_size: pageSize,
    }
    if (activeCursor) {
      params.cursor_created_at = activeCursor.createdAt
      params.cursor_id = activeCursor.id
    } else {
      params.page = 1
    }
    if (contextMode === 'task' && taskId) {
      params.task_id = taskId
    } else if (contextMode === 'conversation' && conversationId) {
      params.conversation_id = conversationId
    } else if (contextMode === 'canvas' && canvasId) {
      params.canvas_id = canvasId
    }
    if (accessScope) {
      params.access_scope = accessScope as ListAnalysisModelAccessRecordsAccessScope
    }
    if (recheckFilter) {
      params.recheck_result = recheckFilter as ListAnalysisModelAccessRecordsRecheckResult
    }
    if (levelFilter) {
      params.effective_model_access_level = levelFilter as DatasetModelAccessLevel
    }
    return params
  }, [auditScope, activeCursor, contextMode, taskId, conversationId, canvasId, accessScope, recheckFilter, levelFilter])

  const queryKey = useMemo(
    () => [
      ...withTenantQueryKey(getListAnalysisModelAccessRecordsQueryKey(queryParams), tenant),
      resolvedActorKey,
      openEpoch,
    ],
    [queryParams, tenant, resolvedActorKey, openEpoch],
  )

  const recordsQuery = useListAnalysisModelAccessRecords(queryParams, {
    query: {
      queryKey,
      enabled: Boolean(tenant),
      retry: false,
      staleTime: 0,
      gcTime: 0,
      refetchOnMount: 'always',
    },
  })

  const nonOkStatus = recordsQuery.data && recordsQuery.data.status !== 200 ? recordsQuery.data.status : undefined
  const isAuthOrFetchError = recordsQuery.isError || nonOkStatus !== undefined
  const isChecking = recordsQuery.isPending || recordsQuery.isFetching
  const verifiedPayload =
    !isChecking && !isAuthOrFetchError && recordsQuery.data.status === 200 ? recordsQuery.data.data : undefined
  const hasVerifiedData = verifiedPayload !== undefined

  const items = useMemo(() => verifiedPayload?.items ?? [], [verifiedPayload?.items])
  const total = verifiedPayload?.total ?? 0
  const totalIsEstimated = Boolean(verifiedPayload?.total_is_estimated)
  const hasMore = Boolean(verifiedPayload?.has_more)
  const nextCursorCreatedAt = verifiedPayload?.next_cursor_created_at ?? null
  const nextCursorId = verifiedPayload?.next_cursor_id ?? null
  const canGoNext = Boolean(hasMore && nextCursorCreatedAt && nextCursorId != null)
  const canAuditTenant = Boolean(verifiedPayload?.can_audit_tenant)
  const totalPages = Math.max(1, Math.ceil(total / pageSize))

  const pageStats = useMemo(() => {
    let dispatched = 0
    let blocked = 0
    let tokens = 0
    let cost = 0
    for (const item of items) {
      if (item.dispatched_to_provider) {
        dispatched += 1
      } else {
        blocked += 1
      }
      tokens += item.input_tokens + item.output_tokens
      const parsedCost = Number(item.cost_cny)
      if (Number.isFinite(parsedCost)) cost += parsedCost
    }
    return { dispatched, blocked, tokens, cost }
  }, [items])

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog
          // React Flow 约定类名，防止底层画布拦截弹窗键盘事件
          // eslint-disable-next-line better-tailwindcss/no-unknown-classes
          className="nokey flex max-h-[min(86dvh,860px)] w-full max-w-[960px] flex-col overflow-hidden rounded-lg"
          data-testid="model-access-records-modal"
        >
          <Modal.CloseTrigger />
          <Modal.Header className="shrink-0">
            <div className="flex flex-wrap items-center justify-between gap-2 pe-6">
              <div className="flex min-w-0 items-center gap-2.5">
                <ShieldCheck className="size-5 shrink-0 text-accent" aria-hidden="true" />
                <div className="min-w-0">
                  <Modal.Heading>{canvasName ? `${canvasName} · 模型访问记录` : '分析模型访问记录'}</Modal.Heading>
                  <p className="mt-0.5 text-xs text-muted">
                    受权查询分析对话、自主探索与主动洞察的模型外发、主备切换、拦截重验与真实计量证据。
                  </p>
                </div>
              </div>
              <Button
                size="sm"
                variant="ghost"
                isDisabled={isChecking}
                aria-label="刷新模型访问记录"
                onPress={() => {
                  resetPagination()
                  setOpenEpoch(crypto.randomUUID())
                }}
              >
                <RefreshCw
                  className={`size-3.5 ${isChecking ? 'animate-spin motion-reduce:animate-none' : ''}`}
                  aria-hidden="true"
                />
                刷新
              </Button>
            </div>
          </Modal.Header>

          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-xs">
            <div className="grid gap-3">
              <div
                role="note"
                className="flex items-start gap-2 rounded-md border border-separator bg-surface-secondary/60 px-3 py-2 text-[11px] leading-relaxed text-muted"
              >
                <ShieldCheck className="mt-0.5 size-3.5 shrink-0 text-accent" aria-hidden="true" />
                <span>
                  安全与合规边界：本视图仅保留脱敏来源代号、生效访问档位、载荷指标与真实计量；严禁存储或展示 API
                  密钥、业务原始行、隐藏列名与被抑制小样本数值。
                </span>
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="对象范围切换">
                  {taskId && (
                    <Button
                      size="sm"
                      variant={contextMode === 'task' ? 'secondary' : 'outline'}
                      data-testid="records-ctx-task"
                      onPress={() => {
                        setContextMode('task')
                        resetPagination()
                      }}
                    >
                      当前探索任务
                    </Button>
                  )}
                  {conversationId && (
                    <Button
                      size="sm"
                      variant={contextMode === 'conversation' ? 'secondary' : 'outline'}
                      data-testid="records-ctx-conversation"
                      onPress={() => {
                        setContextMode('conversation')
                        resetPagination()
                      }}
                    >
                      当前分析会话
                    </Button>
                  )}
                  {canvasId && (
                    <Button
                      size="sm"
                      variant={contextMode === 'canvas' ? 'secondary' : 'outline'}
                      data-testid="records-ctx-canvas"
                      onPress={() => {
                        setContextMode('canvas')
                        resetPagination()
                      }}
                    >
                      当前画布
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant={contextMode === 'all' ? 'secondary' : 'outline'}
                    data-testid="records-ctx-all"
                    onPress={() => {
                      setContextMode('all')
                      resetPagination()
                    }}
                  >
                    全部受权画布
                  </Button>
                </div>

                {hasVerifiedData && canAuditTenant && (
                  <div className="flex items-center gap-1.5" role="group" aria-label="审计视角切换">
                    <Button
                      size="sm"
                      variant={auditScope === 'mine' ? 'primary' : 'outline'}
                      data-testid="records-scope-mine"
                      onPress={() => {
                        setAuditScope('mine')
                        resetPagination()
                      }}
                    >
                      本人记录
                    </Button>
                    <Button
                      size="sm"
                      variant={auditScope === 'tenant' ? 'primary' : 'outline'}
                      data-testid="records-scope-tenant"
                      onPress={() => {
                        setAuditScope('tenant')
                        resetPagination()
                      }}
                    >
                      全租户受权审阅
                    </Button>
                  </div>
                )}
              </div>

              <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                <ProSelect
                  size="sm"
                  aria-label="按调用子场景筛选"
                  data-testid="records-filter-scene"
                  value={accessScope}
                  options={ACCESS_SCOPE_OPTIONS}
                  onChange={(val) => {
                    setAccessScope(val)
                    resetPagination()
                  }}
                />
                <ProSelect
                  size="sm"
                  aria-label="按重验与拦截结果筛选"
                  data-testid="records-filter-recheck"
                  value={recheckFilter}
                  options={RECHECK_OPTIONS}
                  onChange={(val) => {
                    setRecheckFilter(val)
                    resetPagination()
                  }}
                />
                <ProSelect
                  size="sm"
                  aria-label="按发送档位筛选"
                  data-testid="records-filter-level"
                  value={levelFilter}
                  options={LEVEL_OPTIONS}
                  onChange={(val) => {
                    setLevelFilter(val)
                    resetPagination()
                  }}
                />
              </div>

              {hasVerifiedData && (
                <div
                  data-testid="records-summary-strip"
                  className="flex flex-wrap items-center gap-3 rounded-md border border-separator bg-surface-secondary/40 px-3 py-2 text-[11px] text-muted tabular-nums"
                >
                  <span data-testid="records-total-count" className="font-medium text-foreground">
                    {totalIsEstimated
                      ? `共 ${formatNumber(total)}+ 条受权记录（已达单次精确扫描上限）`
                      : `共 ${formatNumber(total)} 条受权记录`}
                  </span>
                  <span>本页实际外发：{formatNumber(pageStats.dispatched)} 次</span>
                  <span>本页调用前拦截：{formatNumber(pageStats.blocked)} 次</span>
                  <span>
                    本页真实消耗：{formatNumber(pageStats.tokens)} tokens（{formatCostCny(String(pageStats.cost))}）
                  </span>
                </div>
              )}

              {isChecking ? (
                <div
                  data-testid="records-loading-state"
                  className="flex items-center justify-center gap-2 py-10 text-muted"
                >
                  <Spinner size="sm" />
                  <span>正在核验权限并加载模型访问记录…</span>
                </div>
              ) : isAuthOrFetchError ? (
                <Alert status="danger" data-testid="records-error-alert">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Description>{formatRecordError(recordsQuery.error, nonOkStatus)}</Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : items.length === 0 ? (
                <div
                  data-testid="records-empty-state"
                  className="rounded-lg border border-separator bg-surface-secondary/30 px-6 py-10 text-center text-muted"
                >
                  当前筛选条件下暂无已授权的模型访问记录。
                </div>
              ) : (
                <ul className="grid gap-2" data-testid="records-list">
                  {items.map((record) => {
                    const sourceIds = record.source_ids ?? []
                    return (
                      <li
                        key={record.id}
                        data-testid={`model-access-record-${String(record.id)}`}
                        className={`grid gap-2 rounded-lg border p-3 ${
                          record.dispatched_to_provider
                            ? 'border-separator bg-surface'
                            : 'border-warning-border bg-warning-soft/20'
                        }`}
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <RecordStatusChip record={record} />
                            <Chip size="sm" variant="soft" color="default" className="h-5 text-[11px]">
                              {ACCESS_SCOPE_LABELS[record.access_scope]}
                            </Chip>
                            {record.attempt === 'fallback' ? (
                              <Chip
                                size="sm"
                                variant="soft"
                                color="accent"
                                data-testid={`record-fallback-badge-${String(record.id)}`}
                                className="h-5 gap-1 text-[11px]"
                              >
                                <Shuffle className="size-3" aria-hidden="true" />
                                {ATTEMPT_LABELS[record.attempt]}
                              </Chip>
                            ) : (
                              <Chip size="sm" variant="soft" color="default" className="h-5 text-[11px]">
                                {ATTEMPT_LABELS[record.attempt]}
                              </Chip>
                            )}
                            <Chip
                              size="sm"
                              variant="soft"
                              color={record.recheck_result === 'passed' ? 'success' : 'warning'}
                              className="h-5 text-[11px]"
                            >
                              {RECHECK_LABELS[record.recheck_result]}
                            </Chip>
                            <Chip size="sm" variant="soft" color="default" className="h-5 text-[11px]">
                              档位：{modelAccessLevelLabel(record.effective_model_access_level)}
                            </Chip>
                          </div>
                          <span className="text-[11px] text-muted tabular-nums">
                            {formatDateTimeMinute(record.created_at)}
                          </span>
                        </div>

                        <div className="grid grid-cols-1 gap-2 rounded-md border border-separator/80 bg-surface-secondary/40 px-2.5 py-2 text-[11px] tabular-nums sm:grid-cols-3">
                          <div className="grid gap-0.5">
                            <span className="text-muted">模型与凭据来源</span>
                            <span className="font-medium text-foreground">
                              {record.model_name
                                ? `${record.provider_code ?? '-'} / ${record.model_name}`
                                : '未调用外部模型'}
                            </span>
                            {record.key_source && (
                              <span className="text-[10px] text-muted">凭据：{record.key_source}</span>
                            )}
                          </div>

                          <div className="grid gap-0.5">
                            <span className="text-muted">外发载荷指标（零明文）</span>
                            <span className="font-medium text-foreground">
                              {formatBytes(record.payload_bytes)} · 目录 {formatNumber(record.catalog_count)} · 汇总{' '}
                              {formatNumber(record.group_count)} 组 · 样本 {formatNumber(record.sample_row_count)} 行
                            </span>
                          </div>

                          <div className="grid gap-0.5">
                            <span className="text-muted">真实计量与耗时</span>
                            <span className="font-medium text-foreground">
                              输入 {formatNumber(record.input_tokens)} / 输出 {formatNumber(record.output_tokens)}{' '}
                              tokens · {formatCostCny(record.cost_cny)} · {formatNumber(record.latency_ms)} ms
                            </span>
                          </div>
                        </div>

                        {record.denied_reason && (
                          <p className="font-mono text-[11px] text-warning-soft-foreground">
                            受控拦截原因码：{record.denied_reason}
                          </p>
                        )}

                        <div className="flex flex-wrap items-center justify-between gap-2 text-[10px] text-muted">
                          <div className="flex flex-wrap items-center gap-1">
                            <span>脱敏来源：</span>
                            {sourceIds.length > 0 ? (
                              sourceIds.map((srcId) => (
                                <span
                                  key={srcId}
                                  className="rounded-sm border border-separator bg-surface-secondary px-1.5 py-0.5 font-mono text-foreground"
                                >
                                  {srcId}
                                </span>
                              ))
                            ) : (
                              <span>无外部来源</span>
                            )}
                          </div>
                          <span className="font-mono break-all">
                            运行：{record.run_id} · 第 {formatNumber(record.request_no)} 次请求
                          </span>
                        </div>
                      </li>
                    )
                  })}
                </ul>
              )}
            </div>
          </Modal.Body>

          <Modal.Footer className="flex shrink-0 items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 text-xs text-muted tabular-nums">
              <Button
                size="sm"
                variant="outline"
                isDisabled={!hasVerifiedData || pageIndex <= 0 || isChecking}
                aria-label="上一页"
                onPress={() => {
                  setPageIndex((idx) => Math.max(0, idx - 1))
                }}
              >
                <ChevronLeft className="size-3.5" aria-hidden="true" />
                上一页
              </Button>
              <span data-testid="records-page-indicator">
                {totalIsEstimated || pageIndex > 0
                  ? `第 ${formatNumber(displayPage)} 页`
                  : `第 ${formatNumber(displayPage)} / ${formatNumber(totalPages)} 页`}
              </span>
              <Button
                size="sm"
                variant="outline"
                isDisabled={!hasVerifiedData || !canGoNext || isChecking}
                aria-label="下一页"
                onPress={() => {
                  if (!nextCursorCreatedAt || nextCursorId == null) return
                  const nextCursor = { createdAt: nextCursorCreatedAt, id: nextCursorId }
                  setCursorStack((prev) => {
                    const next = prev.slice(0, pageIndex + 1)
                    next.push(nextCursor)
                    return next
                  })
                  setPageIndex((idx) => idx + 1)
                }}
              >
                下一页
                <ChevronRight className="size-3.5" aria-hidden="true" />
              </Button>
            </div>
            <Button size="sm" variant="outline" onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

export default ModelAccessRecordsModal
