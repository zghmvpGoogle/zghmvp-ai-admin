/**
 * 节点逐行差异核查面板（#413 / BL-013，ADR 0024 Q21）。
 *
 * 严格遵循四项数据核查与隐私边界：
 * 1. 明确区分「本次实时重新核查（全量授权输入）」与草稿样例预览/既有缓存预览；
 * 2. 每次翻页、切换类别或刷新均按单调代次中止前序在途请求，并签发全新 run_id（若上游含临时 Excel 则每次重新签发单次票据，绝不复用）；
 * 3. 翻页与切换类别全程回传第 1 页签发的不可逆 snapshot_token；遇到 409 变化冲突、撤权或任意错误时立即清空旧数据与令牌，禁止假默认版本号；
 * 4. 涉人或受保护来源严格展示服务端阻断说明，零业务明细行外泄。
 */

import { Alert, Button, Chip, Spinner } from '@heroui/react'
import { ChevronLeft, ChevronRight, RefreshCw, SearchCheck, ShieldAlert } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'

import {
  ErrorCode,
  type NodeDiffInspectRequest,
  type NodeDiffInspectRequestCategory,
  type NodeDiffInspectResponse,
  type NodeDiffRowItemCategory,
  type Scalar,
} from '@/api/generated/model'
import { inspectAnalysisNodeDiff as inspectAnalysisNodeDiffRaw } from '@/api/generated/react-query/analysis/analysis'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatNumber } from '@/lib/format'
import { serializeRunParameters } from './model'

export const SUPPORTED_NODE_DIFF_TYPES = new Set([
  'deduplicate',
  'filter',
  'split',
  'missing_values',
  'trim',
  'convert_type',
  'standardize',
  'clean',
  'anomaly_detect',
  'org_match',
  'join',
  'lookup',
])

const CATEGORY_LABELS: Record<NodeDiffRowItemCategory, string> = {
  removed: '被删除行',
  modified: '修改前后对照',
  unmatched: '未匹配行',
  anomalous: '异常标记行',
}

const CATEGORY_COLORS: Record<NodeDiffRowItemCategory, 'danger' | 'accent' | 'warning' | 'default'> = {
  removed: 'danger',
  modified: 'accent',
  unmatched: 'warning',
  anomalous: 'warning',
}

export type InspectNodeDiffFn = (
  payload: NodeDiffInspectRequest,
  options?: { signal?: AbortSignal },
) => Promise<NodeDiffInspectResponse>

const DEFAULT_INSPECT_API: InspectNodeDiffFn = async (payload, options) => {
  const res = await inspectAnalysisNodeDiffRaw(payload, { signal: options?.signal })
  if (res.status !== 200) throw new Error('节点逐行差异核查失败')
  return res.data
}

export interface PreparedExcelDiffInputs {
  run_id?: string
  excel_inputs?: Record<string, string>
}

export interface NodeDiffPanelContext {
  canvasId?: string | null
  canvasVersion?: number | null
  candidate: boolean
  draftPayload?: NodeDiffInspectRequest['draft']
  /** 画布草稿/参数修订标识，变化时自动重置分页并重新核查第 1 页。 */
  revisionKey?: string
  parameters?: Record<string, Scalar>
  /** 当前目标节点上游是否存在临时 Excel 输入节点。 */
  hasExcelUpstream?: boolean
  /** 每次翻页/切类/刷新时由上层生成全新 run_id 与对应单次有效本地 Excel 票据，绝不复用已消费票据。 */
  prepareExcelInputs?: (nodeId: string) => Promise<PreparedExcelDiffInputs | null>
  nodeId: string
  nodeType: string
  port: string
  /** 当前画布是否有既有草稿/缓存预览，用于在界面明确区分本次实时核查与先前预览。 */
  hasPriorPreview?: boolean
  isPriorSamplePreview?: boolean
}

export interface NodeDiffPanelProps {
  context: NodeDiffPanelContext
  inspectApi?: InspectNodeDiffFn
}

function formatDiffScalar(v: Scalar | null | undefined): string {
  if (v === null || v === undefined) return EMPTY_DISPLAY
  if (typeof v === 'number') return formatNumber(v, { maximumFractionDigits: 6 })
  if (typeof v === 'boolean') return v ? '是' : '否'
  return v
}

function isSnapshotChangedConflict(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false
  if (error.code !== ErrorCode.OBJECT_VERSION_CONFLICT) return false
  const detail = error.detail as Record<string, unknown> | undefined
  return detail?.conflict_kind === 'node_diff_snapshot_changed' || detail?.reason === 'node_diff_snapshot_changed'
}

