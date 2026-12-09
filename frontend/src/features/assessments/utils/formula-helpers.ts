import {
  AchievementRateStepDirection,
  AdjustmentStepOperation,
  AssessmentFormulaVersionStatus,
  PiecewiseScoreStepMode,
  type AssessmentFormulaVersionItem,
  type FormulaDefinition,
  type InputBindingSpec,
  type JsonValue,
  type MetricDefinition,
  type OperatorStep,
  type PiecewiseBand,
} from '@/api/generated/model'
import { OPERATOR_STEP_LABELS, type OperatorStepKind } from '@/features/assessments/constants'
import { EMPTY_DISPLAY, formatNumber, formatPercent } from '@/lib/format'

export function isFormulaVersionMutable(status: AssessmentFormulaVersionStatus): boolean {
  return (
    status === AssessmentFormulaVersionStatus.draft ||
    status === AssessmentFormulaVersionStatus.pending_confirmation ||
    status === AssessmentFormulaVersionStatus.ready_for_approval
  )
}

export function buildInputLabelMap(inputs: readonly InputBindingSpec[] | undefined): Map<string, string> {
  const map = new Map<string, string>()
  if (!inputs) {
    return map
  }
  for (const spec of inputs) {
    map.set(spec.column_name, spec.label)
  }
  return map
}

export function formatInputColumnDisplay(columnName: string, inputLabelMap: ReadonlyMap<string, string>): string {
  const label = inputLabelMap.get(columnName)
  return label ? `${label}（${columnName}）` : columnName
}

export function formatPiecewiseBandInterval(band: PiecewiseBand): string {
  const leftBracket = band.include_min === false ? '(' : '['
  const rightBracket = band.include_max === true ? ']' : ')'
  const minText =
    band.min_value !== null && band.min_value !== undefined
      ? formatNumber(band.min_value, { maximumFractionDigits: 4 })
      : '-∞'
  const maxText =
    band.max_value !== null && band.max_value !== undefined
      ? formatNumber(band.max_value, { maximumFractionDigits: 4 })
      : '+∞'
  return `${leftBracket}${minText}, ${maxText}${rightBracket}`
}

export function formatOperatorStepSummary(step: OperatorStep, inputLabelMap: ReadonlyMap<string, string>): string {
  switch (step.op) {
    case 'ratio': {
      const num = formatInputColumnDisplay(step.numerator_column, inputLabelMap)
      const den = formatInputColumnDisplay(step.denominator_column, inputLabelMap)
      const fallback = formatNumber(step.zero_denominator_fallback ?? 0, { maximumFractionDigits: 4 })
      return `${num} ÷ ${den}（分母为 0 回退 ${fallback}）`
    }
    case 'achievement_rate': {
      const actual = formatInputColumnDisplay(step.actual_column, inputLabelMap)
      const target = formatInputColumnDisplay(step.target_column, inputLabelMap)
      const isLower = step.direction === AchievementRateStepDirection.lower_is_better
      return isLower ? `逆向达成率（越低越好）：${target} ÷ ${actual}` : `正向达成率（越高越好）：${actual} ÷ ${target}`
    }
    case 'piecewise_score': {
      const modeText = step.mode === PiecewiseScoreStepMode.linear ? '线性插值' : '阶梯打分'
      const defaultScore = formatNumber(step.default_score ?? 0, { maximumFractionDigits: 2 })
      return `${modeText}，共 ${formatNumber(step.bands.length)} 段区间（兜底 ${defaultScore} 分）`
    }
    case 'cap_floor': {
      const minText =
        step.min_score !== null && step.min_score !== undefined
          ? `保底 ${formatNumber(step.min_score, { maximumFractionDigits: 2 })} 分`
          : '不设保底'
      const maxText =
        step.max_score !== null && step.max_score !== undefined
          ? `封顶 ${formatNumber(step.max_score, { maximumFractionDigits: 2 })} 分`
          : '不设封顶'
      return `${minText} / ${maxText}`
    }
    case 'adjustment': {
      const col = formatInputColumnDisplay(step.column, inputLabelMap)
      const opText = step.operation === AdjustmentStepOperation.subtract ? '减去' : '加上'
      const nullFill = formatNumber(step.null_fill ?? 0, { maximumFractionDigits: 2 })
      return `${opText} ${col}（空值按 ${nullFill} 处理）`
    }
    case 'custom': {
      const paramCount = step.params ? Object.keys(step.params).length : 0
      return `自定义算子 ${step.operator_name}（${formatNumber(paramCount)} 项参数）`
    }
  }
}

