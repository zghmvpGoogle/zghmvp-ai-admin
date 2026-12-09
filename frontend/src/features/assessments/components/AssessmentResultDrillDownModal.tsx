import { Alert, Button, Disclosure, Modal, Skeleton } from '@heroui/react'
import {
  Award,
  BookOpen,
  Calculator,
  Check,
  ChevronDown,
  Copy,
  Database,
  FileCode2,
  RefreshCw,
  Scale,
} from 'lucide-react'
import { type ReactNode, useState } from 'react'

import {
  ErrorCode,
  FieldPolicyLevel,
  type AssessmentResultDetail,
  type AssessmentResultItem,
  type AssessmentResultMetricDetail,
} from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { AiSummary } from '@/features/ai/components/AiSummary'
import { ASSESSMENT_PERMISSIONS } from '@/features/assessments/constants'
import { useAssessmentResultDetailQuery } from '@/features/assessments/hooks'
import { ApiError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatDateTime, formatNumber, formatPercent } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AssessmentResultDrillDownModalProps {
  /** 要下钻的考核结果记录编号；为 null 时关闭弹窗 */
  resultId: string | null
  /** 列表页传入的轻量行摘要，用于在接口加载期间提前展示姓名与月份减少闪烁 */
  initialItem?: AssessmentResultItem | null
  sessionManager?: SessionManager
  /** #218 预留：弹窗头部单条结果 AI 摘要（<AiSummary>）扩展槽位 */
  aiSummarySlot?: ReactNode | ((detail: AssessmentResultDetail) => ReactNode)
  onClose: () => void
}

interface ResolvedDrillDownError {
  title: string
  description: string
  retryable: boolean
}

function resolveResultDrillDownError(error: unknown): ResolvedDrillDownError {
  if (error instanceof ApiError) {
    if (error.code === ErrorCode.NOT_FOUND) {
      return {
        title: '无法访问该考核结果',
        description: '该考核结果记录不存在，或不在当前账号的数据范围（按计算时固化部门判定）内。请关闭后刷新列表核对。',
        retryable: false,
      }
    }
    if (error.code === ErrorCode.PERMISSION_DENIED) {
      return {
        title: '无权查看考核结果明细',
        description: '当前账号缺少「查看考核结果与下钻明细」权限，请联系租户管理员确认角色授权。',
        retryable: false,
      }
    }
    if (error.code === ErrorCode.PLAN_LIMIT_EXCEEDED) {
      return {
        title: '当前套餐未开通考核结果下钻',
        description: '当前租户功能套餐未包含考核结果查看权限，请联系平台管理员调整套餐。',
        retryable: false,
      }
    }
  }
  return {
    title: '加载得分下钻明细失败',
    description: '网络连接异常或服务暂时不可用，请点击重试或稍后重新打开。',
    retryable: true,
  }
}

function formatScore(value: number | null | undefined, scale = 2): string {
  return formatNumber(value, { minimumFractionDigits: scale, maximumFractionDigits: scale })
}

function formatRawInputValue(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === '') {
    return EMPTY_DISPLAY
  }
  if (typeof value === 'number') {
    return formatNumber(value, { maximumFractionDigits: 4 })
  }
  return value
}

function formatStepValue(value: number | null | undefined): string {
  if (value === null || value === undefined) {
    return EMPTY_DISPLAY
  }
  return formatNumber(value, { maximumFractionDigits: 4 })
}

function CopyableTraceValue({ value, label }: { value: string; label: string }) {
  const [copied, setCopied] = useState(false)

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(value)
      setCopied(true)
      window.setTimeout(() => {
        setCopied(false)
      }, 1600)
    } catch {
      // 无剪贴板权限环境保持静默降级
    }
  }

  return (
    <div className="flex min-w-0 items-start justify-between gap-2">
      <code className="min-w-0 flex-1 font-mono text-xs break-all text-foreground" title={value}>
        {value}
      </code>
      <Button
        type="button"
        isIconOnly
        size="sm"
        variant="ghost"
        aria-label={copied ? `已复制${label}` : `复制${label}`}
        onPress={() => {
          void handleCopy()
        }}
        className="size-6 min-w-6 shrink-0"
      >
        {copied ? (
          <Check className="size-3.5 text-success" aria-hidden="true" />
        ) : (
          <Copy className="size-3.5 text-muted" aria-hidden="true" />
        )}
      </Button>
      <span role="status" className="sr-only">
        {copied ? `已复制${label}` : ''}
      </span>
    </div>
  )
}

