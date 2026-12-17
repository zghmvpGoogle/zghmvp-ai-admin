/**
 * 数据集上游血缘、下游可见影响面与派生快照刷新弹窗（P2-05 / #340，ADR 0024 Q14/Q15）。
 *
 * 遵循 DESIGN.md 第 6.4 节居中弹窗规范：
 * - 对接 getAnalysisDatasetLineage 与 refreshAnalysisDerivedDataset
 * - 展示上游来源数据集（版本、输入版本、所需操作、存续状态）、来源画布/节点/规则版本
 * - 展示下游当前账号有权查看的受影响画布、派生数据集、仪表盘与报告清单
 * - 对派生数据集提供「刷新快照」操作并按乐观锁 expected_version 提交重算。
 */

import { Alert, Button, Chip, Modal, Spinner } from '@heroui/react'
import { CheckCircle2, ExternalLink, GitBranch, Network, RefreshCw } from 'lucide-react'
import { useEffect, useState } from 'react'

import {
  ErrorCode,
  type DatasetItem,
  type DatasetLineageAndImpact,
  type DerivedDatasetChange,
  type DerivedDatasetRefresh,
  type LineageDownstreamAssetRef,
} from '@/api/generated/model'
import {
  getAnalysisDatasetLineage as getAnalysisDatasetLineageRaw,
  refreshAnalysisDerivedDataset as refreshAnalysisDerivedDatasetRaw,
} from '@/api/generated/react-query/analysis/analysis'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatNumber } from '@/lib/format'

export interface DatasetLineageApi {
  getLineage: (datasetId: string, options?: { signal?: AbortSignal }) => Promise<DatasetLineageAndImpact>
  refreshDerived: (
    datasetId: string,
    payload: DerivedDatasetRefresh,
    options?: { signal?: AbortSignal },
  ) => Promise<DerivedDatasetChange>
}

const DEFAULT_API: DatasetLineageApi = {
  getLineage: async (datasetId, options) => {
    const res = await getAnalysisDatasetLineageRaw(datasetId, { signal: options?.signal })
    if (res.status !== 200) throw new Error('加载血缘与影响面失败')
    return res.data
  },
  refreshDerived: async (datasetId, payload, options) => {
    const res = await refreshAnalysisDerivedDatasetRaw(datasetId, payload, { signal: options?.signal })
    if (res.status !== 200) throw new Error('刷新派生快照失败')
    return res.data
  },
}

const KIND_LABELS: Record<string, string> = {
  employees: '员工授权视图',
  departments: '部门授权视图',
  external: '外部只读表',
  file: '持久文件集',
  derived: '派生数据集',
}

function resolveLineageError(error: unknown, context: 'load' | 'refresh'): string | null {
  if (isGloballyHandledClientError(error)) return null
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.PERMISSION_DENIED:
        return context === 'refresh'
          ? '当前账号缺少刷新派生快照所需的画布或上游数据源授权。'
          : '当前账号无权查看该数据集的血缘信息。'
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        return '派生数据集版本已更新，请刷新血缘信息后重试。'
      case ErrorCode.VALIDATION_FAILED:
        return '该派生数据集上游依赖不满足刷新条件，请检查来源画布与数据集状态。'
      case ErrorCode.NOT_FOUND:
        return '目标数据集或来源画布不存在，或当前账号无权查看。'
      case ErrorCode.ANALYSIS_TIMEOUT:
        return '服务端重算派生快照超时，请稍后重试。'
      default:
        return context === 'refresh' ? '刷新快照失败，请稍后重试。' : '加载血缘与影响面失败，请稍后重试。'
    }
  }
  return '网络异常，未能完成操作，请重试。'
}