function isStepLikeObject(value: unknown): value is OperatorStep {
  return (
    typeof value === 'object' &&
    value !== null &&
    'op' in value &&
    typeof (value as { op?: unknown }).op === 'string' &&
    (value as { op: string }).op in OPERATOR_STEP_LABELS
  )
}

export function formatDiffFieldValue(
  field: string,
  value: JsonValue | null | undefined,
  inputLabelMap: ReadonlyMap<string, string>,
): string {
  if (value === null || value === undefined) {
    return EMPTY_DISPLAY
  }
  if (field === 'weight' && typeof value === 'number') {
    return `${formatPercent(value)}（${formatNumber(value, { maximumFractionDigits: 4 })}）`
  }
  if (field === 'precision_scale' && typeof value === 'number') {
    return `${formatNumber(value)} 位小数`
  }
  if (field === 'input_columns' && Array.isArray(value)) {
    if (value.length === 0) {
      return EMPTY_DISPLAY
    }
    return value
      .map((col) => (typeof col === 'string' ? formatInputColumnDisplay(col, inputLabelMap) : String(col)))
      .join('、')
  }
  if (field === 'steps' && Array.isArray(value)) {
    if (value.length === 0) {
      return EMPTY_DISPLAY
    }
    return value
      .map((item, idx) => {
        if (isStepLikeObject(item)) {
          return `${String(idx + 1)}. ${OPERATOR_STEP_LABELS[item.op]}：${formatOperatorStepSummary(item, inputLabelMap)}`
        }
        return `${String(idx + 1)}. ${JSON.stringify(item)}`
      })
      .join('\n')
  }
  if (typeof value === 'string') {
    return value.trim() || EMPTY_DISPLAY
  }
  if (typeof value === 'number') {
    return formatNumber(value, { maximumFractionDigits: 4 })
  }
  if (typeof value === 'boolean') {
    return value ? '是' : '否'
  }
  return JSON.stringify(value)
}

export function createDefaultOperatorStep(op: OperatorStepKind, inputs: readonly InputBindingSpec[]): OperatorStep {
  const numericCols = inputs
    .filter((item) => item.data_type === 'float' || item.data_type === 'int')
    .map((item) => item.column_name)
  const fallbackFirst = numericCols[0] ?? inputs[0]?.column_name ?? 'sales_actual'
  const fallbackSecond = numericCols[1] ?? numericCols[0] ?? inputs[0]?.column_name ?? 'sales_target'

  switch (op) {
    case 'ratio':
      return {
        op: 'ratio',
        numerator_column: fallbackFirst,
        denominator_column: fallbackSecond,
        zero_denominator_fallback: 0,
      }
    case 'achievement_rate':
      return {
        op: 'achievement_rate',
        actual_column: fallbackFirst,
        target_column: fallbackSecond,
        direction: AchievementRateStepDirection.higher_is_better,
        zero_target_fallback: 0,
        zero_actual_lower_is_better_fallback: 0,
      }
    case 'piecewise_score':
      return {
        op: 'piecewise_score',
        mode: PiecewiseScoreStepMode.step,
        bands: [
          { min_value: 1, max_value: null, include_min: true, include_max: false, score: 100, end_score: null },
          { min_value: null, max_value: 1, include_min: true, include_max: false, score: 60, end_score: null },
        ],
        default_score: 0,
      }
    case 'cap_floor':
      return {
        op: 'cap_floor',
        min_score: 0,
        max_score: 120,
      }
    case 'adjustment':
      return {
        op: 'adjustment',
        column: fallbackFirst,
        operation: AdjustmentStepOperation.add,
        null_fill: 0,
      }
    case 'custom':
      return {
        op: 'custom',
        operator_name: 'custom_rule',
        params: {},
      }
  }
}

export function cloneMetricDefinition(metric: MetricDefinition): MetricDefinition {
  return {
    ...metric,
    input_columns: [...(metric.input_columns ?? [])],
    steps: metric.steps.map((step) => {
      if (step.op === 'piecewise_score') {
        return {
          ...step,
          bands: step.bands.map((band) => ({ ...band })),
        }
      }
      if (step.op === 'custom') {
        return {
          ...step,
          params: step.params ? { ...step.params } : {},
        }
      }
      return { ...step }
    }),
  }
}

export function replaceMetricInFormula(formula: FormulaDefinition, updatedMetric: MetricDefinition): FormulaDefinition {
  return {
    ...formula,
    metrics: formula.metrics.map((item) =>
      item.code === updatedMetric.code ? cloneMetricDefinition(updatedMetric) : item,
    ),
  }
}

const CUSTOM_OPERATOR_NAME_REGEX = /^[a-z][a-z0-9_]{0,62}$/