function DrillDownLoadingSkeleton() {
  return (
    <div role="status" aria-label="正在加载得分下钻明细" className="flex flex-col gap-4">
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
        <Skeleton className="h-[78px] rounded-md" />
        <Skeleton className="h-[78px] rounded-md" />
        <Skeleton className="h-[78px] rounded-md" />
      </div>
      <Skeleton className="h-[68px] rounded-md" />
      <div className="flex flex-col gap-3">
        <Skeleton className="h-5 w-44 rounded-sm" />
        <Skeleton className="h-[180px] rounded-lg" />
        <Skeleton className="h-[156px] rounded-lg" />
      </div>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <Skeleton className="h-[112px] rounded-md" />
        <Skeleton className="h-[112px] rounded-md" />
      </div>
    </div>
  )
}

function MetricBreakdownCard({
  metric,
  precisionScale,
  stepsExpanded,
  onStepsExpandedChange,
}: {
  metric: AssessmentResultMetricDetail
  precisionScale: number
  stepsExpanded: boolean
  onStepsExpandedChange: (expanded: boolean) => void
}) {
  const isClamped = Math.abs(metric.unclamped_score - metric.final_metric_score) > 1e-6
  const rawInputs = metric.raw_inputs ?? []
  const steps = metric.calculation_steps ?? []

  return (
    <article className="flex flex-col overflow-hidden rounded-lg border border-separator bg-surface">
      <div className="flex flex-wrap items-start justify-between gap-2 border-b border-separator bg-surface-secondary px-3.5 py-2.5">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h4 className="text-sm font-semibold text-foreground">{metric.metric_name}</h4>
            <span className="font-mono text-xs text-muted">{metric.metric_code}</span>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {isClamped ? (
            <ProChip tone="warning">
              <Scale className="mr-1 inline size-3" aria-hidden="true" />
              已封顶/保底裁剪
            </ProChip>
          ) : null}
          <ProChip tone="default" className="tabular-nums">
            权重 {formatPercent(metric.weight, { maximumFractionDigits: 1 })}
          </ProChip>
          <ProChip tone="accent" className="font-mono tabular-nums">
            加权分 {formatScore(metric.weighted_score, precisionScale)}
          </ProChip>
        </div>
      </div>

      <div className="flex flex-col gap-3 p-3.5">
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-5">
          <div className="rounded-md border border-separator bg-surface-secondary px-2.5 py-2">
            <div className="text-xs text-muted">达成率 / 占比</div>
            <div className="mt-0.5 font-mono text-sm font-semibold text-foreground tabular-nums">
              {metric.achievement_rate !== null && metric.achievement_rate !== undefined
                ? formatPercent(metric.achievement_rate, { maximumFractionDigits: 2 })
                : EMPTY_DISPLAY}
            </div>
          </div>
          <div className="rounded-md border border-separator bg-surface-secondary px-2.5 py-2">
            <div className="text-xs text-muted">未封顶得分</div>
            <div className="mt-0.5 font-mono text-sm font-medium text-foreground tabular-nums">
              {formatScore(metric.unclamped_score, precisionScale)}
            </div>
          </div>
          <div className="rounded-md border border-separator bg-surface-secondary px-2.5 py-2">
            <div className="text-xs text-muted">最终得分</div>
            <div className="mt-0.5 font-mono text-sm font-semibold text-foreground tabular-nums">
              {formatScore(metric.final_metric_score, precisionScale)}
            </div>
          </div>
          <div className="rounded-md border border-separator bg-surface-secondary px-2.5 py-2">
            <div className="text-xs text-muted">指标权重</div>
            <div className="mt-0.5 font-mono text-sm font-medium text-muted tabular-nums">
              {formatPercent(metric.weight, { maximumFractionDigits: 1 })}
            </div>
          </div>
          <div className="col-span-2 rounded-md border border-accent-border bg-accent-soft px-2.5 py-2 sm:col-span-1">
            <div className="text-xs text-accent-soft-foreground">加权得分</div>
            <div className="mt-0.5 font-mono text-sm font-semibold text-accent-soft-foreground tabular-nums">
              {formatScore(metric.weighted_score, precisionScale)}
            </div>
          </div>
        </div>

        {rawInputs.length > 0 ? (
          <div className="flex flex-col gap-1.5">
            <div className="text-xs font-medium text-muted">原始输入值</div>
            <dl className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3">
              {rawInputs.map((input) => (
                <div
                  key={input.column_name}
                  className="flex min-w-0 items-center justify-between gap-2 rounded-sm border border-separator bg-surface-secondary px-2.5 py-1.5 text-xs"
                >
                  <dt className="min-w-0 truncate text-muted" title={`${input.label}（${input.column_name}）`}>
                    {input.label}
                  </dt>
                  <dd className="shrink-0 font-mono font-medium text-foreground tabular-nums">
                    {formatRawInputValue(input.value)}
                  </dd>
                </div>
              ))}
            </dl>
          </div>
        ) : null}

        {steps.length > 0 ? (
          <Disclosure isExpanded={stepsExpanded} onExpandedChange={onStepsExpandedChange}>
            <Disclosure.Heading>
              <Button
                slot="trigger"
                type="button"
                size="sm"
                variant="ghost"
                className="flex h-7 w-full items-center justify-between px-2 text-xs font-medium text-foreground"
              >
                <span className="inline-flex items-center gap-1.5">
                  <Calculator className="size-3.5 text-muted" aria-hidden="true" />
                  计算步骤说明（{formatNumber(steps.length)} 步）
                </span>
                <ChevronDown
                  className={`size-3.5 text-muted transition-transform duration-150 motion-reduce:transition-none ${
                    stepsExpanded ? 'rotate-180' : ''
                  }`}
                  aria-hidden="true"
                />
              </Button>
            </Disclosure.Heading>
            <Disclosure.Content>
              <Disclosure.Body className="pt-2">
                <ol className="flex flex-col gap-2">
                  {steps.map((step) => (
                    <li
                      key={`${metric.metric_code}-step-${String(step.step_no)}`}
                      className="flex items-start gap-2.5 rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs"
                    >
                      <span
                        aria-hidden="true"
                        className="mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-sm bg-accent-soft font-mono text-[11px] font-semibold text-accent-soft-foreground tabular-nums"
                      >
                        {formatNumber(step.step_no)}
                      </span>
                      <div className="min-w-0 flex-1 space-y-1">
                        <div className="flex flex-wrap items-center justify-between gap-1.5">
                          <ProChip tone="default">{step.op_label}</ProChip>
                          {step.output_value !== null && step.output_value !== undefined ? (
                            <span className="font-mono text-[11px] text-muted tabular-nums">
                              中间值：{formatStepValue(step.output_value)}
                            </span>
                          ) : null}
                        </div>
                        <p className="leading-relaxed text-foreground">{step.description}</p>
                      </div>
                    </li>
                  ))}
                </ol>
              </Disclosure.Body>
            </Disclosure.Content>
          </Disclosure>
        ) : null}

        {metric.source_excerpt ? (
          <div className="flex items-start gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs leading-relaxed text-muted">
            <BookOpen className="mt-0.5 size-3.5 shrink-0 text-muted" aria-hidden="true" />
            <div className="min-w-0 flex-1">
              <span className="font-medium text-foreground">方案原文依据：</span>
              <span>{metric.source_excerpt}</span>
            </div>
          </div>
        ) : null}
      </div>
    </article>
  )
}