function DownstreamSection({
  title,
  items,
  onOpenCanvas,
  testId,
}: {
  title: string
  items: readonly LineageDownstreamAssetRef[]
  onOpenCanvas?: (canvasId: string) => void
  testId: string
}) {
  return (
    <div className="grid gap-1.5 rounded-md border border-separator bg-surface-secondary/40 p-2.5" data-testid={testId}>
      <div className="flex items-center justify-between gap-2 text-xs">
        <span className="font-medium text-foreground">{title}</span>
        <Chip size="sm" variant="soft" className="tabular-nums">
          {formatNumber(items.length)} 项
        </Chip>
      </div>
      {items.length === 0 ? (
        <p className="text-[11px] text-muted">暂无可见受影响资产</p>
      ) : (
        <ul className="grid gap-1">
          {items.map((ref) => (
            <li
              key={`${ref.asset_type}-${ref.asset_id}`}
              className="flex flex-wrap items-center justify-between gap-2 rounded-sm border border-separator/80 bg-surface px-2.5 py-1.5 text-xs"
            >
              <div className="flex min-w-0 items-center gap-1.5">
                <span className="truncate font-medium text-foreground" title={ref.name}>
                  {ref.name}
                </span>
                <Chip size="sm" variant="soft" color={ref.direct ? 'accent' : 'default'}>
                  {ref.direct ? '直接依赖' : '间接依赖'}
                </Chip>
              </div>
              {ref.asset_type === 'canvas' && onOpenCanvas && (
                <Button
                  size="sm"
                  variant="ghost"
                  className="h-6 gap-1 px-2 text-xs"
                  onPress={() => {
                    onOpenCanvas(ref.asset_id)
                  }}
                >
                  <ExternalLink className="size-3" aria-hidden="true" />
                  打开画布
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

export interface LineageDrawerProps {
  isOpen: boolean
  onClose: () => void
  dataset: DatasetItem
  canRefresh?: boolean
  onOpenCanvas?: (canvasId: string) => void
  onRefreshed?: (result: DerivedDatasetChange) => void
  api?: DatasetLineageApi
}

export function LineageDrawer(props: LineageDrawerProps) {
  if (!props.isOpen) return null
  return <LineageDrawerContent key={`${props.dataset.id}:${String(props.dataset.version)}`} {...props} />
}

function LineageDrawerContent({
  onClose,
  dataset,
  canRefresh = false,
  onOpenCanvas,
  onRefreshed,
  api = DEFAULT_API,
}: LineageDrawerProps) {
  const [lineage, setLineage] = useState<DatasetLineageAndImpact | null>(null)
  const [reloadTick, setReloadTick] = useState(0)
  const [loadedTick, setLoadedTick] = useState(-1)
  const [refreshing, setRefreshing] = useState(false)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [refreshResult, setRefreshResult] = useState<DerivedDatasetChange | null>(null)

  const loading = loadedTick !== reloadTick

  useEffect(() => {
    let cancelled = false
    void api
      .getLineage(dataset.id)
      .then((data) => {
        if (cancelled) return
        setLineage(data)
        setErrorMessage(null)
      })
      .catch((error: unknown) => {
        if (cancelled) return
        const msg = resolveLineageError(error, 'load')
        if (msg) setErrorMessage(msg)
      })
      .finally(() => {
        if (!cancelled) setLoadedTick(reloadTick)
      })
    return () => {
      cancelled = true
    }
  }, [api, dataset.id, reloadTick])

  const handleRefreshSnapshot = async () => {
    if (refreshing) return
    const expectedVersion = lineage?.dataset_version ?? dataset.version
    setRefreshing(true)
    setErrorMessage(null)
    setRefreshResult(null)
    try {
      const result = await api.refreshDerived(dataset.id, { expected_version: expectedVersion })
      setRefreshResult(result)
      onRefreshed?.(result)
      setReloadTick((n) => n + 1)
    } catch (error) {
      const msg = resolveLineageError(error, 'refresh')
      if (msg) setErrorMessage(msg)
    } finally {
      setRefreshing(false)
    }
  }

  const isDerived = lineage?.is_derived ?? dataset.kind === 'derived'
  const ruleEntries = Object.entries(lineage?.rule_versions ?? {})

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !refreshing) onClose()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[820px] flex-col overflow-hidden rounded-lg">
          <Modal.CloseTrigger isDisabled={refreshing} />
          <Modal.Header className="shrink-0">
            <div className="flex items-center justify-between gap-2 pe-6">
              <div className="flex min-w-0 items-center gap-2.5">
                <Network className="size-5 shrink-0 text-accent" aria-hidden="true" />
                <div className="min-w-0">
                  <Modal.Heading>{dataset.name} · 血缘与影响面</Modal.Heading>
                  <p className="mt-0.5 text-xs text-muted">
                    追溯上游数据来源、来源画布与规则版本，并核查下游当前有权查看的受影响资产。
                  </p>
                </div>
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                {isDerived && canRefresh && (
                  <Button
                    size="sm"
                    variant="primary"
                    isPending={refreshing}
                    isDisabled={loading || refreshing}
                    data-testid="lineage-refresh-snapshot-btn"
                    onPress={() => {
                      void handleRefreshSnapshot()
                    }}
                  >
                    <RefreshCw className="size-3.5" aria-hidden="true" />
                    {refreshing ? '重算快照中…' : '刷新快照'}
                  </Button>
                )}
              </div>
            </div>
          </Modal.Header>

          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-sm">
            <div className="grid min-w-0 gap-4">
              {errorMessage && (
                <Alert status="danger" role="alert" data-testid="lineage-error-alert">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>操作未完成</Alert.Title>
                    <Alert.Description>{errorMessage}</Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {refreshResult && (
                <Alert status="success" data-testid="lineage-refresh-success">
                  <Alert.Indicator>
                    <CheckCircle2 className="size-4" aria-hidden="true" />
                  </Alert.Indicator>
                  <Alert.Content>
                    <Alert.Title>派生数据集快照已刷新</Alert.Title>
                    <Alert.Description>
                      新快照版本 v{formatNumber(refreshResult.snapshot_version)}（数据集 v
                      {formatNumber(refreshResult.version)}）· 共 {formatNumber(refreshResult.row_count)} 行
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {loading ? (
                <div className="flex items-center gap-2 rounded-lg border border-separator bg-surface-secondary px-3.5 py-6 text-xs text-muted">
                  <Spinner size="sm" />
                  <span>正在分析血缘与下游影响面…</span>
                </div>
              ) : lineage ? (
                <>
                  {/* 概览元数据 */}
                  <section
                    aria-label="数据集血缘摘要"
                    className="grid gap-2.5 rounded-lg border border-separator bg-surface-secondary/50 p-3.5 text-xs"
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <Chip size="sm" variant="soft" color="accent">
                        {KIND_LABELS[lineage.dataset_kind] ?? lineage.dataset_kind}
                      </Chip>
                      <Chip size="sm" variant="soft" className="tabular-nums">
                        数据集 v{formatNumber(lineage.dataset_version)}
                      </Chip>
                      {lineage.snapshot_version != null && (
                        <Chip size="sm" variant="soft" color="success" className="tabular-nums">
                          快照 v{formatNumber(lineage.snapshot_version)}
                        </Chip>
                      )}
                      {lineage.input_version != null && (
                        <Chip size="sm" variant="soft" className="tabular-nums">
                          输入版本 v{formatNumber(lineage.input_version)}
                        </Chip>
                      )}
                      <Chip size="sm" variant="soft" className="ms-auto tabular-nums">
                        可见受影响资产：{formatNumber(lineage.total_downstream_affected)} 项
                      </Chip>
                    </div>

                    {lineage.is_derived && (
                      <dl className="grid grid-cols-1 gap-2 rounded-md border border-separator bg-surface p-2.5 sm:grid-cols-2">
                        <div className="flex flex-col gap-0.5">
                          <dt className="text-muted">来源画布</dt>
                          <dd className="flex flex-wrap items-center gap-2 font-medium text-foreground">
                            <span>
                              {lineage.source_canvas_name || lineage.source_canvas_id || EMPTY_DISPLAY}
                              {lineage.source_canvas_version != null
                                ? ` (v${formatNumber(lineage.source_canvas_version)})`
                                : ''}
                            </span>
                            {lineage.source_canvas_id && onOpenCanvas && (
                              <Button
                                size="sm"
                                variant="ghost"
                                className="h-5 gap-1 px-1.5 text-[11px]"
                                onPress={() => {
                                  const targetId = lineage.source_canvas_id
                                  if (targetId) {
                                    onClose()
                                    onOpenCanvas(targetId)
                                  }
                                }}
                              >
                                <GitBranch className="size-3" aria-hidden="true" />
                                打开画布
                              </Button>
                            )}
                          </dd>
                        </div>
                        <div className="flex flex-col gap-0.5">
                          <dt className="text-muted">来源节点与端口</dt>
                          <dd className="font-mono text-foreground">
                            {lineage.source_node_id
                              ? `${lineage.source_node_id}（${lineage.source_port ?? 'output'}）`
                              : EMPTY_DISPLAY}
                          </dd>
                        </div>
                        {lineage.plan_sha256 && (
                          <div className="flex flex-col gap-0.5 sm:col-span-2">
                            <dt className="text-muted">执行计划 SHA-256</dt>
                            <dd className="font-mono break-all text-muted">{lineage.plan_sha256}</dd>
                          </div>
                        )}
                        {ruleEntries.length > 0 && (
                          <div className="flex flex-col gap-1 sm:col-span-2">
                            <dt className="text-muted">引用的标准化规则版本</dt>
                            <dd className="flex flex-wrap gap-1">
                              {ruleEntries.map(([ruleId, ruleVers]) => (
                                <Chip key={ruleId} size="sm" variant="soft" color="accent" className="tabular-nums">
                                  规则集 {ruleId.slice(0, 8)} · {ruleVers.map((v) => `v${formatNumber(v)}`).join(' / ')}
                                </Chip>
                              ))}
                            </dd>
                          </div>
                        )}
                      </dl>
                    )}
                  </section>

                  {/* 上游来源列表 */}
                  <section aria-label="上游来源列表" className="grid gap-2 text-xs" data-testid="lineage-upstream-list">
                    <h3 className="font-semibold text-foreground">
                      上游来源列表（{formatNumber((lineage.upstream_sources ?? []).length)} 项）
                    </h3>
                    {(lineage.upstream_sources ?? []).length === 0 ? (
                      <p className="rounded-md border border-separator bg-surface-secondary/40 px-3 py-2.5 text-muted">
                        {lineage.is_derived ? '未记录上游来源数据集。' : '当前数据集为原始数据来源，无上游派生依赖。'}
                      </p>
                    ) : (
                      <ul className="grid gap-1.5">
                        {(lineage.upstream_sources ?? []).map((src) => (
                          <li
                            key={src.dataset_id}
                            className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface px-3 py-2"
                          >
                            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                              <span className="font-medium text-foreground">{src.name}</span>
                              <Chip size="sm" variant="soft">
                                {KIND_LABELS[src.kind] ?? src.kind}
                              </Chip>
                              {src.still_exists === false && (
                                <Chip size="sm" variant="soft" color="danger">
                                  原来源已删除
                                </Chip>
                              )}
                              {(src.required_operations ?? []).map((op) => (
                                <Chip key={op} size="sm" variant="soft" color="default">
                                  需授权：{op}
                                </Chip>
                              ))}
                            </div>
                            <div className="flex items-center gap-2 text-muted tabular-nums">
                              <span>v{formatNumber(src.dataset_version)}</span>
                              {src.input_version != null && <span>输入 v{formatNumber(src.input_version)}</span>}
                            </div>
                          </li>
                        ))}
                      </ul>
                    )}
                  </section>

                  {/* 下游可见受影响资产 */}
                  <section aria-label="下游受影响资产" className="grid gap-2 text-xs">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <h3 className="font-semibold text-foreground">
                        下游可见受影响资产（共 {formatNumber(lineage.total_downstream_affected)} 项）
                      </h3>
                      <span className="text-[11px] text-muted">仅展示当前账号有权查看的下游资产</span>
                    </div>
                    <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                      <DownstreamSection
                        title="受影响分析画布"
                        items={lineage.downstream_canvases ?? []}
                        onOpenCanvas={
                          onOpenCanvas
                            ? (canvasId) => {
                                onClose()
                                onOpenCanvas(canvasId)
                              }
                            : undefined
                        }
                        testId="lineage-downstream-canvases"
                      />
                      <DownstreamSection
                        title="受影响派生数据集"
                        items={lineage.downstream_derived_datasets ?? []}
                        testId="lineage-downstream-derived"
                      />
                      <DownstreamSection
                        title="受影响独立仪表盘"
                        items={lineage.downstream_dashboards ?? []}
                        testId="lineage-downstream-dashboards"
                      />
                      <DownstreamSection
                        title="受影响分析报告"
                        items={lineage.downstream_reports ?? []}
                        testId="lineage-downstream-reports"
                      />
                    </div>
                  </section>
                </>
              ) : null}
            </div>
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button variant="ghost" isDisabled={refreshing} onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