export function validateMetricDraft(
  draft: MetricDefinition,
  allMetrics: readonly MetricDefinition[],
  inputs: readonly InputBindingSpec[],
): string[] {
  const errors: string[] = []
  const inputSet = new Set(inputs.map((item) => item.column_name))

  if (!draft.name.trim()) {
    errors.push('指标名称不能为空')
  } else if (draft.name.trim().length > 64) {
    errors.push('指标名称不能超过 64 个字')
  }

  if (!Number.isFinite(draft.weight) || draft.weight < 0) {
    errors.push('指标权重必须为大于等于 0 的数值')
  } else {
    const otherWeight = allMetrics
      .filter((item) => item.code !== draft.code)
      .reduce((sum, item) => sum + item.weight, 0)
    if (otherWeight + draft.weight <= 0) {
      errors.push('全部考核指标权重之和必须大于 0')
    }
  }

  if (draft.source_excerpt && draft.source_excerpt.trim().length > 500) {
    errors.push('原文出处摘录不能超过 500 个字')
  }

  if (draft.steps.length === 0) {
    errors.push('至少需要保留 1 个算子计算步骤')
  }

  draft.steps.forEach((step, idx) => {
    const stepLabel = `第 ${String(idx + 1)} 步`
    if (step.op === 'ratio') {
      if (!inputSet.has(step.numerator_column) || !inputSet.has(step.denominator_column)) {
        errors.push(`${stepLabel}占比算子必须引用公式已声明的输入列`)
      }
    } else if (step.op === 'achievement_rate') {
      if (!inputSet.has(step.actual_column) || !inputSet.has(step.target_column)) {
        errors.push(`${stepLabel}达成率算子必须引用公式已声明的输入列`)
      }
    } else if (step.op === 'adjustment') {
      if (!inputSet.has(step.column)) {
        errors.push(`${stepLabel}加减分算子必须引用公式已声明的输入列`)
      }
    } else if (step.op === 'cap_floor') {
      if (
        step.min_score !== null &&
        step.min_score !== undefined &&
        step.max_score !== null &&
        step.max_score !== undefined &&
        step.min_score > step.max_score
      ) {
        errors.push(`${stepLabel}封顶保底算子的保底分不能大于封顶分`)
      }
    } else if (step.op === 'piecewise_score') {
      if (step.bands.length === 0) {
        errors.push(`${stepLabel}分段打分至少需要配置 1 个分段区间`)
      }
      step.bands.forEach((band, bandIdx) => {
        const bandLabel = `${stepLabel}第 ${String(bandIdx + 1)} 段`
        if (
          band.min_value !== null &&
          band.min_value !== undefined &&
          band.max_value !== null &&
          band.max_value !== undefined &&
          band.min_value > band.max_value
        ) {
          errors.push(`${bandLabel}的下界不能大于上界`)
        }
        if (step.mode === PiecewiseScoreStepMode.linear && band.end_score !== null && band.end_score !== undefined) {
          if (
            band.min_value === null ||
            band.min_value === undefined ||
            band.max_value === null ||
            band.max_value === undefined
          ) {
            errors.push(`${bandLabel}配置线性插值终点得分时，必须同时指定下界和上界`)
          } else if (band.min_value === band.max_value) {
            errors.push(`${bandLabel}线性插值区间上下界不能相等`)
          }
        }
      })
    } else {
      if (!CUSTOM_OPERATOR_NAME_REGEX.test(step.operator_name.trim())) {
        errors.push(`${stepLabel}自定义算子名称仅允许小写字母开头及小写字母、数字、下划线`)
      }
    }
  })

  return errors
}

export interface ConfirmationProgressSummary {
  confirmedCount: number
  totalCount: number
  unconfirmedMetrics: MetricDefinition[]
  allConfirmed: boolean
  percent: number
}

export function getConfirmationProgress(version: AssessmentFormulaVersionItem): ConfirmationProgressSummary {
  const metrics = version.formula_definition?.metrics ?? []
  const confirmedSet = new Set(version.confirmed_metric_codes)
  const unconfirmedMetrics = metrics.filter((item) => !confirmedSet.has(item.code))
  const totalCount = metrics.length
  const confirmedCount = Math.max(0, totalCount - unconfirmedMetrics.length)
  const allConfirmed = version.all_metrics_confirmed && totalCount > 0 && unconfirmedMetrics.length === 0
  const percent = totalCount > 0 ? Math.round((confirmedCount / totalCount) * 100) : 0
  return {
    confirmedCount,
    totalCount,
    unconfirmedMetrics,
    allConfirmed,
    percent,
  }
}