function DrillDownBody({ detail }: { detail: AssessmentResultDetail }) {
  const metrics = detail.metrics ?? []
  const precisionScale = detail.formula_version.precision_scale ?? 2
  const [collapsedCodes, setCollapsedCodes] = useState<ReadonlySet<string>>(() => new Set())

  const allExpanded = metrics.every((m) => !collapsedCodes.has(m.metric_code))
  const totalWeightedSum = metrics.reduce((acc, m) => acc + m.weighted_score, 0)
  const hasTotalBounds =
    detail.formula_version.min_total_score !== null && detail.formula_version.min_total_score !== undefined
      ? true
      : detail.formula_version.max_total_score !== null && detail.formula_version.max_total_score !== undefined

  const toggleAllSteps = () => {
    if (allExpanded) {
      setCollapsedCodes(new Set(metrics.map((m) => m.metric_code)))
    } else {
      setCollapsedCodes(new Set())
    }
  }

  return (
    <div className="flex flex-col gap-4">
      <section aria-label="员工与总分概览" className="flex flex-col gap-3">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
          <div className="rounded-md border border-separator bg-surface-secondary px-3.5 py-2.5">
            <p className="text-xs text-muted">综合总分</p>
            <p className="mt-1 font-mono text-2xl font-semibold text-foreground tabular-nums">
              {formatScore(detail.total_score, precisionScale)}
            </p>
            {hasTotalBounds ? (
              <p className="mt-0.5 text-xs text-muted tabular-nums">
                总分区间：
                {detail.formula_version.min_total_score !== null && detail.formula_version.min_total_score !== undefined
                  ? formatNumber(detail.formula_version.min_total_score)
                  : '不限'}
                {' – '}
                {detail.formula_version.max_total_score !== null && detail.formula_version.max_total_score !== undefined
                  ? formatNumber(detail.formula_version.max_total_score)
                  : '不限'}
              </p>
            ) : null}
          </div>

          <div className="rounded-md border border-separator bg-surface-secondary px-3.5 py-2.5">
            <p className="text-xs text-muted">批次排名 / 固化部门排名</p>
            <p className="mt-1 text-xl font-semibold text-foreground tabular-nums">
              第 {formatNumber(detail.rank)} 名
              <span className="ml-2 text-xs font-normal text-muted">
                部门第 {formatNumber(detail.department_rank)} 名
              </span>
            </p>
            <p className="mt-0.5 text-xs text-muted">
              {detail.is_current_batch ? '当前生效计算批次' : '历史计算批次（已被后续重算替代）'}
            </p>
          </div>

          <div className="rounded-md border border-separator bg-surface-secondary px-3.5 py-2.5">
            <p className="text-xs text-muted">计算时固化部门</p>
            <p className="mt-1 truncate text-sm font-semibold text-foreground" title={detail.department_name}>
              {detail.department_name}
            </p>
            <p className="mt-1 text-xs text-muted tabular-nums">
              落库于 {formatDateTime(detail.calculated_at, { emptyText: EMPTY_DISPLAY })}
            </p>
          </div>
        </div>

        <dl className="grid grid-cols-1 gap-x-4 gap-y-2 rounded-md border border-separator bg-surface px-3.5 py-2.5 text-xs sm:grid-cols-2">
          <div className="flex min-w-0 items-center justify-between gap-2">
            <dt className="shrink-0 text-muted">考核方案</dt>
            <dd className="min-w-0 truncate font-medium text-foreground" title={detail.scheme_name}>
              {detail.scheme_name}
              <span className="ml-1 font-mono text-muted">({detail.scheme_code})</span>
            </dd>
          </div>
          <div className="flex min-w-0 items-center justify-between gap-2">
            <dt className="shrink-0 text-muted">考核月份</dt>
            <dd className="font-mono font-medium text-foreground tabular-nums">{detail.assessment_month}</dd>
          </div>
          <div className="flex min-w-0 items-center justify-between gap-2">
            <dt className="shrink-0 text-muted">手机号（按固化部门字段策略）</dt>
            <dd className="flex items-center gap-1.5">
              {detail.employee_phone_level === FieldPolicyLevel.hide ? (
                <ProChip tone="default">已隐藏</ProChip>
              ) : (
                <>
                  <span className="font-mono text-foreground tabular-nums">
                    {detail.employee_phone ?? EMPTY_DISPLAY}
                  </span>
                  {detail.employee_phone_level === FieldPolicyLevel.mask ? (
                    <ProChip tone="warning">脱敏</ProChip>
                  ) : null}
                </>
              )}
            </dd>
          </div>
          <div className="flex min-w-0 items-center justify-between gap-2">
            <dt className="shrink-0 text-muted">批次完成时间</dt>
            <dd className="font-mono text-foreground tabular-nums">
              {formatDateTime(detail.batch_completed_at ?? detail.calculated_at, { emptyText: EMPTY_DISPLAY })}
            </dd>
          </div>
        </dl>
      </section>

      <section aria-label="逐指标得分与计算步骤" className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-semibold text-foreground">
              逐指标明细（<span className="tabular-nums">{formatNumber(metrics.length)}</span> 项）
            </h3>
            {metrics.length > 0 ? (
              <span className="text-xs text-muted tabular-nums">
                加权分合计 {formatScore(totalWeightedSum, precisionScale)}
                {detail.formula_version.normalize_weights ? '（按权重归一化）' : ''}
              </span>
            ) : null}
          </div>
          {metrics.some((m) => (m.calculation_steps ?? []).length > 0) ? (
            <Button type="button" size="sm" variant="outline" onPress={toggleAllSteps}>
              {allExpanded ? '全部收起步骤' : '全部展开步骤'}
            </Button>
          ) : null}
        </div>

        {metrics.length === 0 ? (
          <div className="rounded-md border border-separator bg-surface-secondary px-4 py-6 text-center text-xs text-muted">
            当前考核结果暂无可展示的逐指标明细记录。
          </div>
        ) : (
          <div className="flex flex-col gap-3">
            {metrics.map((metric) => {
              const isExpanded = !collapsedCodes.has(metric.metric_code)
              return (
                <MetricBreakdownCard
                  key={metric.metric_code}
                  metric={metric}
                  precisionScale={precisionScale}
                  stepsExpanded={isExpanded}
                  onStepsExpandedChange={(next) => {
                    setCollapsedCodes((prev) => {
                      const updated = new Set(prev)
                      if (next) {
                        updated.delete(metric.metric_code)
                      } else {
                        updated.add(metric.metric_code)
                      }
                      return updated
                    })
                  }}
                />
              )
            })}
          </div>
        )}
      </section>

      <section aria-label="公式版本与输入快照追溯" className="flex flex-col gap-2">
        <h3 className="text-sm font-semibold text-foreground">计算追溯信息</h3>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface-secondary p-3 text-xs">
            <div className="flex items-center gap-1.5 font-semibold text-foreground">
              <FileCode2 className="size-3.5 text-muted" aria-hidden="true" />
              <span>公式版本</span>
            </div>
            <dl className="flex flex-col gap-1.5">
              <div className="flex items-center justify-between gap-2">
                <dt className="text-muted">版本号 / 生效月</dt>
                <dd className="font-mono font-medium text-foreground tabular-nums">
                  v{formatNumber(detail.formula_version.version_no)} · {detail.formula_version.effective_month}
                </dd>
              </div>
              <div className="flex items-center justify-between gap-2">
                <dt className="text-muted">审批发布时间</dt>
                <dd className="font-mono text-foreground tabular-nums">
                  {formatDateTime(detail.formula_version.published_at, { emptyText: EMPTY_DISPLAY })}
                </dd>
              </div>
              {detail.formula_version.formula_name ? (
                <div className="flex min-w-0 items-center justify-between gap-2">
                  <dt className="shrink-0 text-muted">公式名称</dt>
                  <dd className="min-w-0 truncate text-foreground" title={detail.formula_version.formula_name}>
                    {detail.formula_version.formula_name}
                  </dd>
                </div>
              ) : null}
              <div className="flex flex-col gap-0.5 pt-1">
                <dt className="text-muted">公式定义 SHA-256</dt>
                <dd>
                  {detail.formula_version.formula_sha256 ? (
                    <CopyableTraceValue value={detail.formula_version.formula_sha256} label="公式 SHA-256" />
                  ) : (
                    <span className="text-muted">{EMPTY_DISPLAY}</span>
                  )}
                </dd>
              </div>
            </dl>
          </div>

          <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface-secondary p-3 text-xs">
            <div className="flex items-center gap-1.5 font-semibold text-foreground">
              <Database className="size-3.5 text-muted" aria-hidden="true" />
              <span>输入快照</span>
            </div>
            <dl className="flex flex-col gap-1.5">
              <div className="flex items-center justify-between gap-2">
                <dt className="text-muted">输入快照行数</dt>
                <dd className="font-mono font-medium text-foreground tabular-nums">
                  {detail.input_snapshot.input_row_count !== null && detail.input_snapshot.input_row_count !== undefined
                    ? `${formatNumber(detail.input_snapshot.input_row_count)} 行`
                    : EMPTY_DISPLAY}
                </dd>
              </div>
              <div className="flex flex-col gap-0.5">
                <dt className="text-muted">输入快照 SHA-256</dt>
                <dd>
                  {detail.input_snapshot.input_snapshot_sha256 ? (
                    <CopyableTraceValue value={detail.input_snapshot.input_snapshot_sha256} label="输入快照 SHA-256" />
                  ) : (
                    <span className="text-muted">{EMPTY_DISPLAY}</span>
                  )}
                </dd>
              </div>
              {detail.input_snapshot.input_snapshot_storage_key ? (
                <div className="flex flex-col gap-0.5 pt-0.5">
                  <dt className="text-muted">快照存储标识</dt>
                  <dd>
                    <CopyableTraceValue value={detail.input_snapshot.input_snapshot_storage_key} label="快照存储标识" />
                  </dd>
                </div>
              ) : null}
            </dl>
          </div>
        </div>
      </section>
    </div>
  )
}

