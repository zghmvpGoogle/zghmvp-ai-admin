import { BookOpen, Calculator, ShieldCheck } from 'lucide-react'
import type { ReactNode } from 'react'

import { ProChip } from '@/components/common/ProChip'
import { EMPTY_DISPLAY, formatNumber, formatPercent } from '@/lib/format'

interface ScoreBandPayload {
  band_label: string
  count: number
  ratio: number
}

interface DepartmentAveragePayload {
  department_name: string
  participant_count: number
  average_score: number
  min_score: number
  max_score: number
}

interface AnonymousSamplePayload {
  employee_label: string
  department_name: string
  total_score: number
  rank: number
  department_rank: number
}

interface AssessmentResultsSummaryPayload {
  scheme_code: string
  scheme_name: string
  assessment_month: string
  department_filter?: string | null
  formula_version_no?: number
  participant_count: number
  average_score: number
  median_score: number
  min_score: number
  max_score: number
  score_bands?: ScoreBandPayload[]
  department_averages?: DepartmentAveragePayload[]
  top_samples?: AnonymousSamplePayload[]
  bottom_samples?: AnonymousSamplePayload[]
}

interface IndicatorInputColumnPayload {
  column_name: string
  label: string
  required: boolean
}

interface IndicatorStepPayload {
  step_no: number
  op: string
  op_label: string
  description: string
}