function getInitialValidationError(context: NodeDiffPanelContext): string | null {
  if (!SUPPORTED_NODE_DIFF_TYPES.has(context.nodeType)) return null
  if (context.candidate) {
    return context.draftPayload ? null : '草稿定义暂未就绪，无法发起逐行差异核查。'
  }
  return context.canvasId && context.canvasVersion != null ? null : '正式画布标识或版本号缺失，请重新打开画布后再核查。'
}

export function NodeDiffPanel({ context, inspectApi = DEFAULT_INSPECT_API }: NodeDiffPanelProps) {
  const paramsSig = serializeRunParameters(context.parameters)
  const contextKey = `${context.canvasId ?? 'new'}:${String(context.canvasVersion ?? 'none')}:${String(context.candidate)}:${context.revisionKey ?? ''}:${paramsSig}:${context.nodeId}:${context.port}`
  return <NodeDiffPanelInner key={contextKey} context={context} inspectApi={inspectApi} />
}

function NodeDiffPanelInner({ context, inspectApi = DEFAULT_INSPECT_API }: NodeDiffPanelProps) {
  const initialError = getInitialValidationError(context)
  const canAutoLoad = SUPPORTED_NODE_DIFF_TYPES.has(context.nodeType) && initialError === null
  const [data, setData] = useState<NodeDiffInspectResponse | null>(null)
  const [snapshotToken, setSnapshotToken] = useState<string | null>(null)
  const [category, setCategory] = useState<NodeDiffInspectRequestCategory>('auto')
  const [page, setPage] = useState(1)
  const [loading, setLoading] = useState(canAutoLoad)
  const [snapshotConflict, setSnapshotConflict] = useState(false)
  const [errorMessage, setErrorMessage] = useState<string | null>(initialError)
  const pageSize = 20

  const activeControllerRef = useRef<AbortController | null>(null)
  const requestGenRef = useRef(0)

  const abortInFlight = useCallback(() => {
    requestGenRef.current += 1
    activeControllerRef.current?.abort()
    activeControllerRef.current = null
  }, [])

  const performInspect = useCallback(
    async (opts: {
      targetPage: number
      targetCategory: NodeDiffInspectRequestCategory
      expectedToken: string | null
      gen: number
      controller: AbortController
    }) => {
      try {
        // 每次请求生成全新 run_id；含临时 Excel 上游时，每页均重新申请绑定该新 run_id 的单次有效票据
        let runId: string = crypto.randomUUID()
        let excelInputs: Record<string, string> | undefined

        if (context.hasExcelUpstream) {
          if (!context.prepareExcelInputs) {
            await Promise.resolve()
            if (opts.controller.signal.aborted || opts.gen !== requestGenRef.current) return
            setData(null)
            setSnapshotToken(null)
            setErrorMessage('上游包含临时表格节点，请先在画布中挂载本地表格文件后再核查。')
            return
          }
          const prepared = await context.prepareExcelInputs(context.nodeId)
          if (opts.controller.signal.aborted || opts.gen !== requestGenRef.current) return
          if (
            !prepared ||
            !prepared.run_id ||
            !prepared.excel_inputs ||
            Object.keys(prepared.excel_inputs).length === 0
          ) {
            setData(null)
            setSnapshotToken(null)
            setErrorMessage('已取消本次临时表格凭据确认，未发起逐行差异核查。')
            return
          }
          runId = prepared.run_id
          excelInputs = prepared.excel_inputs
        }

        const requestBody: NodeDiffInspectRequest = context.candidate
          ? {
              run_id: runId,
              candidate: true,
              ...(context.canvasId ? { canvas_id: context.canvasId } : {}),
              draft: context.draftPayload ?? null,
              node_id: context.nodeId,
              port: context.port,
              category: opts.targetCategory,
              page: opts.targetPage,
              page_size: pageSize,
              ...(opts.expectedToken ? { expected_snapshot_token: opts.expectedToken } : {}),
              ...(context.parameters ? { parameters: context.parameters } : {}),
              ...(excelInputs ? { excel_inputs: excelInputs } : {}),
            }
          : {
              run_id: runId,
              candidate: false,
              canvas_id: context.canvasId,
              version: context.canvasVersion,
              node_id: context.nodeId,
              port: context.port,
              category: opts.targetCategory,
              page: opts.targetPage,
              page_size: pageSize,
              ...(opts.expectedToken ? { expected_snapshot_token: opts.expectedToken } : {}),
              ...(context.parameters ? { parameters: context.parameters } : {}),
              ...(excelInputs ? { excel_inputs: excelInputs } : {}),
            }

        const resp = await inspectApi(requestBody, { signal: opts.controller.signal })
        if (opts.controller.signal.aborted || opts.gen !== requestGenRef.current) return
        setData(resp)
        setSnapshotToken(resp.snapshot_token ?? null)
        setPage(resp.page ?? opts.targetPage)
        if (resp.active_category) {
          setCategory(resp.active_category)
        }
      } catch (err: unknown) {
        if (opts.controller.signal.aborted || opts.gen !== requestGenRef.current) return
        // 遇到冲突、撤权或任意错误时一律清空旧数据与旧快照令牌，杜绝残留过时或已撤权明细
        setData(null)
        setSnapshotToken(null)
        if (isSnapshotChangedConflict(err)) {
          setSnapshotConflict(true)
          setErrorMessage(null)
          return
        }
        if (isGloballyHandledClientError(err)) return
        if (err instanceof ApiError) {
          if (err.code === ErrorCode.PERMISSION_DENIED || err.status === 403 || err.status === 404) {
            setErrorMessage('当前账号缺少逐行差异核查、画布或目标数据集运行权限。')
          } else if (err.code === ErrorCode.OBJECT_VERSION_CONFLICT) {
            setErrorMessage('画布版本已变更，请先刷新后再重新核查。')
          } else {
            setErrorMessage('节点逐行差异核查未通过校验，请先确认节点配置完整。')
          }
          return
        }
        setErrorMessage(
          err instanceof Error && err.message.trim()
            ? err.message.trim()
            : '网络或服务异常，未能完成逐行差异核查，请重试。',
        )
      } finally {
        if (activeControllerRef.current === opts.controller) {
          activeControllerRef.current = null
        }
        if (!opts.controller.signal.aborted && opts.gen === requestGenRef.current) {
          setLoading(false)
        }
      }
    },
    [context, inspectApi],
  )

  const runInspect = useCallback(
    async (opts: {
      targetPage: number
      targetCategory: NodeDiffInspectRequestCategory
      expectedToken: string | null
    }) => {
      abortInFlight()
      if (!SUPPORTED_NODE_DIFF_TYPES.has(context.nodeType)) {
        setLoading(false)
        return
      }

      // 严禁伪造默认版本号（Fail-Fast）
      const validationErr = getInitialValidationError(context)
      if (validationErr) {
        setData(null)
        setSnapshotToken(null)
        setSnapshotConflict(false)
        setErrorMessage(validationErr)
        setLoading(false)
        return
      }

      const gen = requestGenRef.current
      const controller = new AbortController()
      activeControllerRef.current = controller

      setLoading(true)
      setErrorMessage(null)
      setSnapshotConflict(false)
      await performInspect({ ...opts, gen, controller })
    },
    [abortInFlight, context, performInspect],
  )

  // 挂载时发起首次第 1 页实时核查，卸载或 contextKey 变更时立即中止在途请求
  useEffect(() => {
    if (!canAutoLoad) return
    abortInFlight()
    const gen = requestGenRef.current
    const controller = new AbortController()
    activeControllerRef.current = controller
    void performInspect({ targetPage: 1, targetCategory: 'auto', expectedToken: null, gen, controller })
    return () => {
      abortInFlight()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  if (!SUPPORTED_NODE_DIFF_TYPES.has(context.nodeType)) {
    return (
      <div className="flex flex-col items-center justify-center gap-2 p-6 text-center text-xs text-muted">
        <SearchCheck className="size-5 text-muted" aria-hidden="true" />
        <p className="font-medium text-foreground">当前节点类型不支持逐行差异核查</p>
        <p>
          逐行差异核查适用于去重、筛选、分流、空值处理、去空白、类型转换、业务标准化、清洗、异常检测、组织匹配与表关联节点。
        </p>
      </div>
    )
  }

  const totalPages = data ? Math.max(1, Math.ceil((data.total ?? 0) / (data.page_size ?? pageSize))) : 1
  const columns = data ? Object.keys(data.columns ?? {}) : []
  const highlightSet = new Set(data?.highlight_columns ?? [])

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-2.5 overflow-hidden p-3 text-xs" data-testid="node-diff-panel">
      {/* 顶部实时核查标识与刷新控制 */}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary/50 px-2.5 py-1.5">
        <div className="flex flex-wrap items-center gap-1.5">
          <Chip size="sm" variant="soft" color="accent" data-testid="node-diff-live-badge">
            本次实时重新核查（全量授权输入）
          </Chip>
          {context.candidate && (
            <Chip size="sm" variant="soft" color="warning">
              {context.isPriorSamplePreview ? '独立于草稿样例预览' : '草稿候选实时重算'}
            </Chip>
          )}
          {!context.candidate && context.hasPriorPreview && (
            <span className="text-[11px] text-muted">独立于先前结果预览，按当前最新授权输入逐行重算</span>
          )}
        </div>
        <Button
          size="sm"
          variant="outline"
          className="h-6 gap-1 px-2 text-xs"
          data-testid="node-diff-refresh-btn"
          onPress={() => {
            void runInspect({ targetPage: 1, targetCategory: 'auto', expectedToken: null })
          }}
        >
          <RefreshCw className="size-3" aria-hidden="true" />
          从第 1 页重新核查
        </Button>
      </div>

      {/* 翻页期间上游输入变化 409 冲突提示 */}
      {snapshotConflict && (
        <Alert status="warning" data-testid="node-diff-snapshot-conflict">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>上游输入数据、文件批次、行顺序或运行参数已变化</Alert.Title>
            <Alert.Description>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span>为避免翻页行号错位或漏行，已拦截本次翻页并清空旧页内容，请从第 1 页重新核查最新差异。</span>
                <Button
                  size="sm"
                  variant="primary"
                  className="h-6 px-2.5 text-xs"
                  data-testid="node-diff-conflict-reload-btn"
                  onPress={() => {
                    void runInspect({ targetPage: 1, targetCategory: 'auto', expectedToken: null })
                  }}
                >
                  从第 1 页重新核查
                </Button>
              </div>
            </Alert.Description>
          </Alert.Content>
        </Alert>
      )}

      {errorMessage && (
        <Alert status="danger" role="alert" data-testid="node-diff-error">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>核查未完成</Alert.Title>
            <Alert.Description>{errorMessage}</Alert.Description>
          </Alert.Content>
        </Alert>
      )}

      {loading && !data ? (
        <div className="flex flex-1 items-center justify-center gap-2 py-8 text-muted">
          <Spinner size="sm" />
          <span>正在按同次隔离执行核查节点逐行差异…</span>
        </div>
      ) : data?.protected_blocked ? (
        <div
          role="status"
          data-testid="node-diff-protected-blocked"
          className="flex items-start gap-2.5 rounded-lg border border-warning-border bg-warning-soft p-3.5 text-warning-soft-foreground"
        >
          <ShieldAlert className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
          <div className="grid gap-1">
            <span className="font-semibold">涉人或受保护来源已拦截逐行差异核查</span>
            <p className="text-xs opacity-90">
              {data.protected_reason ?? '涉人或受保护来源禁止查看逐行明细与行级差异，仅允许查看保护汇总与列结构。'}
            </p>
          </div>
        </div>
      ) : data ? (
        <>
          {/* 差异类别切换与统计摘要 */}
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5" role="tablist" aria-label="差异类别">
              {(data.available_categories ?? []).map((cat) => {
                const count = data.counts?.[cat] ?? 0
                const isActive = (data.active_category ?? category) === cat
                return (
                  <Button
                    key={cat}
                    size="sm"
                    variant={isActive ? 'secondary' : 'ghost'}
                    className="h-6 gap-1 px-2 text-xs tabular-nums"
                    data-testid={`node-diff-cat-${cat}`}
                    onPress={() => {
                      setCategory(cat)
                      void runInspect({
                        targetPage: 1,
                        targetCategory: cat,
                        expectedToken: snapshotToken,
                      })
                    }}
                  >
                    <span>{CATEGORY_LABELS[cat]}</span>
                    <Chip size="sm" variant="soft" color={CATEGORY_COLORS[cat]} className="h-4 px-1 text-[10px]">
                      {formatNumber(count)}
                    </Chip>
                  </Button>
                )
              })}
            </div>
            <div className="flex flex-wrap items-center gap-2 text-[11px] text-muted tabular-nums">
              {data.counts?.input_rows !== undefined && <span>输入 {formatNumber(data.counts.input_rows)} 行</span>}
              {data.counts?.output_rows !== undefined && <span>输出 {formatNumber(data.counts.output_rows)} 行</span>}
              <span>本类共 {formatNumber(data.total ?? 0)} 行</span>
            </div>
          </div>

          {/* 差异明细表 */}
          {(data.rows?.length ?? 0) === 0 ? (
            <div className="flex flex-1 items-center justify-center rounded-md border border-dashed border-separator bg-surface-secondary/30 p-6 text-muted">
              当前类别下无差异记录（所有行均通过或未发生变更）。
            </div>
          ) : (
            <div className="min-h-0 flex-1 overflow-auto rounded-md border border-separator">
              <table className="w-full border-separate border-spacing-0 text-left text-xs">
                <thead>
                  <tr className="bg-surface-secondary text-foreground">
                    <th className="sticky top-0 border-b border-separator bg-surface-secondary px-2.5 py-1.5 font-semibold whitespace-nowrap">
                      原行号
                    </th>
                    <th className="sticky top-0 border-b border-separator bg-surface-secondary px-2.5 py-1.5 font-semibold whitespace-nowrap">
                      差异说明
                    </th>
                    {columns.map((col) => (
                      <th
                        key={col}
                        className={`sticky top-0 border-b border-separator bg-surface-secondary px-2.5 py-1.5 font-semibold whitespace-nowrap ${
                          highlightSet.has(col) ? 'text-accent' : ''
                        }`}
                      >
                        {col}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {(data.rows ?? []).map((row, idx) => {
                    const changeByCol = new Map((row.changes ?? []).map((c) => [c.column, c]))
                    return (
                      <tr key={`${String(row.row_index)}-${String(idx)}`} className="hover:bg-surface-secondary/60">
                        <td className="border-b border-separator px-2.5 py-1.5 font-mono font-medium whitespace-nowrap text-muted tabular-nums">
                          #{formatNumber(row.row_index)}
                        </td>
                        <td className="border-b border-separator px-2.5 py-1.5 whitespace-nowrap">
                          <Chip size="sm" variant="soft" color={CATEGORY_COLORS[row.category]}>
                            {row.reason}
                          </Chip>
                        </td>
                        {columns.map((col) => {
                          const chg = changeByCol.get(col)
                          if (chg) {
                            return (
                              <td
                                key={col}
                                className="border-b border-separator bg-accent-soft/30 px-2.5 py-1.5 whitespace-nowrap tabular-nums"
                              >
                                <span className="text-muted line-through">{formatDiffScalar(chg.before)}</span>
                                <span className="mx-1 text-muted">→</span>
                                <span className="font-semibold text-accent-soft-foreground">
                                  {formatDiffScalar(chg.after)}
                                </span>
                              </td>
                            )
                          }
                          return (
                            <td
                              key={col}
                              className={`border-b border-separator px-2.5 py-1.5 whitespace-nowrap text-foreground tabular-nums ${
                                highlightSet.has(col) ? 'font-medium' : ''
                              }`}
                            >
                              {formatDiffScalar(row.values[col])}
                            </td>
                          )
                        })}
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}

          {/* 分页栏 */}
          <div className="flex flex-wrap items-center justify-between gap-2 pt-0.5 text-[11px] text-muted tabular-nums">
            <span>
              第 {formatNumber(page)} / {formatNumber(totalPages)} 页 · 共 {formatNumber(data.total ?? 0)}{' '}
              条差异行（含重复副本）
            </span>
            <div className="flex items-center gap-1">
              <Button
                size="sm"
                variant="outline"
                className="h-6 px-2 text-xs"
                isDisabled={loading || page <= 1}
                data-testid="node-diff-prev-page"
                onPress={() => {
                  void runInspect({
                    targetPage: Math.max(1, page - 1),
                    targetCategory: data.active_category ?? category,
                    expectedToken: snapshotToken,
                  })
                }}
              >
                <ChevronLeft className="size-3.5" aria-hidden="true" />
                上一页
              </Button>
              <Button
                size="sm"
                variant="outline"
                className="h-6 px-2 text-xs"
                isDisabled={loading || page >= totalPages}
                data-testid="node-diff-next-page"
                onPress={() => {
                  void runInspect({
                    targetPage: Math.min(totalPages, page + 1),
                    targetCategory: data.active_category ?? category,
                    expectedToken: snapshotToken,
                  })
                }}
              >
                下一页
                <ChevronRight className="size-3.5" aria-hidden="true" />
              </Button>
            </div>
          </div>
        </>
      ) : null}
    </div>
  )
}