export function AssessmentResultDrillDownModal({
  resultId,
  initialItem = null,
  sessionManager = defaultSessionManager,
  aiSummarySlot,
  onClose,
}: AssessmentResultDrillDownModalProps) {
  const isOpen = resultId !== null
  const detailQuery = useAssessmentResultDetailQuery(resultId, sessionManager, {
    enabled: isOpen,
  })

  const detail = detailQuery.data?.status === 200 ? detailQuery.data.data : null
  const resolvedError = detailQuery.isError ? resolveResultDrillDownError(detailQuery.error) : null

  const headerName = detail?.employee_name ?? initialItem?.employee_name ?? null
  const headerNo = detail?.employee_no ?? initialItem?.employee_no ?? null
  const headerMonth = detail?.assessment_month ?? initialItem?.assessment_month ?? null
  const headerIsCurrent = detail?.is_current_batch ?? initialItem?.is_current_batch ?? null
  const headerFormulaVersionNo = detail?.formula_version.version_no ?? initialItem?.formula_version_no ?? null

  const renderedAiSlot =
    aiSummarySlot !== undefined ? (
      typeof aiSummarySlot === 'function' ? (
        detail ? (
          aiSummarySlot(detail)
        ) : null
      ) : (
        aiSummarySlot
      )
    ) : detail ? (
      <AiSummary
        pageKey="assessments.result"
        target={{ record_id: detail.id }}
        requiredPermission={ASSESSMENT_PERMISSIONS.resultRead}
        label="AI 解读摘要"
        sessionManager={sessionManager}
      />
    ) : null

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[880px] flex-col overflow-hidden rounded-lg">
          <Modal.Header className="flex shrink-0 flex-wrap items-center justify-between gap-2">
            <div className="flex min-w-0 items-center gap-2.5">
              <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
                <Award className="size-5" aria-hidden="true" />
              </Modal.Icon>
              <div className="min-w-0">
                <Modal.Heading>得分下钻明细</Modal.Heading>
                {headerName && headerNo && headerMonth ? (
                  <p className="truncate text-xs text-muted">
                    {headerName}（{headerNo}）· {headerMonth}
                  </p>
                ) : null}
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-1.5">
              {renderedAiSlot}
              {headerIsCurrent !== null ? (
                <ProChip tone={headerIsCurrent ? 'success' : 'default'}>
                  {headerIsCurrent ? '当前生效批次' : '历史计算批次'}
                </ProChip>
              ) : null}
              {headerFormulaVersionNo !== null ? (
                <ProChip tone="accent" className="tabular-nums">
                  公式 v{formatNumber(headerFormulaVersionNo)}
                </ProChip>
              ) : null}
            </div>
          </Modal.Header>

          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain">
            {detailQuery.isPending ? (
              <DrillDownLoadingSkeleton />
            ) : resolvedError ? (
              <div role="alert" className="py-2">
                <Alert status="danger" className="rounded-lg">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>{resolvedError.title}</Alert.Title>
                    <Alert.Description>{resolvedError.description}</Alert.Description>
                  </Alert.Content>
                </Alert>
              </div>
            ) : detail ? (
              <DrillDownBody detail={detail} />
            ) : null}
          </Modal.Body>

          <Modal.Footer className="flex shrink-0 flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              {resolvedError?.retryable ? (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  isPending={detailQuery.isFetching}
                  onPress={() => {
                    void detailQuery.refetch()
                  }}
                >
                  <RefreshCw className="size-3.5" aria-hidden="true" />
                  重新加载
                </Button>
              ) : (
                <span className="text-xs text-muted">历史结果按计算时固化部门与快照留存</span>
              )}
            </div>
            <Button type="button" size="sm" variant="primary" onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