interface AssessmentIndicatorExplainPayload {
  scheme_code: string
  scheme_name: string
  formula_version_no: number
  formula_effective_month: string
  assessment_month?: string | null
  metric_code: string
  metric_name: string
  weight: number
  precision_scale: number
  normalize_weights: boolean
  input_columns?: IndicatorInputColumnPayload[]
  source_excerpt?: string | null
  steps?: IndicatorStepPayload[]
  total_score_rule?: string
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isResultsSummaryPayload(value: unknown): value is AssessmentResultsSummaryPayload {
  if (!isRecord(value)) {
    return false
  }
  return (
    typeof value.scheme_name === 'string' &&
    typeof value.assessment_month === 'string' &&
    typeof value.participant_count === 'number' &&
    typeof value.average_score === 'number' &&
    typeof value.median_score === 'number' &&
    typeof value.min_score === 'number' &&
    typeof value.max_score === 'number'
  )
}

function isIndicatorExplainPayload(value: unknown): value is AssessmentIndicatorExplainPayload {
  if (!isRecord(value)) {
    return false
  }
  return (
    typeof value.scheme_name === 'string' &&
    typeof value.metric_code === 'string' &&
    typeof value.metric_name === 'string' &&
    typeof value.weight === 'number' &&
    typeof value.formula_version_no === 'number'
  )
}

function formatScore(value: number, scale = 2): string {
  return formatNumber(value, { minimumFractionDigits: scale, maximumFractionDigits: scale })
}

export function AssessmentResultsSummaryToolCard({ data }: { data: AssessmentResultsSummaryPayload }) {
  const bands = Array.isArray(data.score_bands) ? data.score_bands : []
  const deptAverages = Array.isArray(data.department_averages) ? data.department_averages : []
  const topSamples = Array.isArray(data.top_samples) ? data.top_samples : []
  const bottomSamples = Array.isArray(data.bottom_samples) ? data.bottom_samples : []
  const samples = [...topSamples.slice(0, 3), ...bottomSamples.slice(0, 2)]

  return (
    <div data-testid="ai-tool-card-assessment-results-summary" className="flex flex-col gap-2 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-1.5">
        <div className="min-w-0">
          <p className="truncate font-medium text-foreground" title={data.scheme_name}>
            {data.scheme_name}
          </p>
          <p className="font-mono text-[11px] text-muted tabular-nums">
            {data.assessment_month}
            {data.department_filter ? ` · ${data.department_filter}` : ''}
            {typeof data.formula_version_no === 'number' ? ` · 公式 v${formatNumber(data.formula_version_no)}` : ''}
          </p>
        </div>
        <ProChip tone="success">
          <span className="inline-flex items-center gap-1">
            <ShieldCheck className="size-3" aria-hidden="true" />
            匿名口径
          </span>
        </ProChip>
      </div>

      <dl className="grid grid-cols-2 gap-1.5">
        <div className="rounded-sm border border-separator bg-surface-secondary px-2 py-1.5">
          <dt className="text-[11px] text-muted">参评人数</dt>
          <dd className="font-mono text-sm font-semibold text-foreground tabular-nums">
            {formatNumber(data.participant_count)} 人
          </dd>
        </div>
        <div className="rounded-sm border border-separator bg-surface-secondary px-2 py-1.5">
          <dt className="text-[11px] text-muted">平均分</dt>
          <dd className="font-mono text-sm font-semibold text-foreground tabular-nums">
            {formatScore(data.average_score)}
          </dd>
        </div>
        <div className="rounded-sm border border-separator bg-surface-secondary px-2 py-1.5">
          <dt className="text-[11px] text-muted">中位数</dt>
          <dd className="font-mono text-sm font-medium text-foreground tabular-nums">
            {formatScore(data.median_score)}
          </dd>
        </div>
        <div className="rounded-sm border border-separator bg-surface-secondary px-2 py-1.5">
          <dt className="text-[11px] text-muted">最高 / 最低</dt>
          <dd className="font-mono text-xs font-medium text-foreground tabular-nums">
            {formatScore(data.max_score)} / {formatScore(data.min_score)}
          </dd>
        </div>
      </dl>

      {bands.length > 0 ? (
        <div className="flex flex-wrap gap-1">
          {bands
            .filter((b) => b.count > 0)
            .map((band) => (
              <ProChip key={band.band_label} tone="default" className="tabular-nums">
                {band.band_label}：{formatNumber(band.count)}人（
                {formatPercent(band.ratio, { maximumFractionDigits: 0 })}）
              </ProChip>
            ))}
        </div>
      ) : null}

      {deptAverages.length > 0 ? (
        <div className="overflow-x-auto rounded-sm border border-separator">
          <table aria-label="各固化部门考核平均分" className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-separator bg-surface-secondary">
                <th scope="col" className="px-2 py-1 font-medium whitespace-nowrap text-muted">
                  固化部门
                </th>
                <th scope="col" className="px-2 py-1 text-right font-medium whitespace-nowrap text-muted">
                  人数
                </th>
                <th scope="col" className="px-2 py-1 text-right font-medium whitespace-nowrap text-muted">
                  平均分
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-separator bg-surface">
              {deptAverages.slice(0, 5).map((dept) => (
                <tr key={dept.department_name}>
                  <td className="max-w-[110px] truncate px-2 py-1 text-foreground" title={dept.department_name}>
                    {dept.department_name}
                  </td>
                  <td className="px-2 py-1 text-right font-mono whitespace-nowrap text-muted tabular-nums">
                    {formatNumber(dept.participant_count)}
                  </td>
                  <td className="px-2 py-1 text-right font-mono font-medium whitespace-nowrap text-foreground tabular-nums">
                    {formatScore(dept.average_score)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}

      {samples.length > 0 ? (
        <div className="flex flex-col gap-1">
          <p className="text-[11px] font-medium text-muted">匿名代表样例（已剥离工号与姓名）</p>
          <ul className="flex flex-col gap-1">
            {samples.map((sample) => (
              <li
                key={`${sample.employee_label}-${String(sample.rank)}`}
                className="flex items-center justify-between gap-2 rounded-sm border border-separator bg-surface-secondary px-2 py-1"
              >
                <span className="min-w-0 truncate text-foreground">
                  <span className="font-medium">{sample.employee_label}</span>
                  <span className="ml-1.5 text-muted">{sample.department_name}</span>
                </span>
                <span className="shrink-0 font-mono font-medium text-foreground tabular-nums">
                  {formatScore(sample.total_score)} 分 · #{formatNumber(sample.rank)}
                </span>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </div>
  )
}

export function AssessmentIndicatorExplainToolCard({ data }: { data: AssessmentIndicatorExplainPayload }) {
  const inputCols = Array.isArray(data.input_columns) ? data.input_columns : []
  const steps = Array.isArray(data.steps) ? data.steps : []

  return (
    <div data-testid="ai-tool-card-assessment-indicator-explain" className="flex flex-col gap-2 text-xs">
      <div className="flex flex-wrap items-start justify-between gap-1.5">
        <div className="min-w-0">
          <p className="truncate font-semibold text-foreground" title={`${data.metric_name}（${data.metric_code}）`}>
            {data.metric_name}
            <span className="ml-1 font-mono font-normal text-muted">{data.metric_code}</span>
          </p>
          <p className="truncate text-[11px] text-muted">
            {data.scheme_name} · 公式 v{formatNumber(data.formula_version_no)}（{data.formula_effective_month}）
          </p>
        </div>
        <ProChip tone="accent" className="tabular-nums">
          权重 {formatPercent(data.weight, { maximumFractionDigits: 1 })}
        </ProChip>
      </div>

      {inputCols.length > 0 ? (
        <div className="flex flex-wrap items-center gap-1">
          <span className="text-[11px] text-muted">输入字段：</span>
          {inputCols.map((col) => (
            <ProChip key={col.column_name} tone="default">
              {col.label}
            </ProChip>
          ))}
        </div>
      ) : null}

      {steps.length > 0 ? (
        <div className="flex flex-col gap-1">
          <p className="inline-flex items-center gap-1 text-[11px] font-medium text-muted">
            <Calculator className="size-3" aria-hidden="true" />
            计算步骤（{formatNumber(steps.length)} 步）
          </p>
          <ol className="flex flex-col gap-1">
            {steps.map((step) => (
              <li
                key={`${data.metric_code}-step-${String(step.step_no)}`}
                className="rounded-sm border border-separator bg-surface-secondary px-2 py-1.5 leading-relaxed"
              >
                <div className="mb-0.5 flex items-center gap-1.5">
                  <span className="font-mono text-[11px] font-semibold text-accent-soft-foreground tabular-nums">
                    {formatNumber(step.step_no)}.
                  </span>
                  <ProChip tone="default">{step.op_label}</ProChip>
                </div>
                <p className="text-foreground">{step.description}</p>
              </li>
            ))}
          </ol>
        </div>
      ) : (
        <p className="text-muted">{EMPTY_DISPLAY}</p>
      )}

      {data.source_excerpt ? (
        <div className="flex items-start gap-1.5 rounded-sm border border-separator bg-surface-secondary px-2 py-1.5 text-[11px] leading-relaxed text-muted">
          <BookOpen className="mt-0.5 size-3 shrink-0" aria-hidden="true" />
          <p className="min-w-0 flex-1">
            <span className="font-medium text-foreground">原文依据：</span>
            {data.source_excerpt}
          </p>
        </div>
      ) : null}

      {data.total_score_rule ? <p className="text-[11px] leading-relaxed text-muted">{data.total_score_rule}</p> : null}
    </div>
  )
}

export function renderAssessmentToolOutputCard(toolName: string, output: unknown): ReactNode | null {
  if (toolName === 'assessment_results_summary' && isResultsSummaryPayload(output)) {
    return <AssessmentResultsSummaryToolCard data={output} />
  }
  if (toolName === 'assessment_indicator_explain' && isIndicatorExplainPayload(output)) {
    return <AssessmentIndicatorExplainToolCard data={output} />
  }
  return null
}
