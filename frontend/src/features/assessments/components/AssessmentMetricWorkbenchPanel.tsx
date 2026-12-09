import { Alert, Button, Card, Input, TextArea } from '@heroui/react'
import { Check, CheckCircle2, FileSearch, Pencil, Save, X } from 'lucide-react'
import { useMemo, useState } from 'react'

import {
  FormulaMetricDiffItemChangeType,
  PiecewiseScoreStepMode,
  type AssessmentFormulaVersionItem,
  type FormulaDefinition,
  type FormulaDiffResponse,
  type FormulaMetricDiffItem,
  type MetricConfirmationItem,
  type MetricDefinition,
} from '@/api/generated/model'
import { FormField } from '@/components/common/FormField'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProChip } from '@/components/common/ProChip'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect } from '@/components/common/ProSelect'
import { AssessmentMetricStepEditor } from '@/features/assessments/components/AssessmentMetricStepEditor'
import {
  FORMULA_DIFF_CHANGE_META,
  FORMULA_DIFF_FIELD_LABELS,
  OPERATOR_STEP_LABELS,
  PRECISION_SCALE_OPTIONS,
} from '@/features/assessments/constants'
import {
  buildInputLabelMap,
  cloneMetricDefinition,
  formatDiffFieldValue,
  formatInputColumnDisplay,
  formatOperatorStepSummary,
  formatPiecewiseBandInterval,
  replaceMetricInFormula,
  validateMetricDraft,
} from '@/features/assessments/utils/formula-helpers'
import { EMPTY_DISPLAY, formatDateTime, formatNumber, formatPercent } from '@/lib/format'

export type MetricFilterMode = 'all' | 'unconfirmed' | 'changed'

export interface AssessmentMetricWorkbenchPanelProps {
  version: AssessmentFormulaVersionItem
  formula: FormulaDefinition
  diff: FormulaDiffResponse | null
  selectedMetricCode: string
  canEdit: boolean
  isSavingDraft: boolean
  isConfirmingMetric: boolean
  onSelectMetric: (metricCode: string) => void
  onSaveMetricDraft: (
    nextFormula: FormulaDefinition,
    meta: { metricName: string; wasConfirmed: boolean },
  ) => Promise<boolean>
  onConfirmMetric: (metricCode: string, metricName: string) => Promise<void>
}

export function AssessmentMetricWorkbenchPanel({
  version,
  formula,
  diff,
  selectedMetricCode,
  canEdit,
  isSavingDraft,
  isConfirmingMetric,
  onSelectMetric,
  onSaveMetricDraft,
  onConfirmMetric,
}: AssessmentMetricWorkbenchPanelProps) {
  const [filterMode, setFilterMode] = useState<MetricFilterMode>('all')
  const [editingDraft, setEditingDraft] = useState<MetricDefinition | null>(null)
  const [draftErrors, setDraftErrors] = useState<string[]>([])

  const inputLabelMap = useMemo(() => buildInputLabelMap(formula.inputs), [formula.inputs])

  const confirmedSet = useMemo(() => new Set(version.confirmed_metric_codes), [version.confirmed_metric_codes])
  const confirmationByCode = useMemo(() => {
    const map = new Map<string, MetricConfirmationItem>()
    for (const item of version.metric_confirmations ?? []) {
      map.set(item.metric_code, item)
    }
    return map
  }, [version.metric_confirmations])

  const diffByCode = useMemo(() => {
    const map = new Map<string, FormulaMetricDiffItem>()
    for (const item of diff?.items ?? []) {
      map.set(item.metric_code, item)
    }
    return map
  }, [diff])

  const removedMetrics = useMemo(
    () => (diff?.items ?? []).filter((item) => item.change_type === FormulaMetricDiffItemChangeType.removed),
    [diff],
  )

  const filteredMetrics = useMemo(() => {
    return formula.metrics.filter((metric) => {
      if (filterMode === 'unconfirmed') {
        return !confirmedSet.has(metric.code)
      }
      if (filterMode === 'changed') {
        const diffItem = diffByCode.get(metric.code)
        return (
          diffItem !== undefined &&
          (diffItem.change_type === FormulaMetricDiffItemChangeType.added ||
            diffItem.change_type === FormulaMetricDiffItemChangeType.modified)
        )
      }
      return true
    })
  }, [confirmedSet, diffByCode, filterMode, formula.metrics])

  const unconfirmedCount = formula.metrics.filter((m) => !confirmedSet.has(m.code)).length
  const changedCount = formula.metrics.filter((m) => {
    const d = diffByCode.get(m.code)
    return (
      d !== undefined &&
      (d.change_type === FormulaMetricDiffItemChangeType.added ||
        d.change_type === FormulaMetricDiffItemChangeType.modified)
    )
  }).length

  const activeMetric = formula.metrics.find((item) => item.code === selectedMetricCode) ?? formula.metrics[0] ?? null
  const isEditing = editingDraft !== null && activeMetric !== null && editingDraft.code === activeMetric.code
  const isActiveConfirmed = activeMetric !== null && confirmedSet.has(activeMetric.code)
  const activeConfirmation = activeMetric ? confirmationByCode.get(activeMetric.code) : undefined
  const activeDiff = activeMetric ? diffByCode.get(activeMetric.code) : undefined
  const changedFieldsSet = useMemo(
    () => new Set((activeDiff?.changed_fields ?? []).map((item) => item.field)),
    [activeDiff],
  )

  const handleSelectMetric = (metricCode: string) => {
    setEditingDraft(null)
    setDraftErrors([])
    onSelectMetric(metricCode)
  }

  const handleStartEdit = () => {
    if (!activeMetric) {
      return
    }
    setDraftErrors([])
    setEditingDraft(cloneMetricDefinition(activeMetric))
  }

  const handleCancelEdit = () => {
    setEditingDraft(null)
    setDraftErrors([])
  }

  const handleSaveEdit = async () => {
    if (!editingDraft || !activeMetric) {
      return
    }
    const validationErrors = validateMetricDraft(editingDraft, formula.metrics, formula.inputs)
    if (validationErrors.length > 0) {
      setDraftErrors(validationErrors)
      return
    }

    const cleanedMetric: MetricDefinition = {
      ...editingDraft,
      name: editingDraft.name.trim(),
      source_excerpt: editingDraft.source_excerpt?.trim() ? editingDraft.source_excerpt.trim() : null,
    }
    const nextFormula = replaceMetricInFormula(formula, cleanedMetric)
    const ok = await onSaveMetricDraft(nextFormula, {
      metricName: cleanedMetric.name,
      wasConfirmed: isActiveConfirmed,
    })
    if (ok) {
      setEditingDraft(null)
      setDraftErrors([])
    }
  }

  return (
    <div className="grid grid-cols-1 gap-3 xl:grid-cols-12" data-testid="formula-metric-workbench">
      {/* 左侧：原文出处对照区 */}
      <Card className="flex min-w-0 flex-col rounded-lg border border-separator bg-surface p-0 xl:col-span-5">
        <Card.Header className="flex flex-col gap-2.5 border-b border-separator px-4 py-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <FileSearch className="size-4 text-accent" aria-hidden="true" />
              <Card.Title className="text-sm font-semibold text-foreground">考核方案原文出处对照</Card.Title>
            </div>
            <span className="text-xs text-muted tabular-nums">共 {formatNumber(formula.metrics.length)} 项指标</span>
          </div>

          <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="指标筛选">
            <Button
              type="button"
              size="sm"
              variant={filterMode === 'all' ? 'primary' : 'outline'}
              onPress={() => {
                setFilterMode('all')
              }}
            >
              全部（{formatNumber(formula.metrics.length)}）
            </Button>
            <Button
              type="button"
              size="sm"
              variant={filterMode === 'unconfirmed' ? 'primary' : 'outline'}
              onPress={() => {
                setFilterMode('unconfirmed')
              }}
            >
              待确认（{formatNumber(unconfirmedCount)}）
            </Button>
            <Button
              type="button"
              size="sm"
              variant={filterMode === 'changed' ? 'primary' : 'outline'}
              onPress={() => {
                setFilterMode('changed')
              }}
            >
              较上月有变化（{formatNumber(changedCount)}）
            </Button>
          </div>
        </Card.Header>

        <Card.Content className="flex max-h-[720px] flex-col gap-2.5 overflow-y-auto overscroll-contain p-3">
          {filteredMetrics.length === 0 ? (
            <div className="rounded-md border border-separator bg-surface-secondary px-4 py-8 text-center text-xs text-muted">
              当前筛选条件下暂无指标。
            </div>
          ) : (
            filteredMetrics.map((metric, index) => {
              const isSelected = activeMetric?.code === metric.code
              const isConfirmed = confirmedSet.has(metric.code)
              const metricDiff = diffByCode.get(metric.code)
              const showDiffChip =
                metricDiff !== undefined && metricDiff.change_type !== FormulaMetricDiffItemChangeType.unchanged

              return (
                <button
                  key={metric.code}
                  type="button"
                  data-testid={`source-excerpt-card-${metric.code}`}
                  aria-current={isSelected ? 'true' : undefined}
                  onClick={() => {
                    handleSelectMetric(metric.code)
                  }}
                  className={`flex w-full flex-col gap-2 rounded-lg border p-3 text-left transition-colors focus-visible:outline-2 focus-visible:outline-accent motion-reduce:transition-none ${
                    isSelected
                      ? 'border-accent-border bg-accent-soft'
                      : 'border-separator bg-surface hover:bg-surface-secondary'
                  }`}
                >
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-mono text-xs text-muted tabular-nums">
                          {String(index + 1).padStart(2, '0')}
                        </span>
                        <span className="text-sm font-semibold break-words text-foreground">{metric.name}</span>
                      </div>
                      <span className="mt-0.5 block font-mono text-xs text-muted">
                        {metric.code} · 权重 {formatPercent(metric.weight)}
                      </span>
                    </div>

                    <div className="flex shrink-0 flex-wrap items-center gap-1">
                      {showDiffChip ? (
                        <ProChip tone={FORMULA_DIFF_CHANGE_META[metricDiff.change_type].chipColor}>
                          {FORMULA_DIFF_CHANGE_META[metricDiff.change_type].label}
                        </ProChip>
                      ) : null}
                      <ProChip tone={isConfirmed ? 'success' : 'warning'}>{isConfirmed ? '已确认' : '待确认'}</ProChip>
                    </div>
                  </div>

                  <blockquote
                    className={`rounded-md border-l-2 px-2.5 py-2 text-xs leading-relaxed break-words ${
                      isSelected
                        ? 'border-accent bg-surface text-foreground'
                        : 'border-border bg-surface-secondary text-muted'
                    }`}
                  >
                    {metric.source_excerpt?.trim() ? metric.source_excerpt : '未摘录原文出处，可在右侧编辑补充。'}
                  </blockquote>
                </button>
              )
            })
          )}

          {removedMetrics.length > 0 ? (
            <div
              data-testid="removed-metrics-callout"
              className="mt-1 flex flex-col gap-1.5 rounded-lg border border-danger-border bg-danger-soft p-3"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-semibold text-danger-soft-foreground">
                  较上月已取消指标（{formatNumber(removedMetrics.length)} 项）
                </span>
                <ProChip tone="danger">已取消</ProChip>
              </div>
              <ul className="flex flex-col gap-1 text-xs text-danger-soft-foreground">
                {removedMetrics.map((item) => (
                  <li key={item.metric_code} className="flex flex-wrap items-center gap-1.5">
                    <span className="font-medium line-through">{item.metric_name}</span>
                    <span className="font-mono opacity-80">({item.metric_code})</span>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </Card.Content>
      </Card>

      {/* 右侧：结构化指标定义、编辑与逐条确认区 */}
      <Card className="flex min-w-0 flex-col rounded-lg border border-separator bg-surface p-0 xl:col-span-7">
        {!activeMetric ? (
          <Card.Content className="px-4 py-12 text-center text-sm text-muted">
            请先在左侧选择一个考核指标。
          </Card.Content>
        ) : (
          <>
            <Card.Header className="flex flex-row flex-wrap items-start justify-between gap-3 border-b border-separator px-4 py-3">
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                  <Card.Title className="text-sm font-semibold break-words text-foreground">
                    {activeMetric.name}
                  </Card.Title>
                  <ProChip tone="default" className="font-mono">
                    {activeMetric.code}
                  </ProChip>
                  <ProChip tone={isActiveConfirmed ? 'success' : 'warning'}>
                    {isActiveConfirmed ? '已确认' : '待确认'}
                  </ProChip>
                  {activeDiff && activeDiff.change_type !== FormulaMetricDiffItemChangeType.unchanged ? (
                    <ProChip tone={FORMULA_DIFF_CHANGE_META[activeDiff.change_type].chipColor}>
                      较上月{FORMULA_DIFF_CHANGE_META[activeDiff.change_type].label}
                    </ProChip>
                  ) : null}
                </div>
                <p className="mt-1 text-xs text-muted tabular-nums">
                  {isActiveConfirmed && activeConfirmation
                    ? `已于 ${formatDateTime(activeConfirmation.confirmed_at)} 完成人工确认（修改指标将自动失效确认）`
                    : '请对照左侧考核方案原文核验权重、算子步骤与分段区间，核对无误后点击「确认此指标」'}
                </p>
              </div>

              {canEdit && !isEditing ? (
                <div className="flex shrink-0 flex-wrap items-center gap-2">
                  <Button type="button" size="sm" variant="outline" onPress={handleStartEdit}>
                    <Pencil className="size-3.5" aria-hidden="true" />
                    编辑指标
                  </Button>
                  {!isActiveConfirmed ? (
                    <Button
                      type="button"
                      size="sm"
                      variant="primary"
                      isPending={isConfirmingMetric}
                      onPress={() => {
                        void onConfirmMetric(activeMetric.code, activeMetric.name)
                      }}
                    >
                      <Check className="size-3.5" aria-hidden="true" />
                      确认此指标
                    </Button>
                  ) : (
                    <span className="inline-flex items-center gap-1 rounded-md border border-success-border bg-success-soft px-2.5 py-1 text-xs font-medium text-success-soft-foreground">
                      <CheckCircle2 className="size-3.5" aria-hidden="true" />
                      已逐条确认
                    </span>
                  )}
                </div>
              ) : null}
            </Card.Header>

            <Card.Content className="flex flex-col gap-4 p-4">
              {activeDiff &&
              activeDiff.change_type === FormulaMetricDiffItemChangeType.modified &&
              (activeDiff.changed_fields?.length ?? 0) > 0 &&
              !isEditing ? (
                <div
                  data-testid="metric-inline-diff-banner"
                  className="flex flex-col gap-2 rounded-lg border border-warning-border bg-warning-soft p-3"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-xs font-semibold text-warning-soft-foreground">
                      较上月已发布版本存在 {formatNumber(activeDiff.changed_fields?.length ?? 0)} 项字段变更
                    </span>
                    {diff?.baseline_effective_month ? (
                      <span className="font-mono text-xs text-warning-soft-foreground tabular-nums">
                        基线：{diff.baseline_effective_month} v{formatNumber(diff.baseline_version_no ?? 1)}
                      </span>
                    ) : null}
                  </div>
                  <div className="flex flex-col gap-1.5">
                    {(activeDiff.changed_fields ?? []).map((change) => (
                      <div
                        key={change.field}
                        className="rounded-md border border-warning-border bg-surface px-2.5 py-1.5 text-xs"
                      >
                        <span className="font-medium text-foreground">
                          {FORMULA_DIFF_FIELD_LABELS[change.field] ?? change.field}：
                        </span>
                        <span className="ml-1 text-muted line-through">
                          {formatDiffFieldValue(change.field, change.before, inputLabelMap)}
                        </span>
                        <span className="mx-1.5 text-muted">→</span>
                        <span className="font-medium text-foreground">
                          {formatDiffFieldValue(change.field, change.after, inputLabelMap)}
                        </span>
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}

              {editingDraft !== null && editingDraft.code === activeMetric.code ? (
                <div className="flex flex-col gap-4" data-testid="metric-inline-editor">
                  {isActiveConfirmed ? (
                    <div role="status">
                      <Alert status="warning">
                        <Alert.Indicator />
                        <Alert.Content>
                          <Alert.Title>保存修改将自动失效本指标确认</Alert.Title>
                          <Alert.Description className="text-xs">
                            该指标当前已完成确认。保存任何修改后，系统将自动失效本指标确认并重置试算结果，需重新逐条确认。
                          </Alert.Description>
                        </Alert.Content>
                      </Alert>
                    </div>
                  ) : null}

                  {draftErrors.length > 0 ? (
                    <div role="alert">
                      <Alert status="danger">
                        <Alert.Indicator />
                        <Alert.Content>
                          <Alert.Title>指标定义校验未通过</Alert.Title>
                          <Alert.Description className="text-xs">
                            <ul className="mt-1 list-disc space-y-0.5 pl-4">
                              {draftErrors.map((err) => (
                                <li key={err}>{err}</li>
                              ))}
                            </ul>
                          </Alert.Description>
                        </Alert.Content>
                      </Alert>
                    </div>
                  ) : null}

                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                    <FormField label="指标中文名称" required>
                      <Input
                        aria-label="指标中文名称"
                        value={editingDraft.name}
                        disabled={isSavingDraft}
                        className="h-8 rounded-md border border-border bg-surface px-2.5 text-sm text-foreground"
                        onChange={(event) => {
                          setEditingDraft({ ...editingDraft, name: event.target.value })
                        }}
                      />
                    </FormField>

                    <FormField label="指标权重（小数，如 0.6 表示 60%）" required>
                      <ProNumberInput
                        aria-label="指标权重"
                        min={0}
                        max={10}
                        step={0.05}
                        value={editingDraft.weight}
                        disabled={isSavingDraft}
                        onChange={(next) => {
                          setEditingDraft({ ...editingDraft, weight: next ?? 0 })
                        }}
                      />
                    </FormField>

                    <FormField label="小数精度">
                      <ProSelect
                        aria-label="指标小数精度"
                        value={
                          editingDraft.precision_scale !== null && editingDraft.precision_scale !== undefined
                            ? String(editingDraft.precision_scale)
                            : ''
                        }
                        disabled={isSavingDraft}
                        options={PRECISION_SCALE_OPTIONS}
                        onChange={(next) => {
                          setEditingDraft({
                            ...editingDraft,
                            precision_scale: next === '' ? null : Number.parseInt(next, 10),
                          })
                        }}
                      />
                    </FormField>
                  </div>

                  <FormField label="追踪原始输入列">
                    <div className="flex flex-wrap gap-x-4 gap-y-2 rounded-md border border-separator bg-surface-secondary p-2.5">
                      {formula.inputs.map((spec) => {
                        const checked = (editingDraft.input_columns ?? []).includes(spec.column_name)
                        return (
                          <ProCheckbox
                            key={spec.column_name}
                            checked={checked}
                            disabled={isSavingDraft}
                            label={`${spec.label}（${spec.column_name}）`}
                            onChange={(isChecked) => {
                              const current = editingDraft.input_columns ?? []
                              const nextCols = isChecked
                                ? [...new Set([...current, spec.column_name])]
                                : current.filter((c) => c !== spec.column_name)
                              setEditingDraft({ ...editingDraft, input_columns: nextCols })
                            }}
                          />
                        )
                      })}
                    </div>
                  </FormField>

                  <FormField
                    label="考核方案原文出处摘录"
                    description={`最多 500 字（当前 ${formatNumber(editingDraft.source_excerpt?.length ?? 0)} / 500）`}
                  >
                    <TextArea
                      aria-label="考核方案原文出处摘录"
                      fullWidth
                      rows={3}
                      value={editingDraft.source_excerpt ?? ''}
                      disabled={isSavingDraft}
                      placeholder="粘贴或整理考核方案文档中对应的原始条款"
                      onChange={(event) => {
                        setEditingDraft({ ...editingDraft, source_excerpt: event.target.value })
                      }}
                    />
                  </FormField>

                  <div className="flex flex-col gap-2">
                    <span className="text-xs font-semibold text-foreground">有序算子计算步骤</span>
                    <AssessmentMetricStepEditor
                      steps={editingDraft.steps}
                      inputs={formula.inputs}
                      disabled={isSavingDraft}
                      onChange={(nextSteps) => {
                        setEditingDraft({ ...editingDraft, steps: nextSteps })
                      }}
                    />
                  </div>

                  <div className="flex flex-wrap items-center justify-end gap-2 border-t border-separator pt-3">
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      isDisabled={isSavingDraft}
                      onPress={handleCancelEdit}
                    >
                      <X className="size-3.5" aria-hidden="true" />
                      取消编辑
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="primary"
                      isPending={isSavingDraft}
                      onPress={() => {
                        void handleSaveEdit()
                      }}
                    >
                      <Save className="size-3.5" aria-hidden="true" />
                      保存指标修改
                    </Button>
                  </div>
                </div>
              ) : (
                <div className="flex flex-col gap-4" data-testid="metric-readonly-detail">
                  <dl className="grid grid-cols-1 gap-3 lg:grid-cols-3">
                    <div
                      className={`min-w-0 rounded-md border p-3 ${
                        changedFieldsSet.has('weight')
                          ? 'border-warning-border bg-warning-soft'
                          : 'border-separator bg-surface-secondary'
                      }`}
                    >
                      <dt className="text-xs text-muted">指标权重</dt>
                      <dd className="mt-1 text-base font-semibold text-foreground tabular-nums">
                        {formatPercent(activeMetric.weight)}
                        <span className="ml-1.5 font-mono text-xs font-normal text-muted">
                          ({formatNumber(activeMetric.weight, { maximumFractionDigits: 4 })})
                        </span>
                      </dd>
                    </div>

                    <div
                      className={`min-w-0 rounded-md border p-3 ${
                        changedFieldsSet.has('precision_scale')
                          ? 'border-warning-border bg-warning-soft'
                          : 'border-separator bg-surface-secondary'
                      }`}
                    >
                      <dt className="text-xs text-muted">小数保留精度</dt>
                      <dd className="mt-1 text-base font-semibold text-foreground tabular-nums">
                        {formatNumber(activeMetric.precision_scale ?? formula.precision_scale ?? 2)} 位
                        <span className="ml-1.5 text-xs font-normal text-muted">
                          {activeMetric.precision_scale !== null && activeMetric.precision_scale !== undefined
                            ? '指标覆盖'
                            : '继承公式默认'}
                        </span>
                      </dd>
                    </div>

                    <div
                      className={`min-w-0 rounded-md border p-3 ${
                        changedFieldsSet.has('input_columns')
                          ? 'border-warning-border bg-warning-soft'
                          : 'border-separator bg-surface-secondary'
                      }`}
                    >
                      <dt className="text-xs text-muted">追踪输入列</dt>
                      <dd className="mt-1 flex min-w-0 flex-wrap gap-1">
                        {(activeMetric.input_columns ?? []).length === 0 ? (
                          <span className="text-xs text-muted">{EMPTY_DISPLAY}</span>
                        ) : (
                          (activeMetric.input_columns ?? []).map((col) => {
                            const label = formatInputColumnDisplay(col, inputLabelMap)
                            return (
                              <ProChip key={col} tone="default" className="max-w-full shrink font-mono">
                                <span className="block max-w-full truncate" title={label}>
                                  {label}
                                </span>
                              </ProChip>
                            )
                          })
                        )}
                      </dd>
                    </div>
                  </dl>

                  <div className="flex flex-col gap-2.5">
                    <div className="flex items-center justify-between gap-2">
                      <h3 className="text-xs font-semibold text-foreground">
                        有序算子计算步骤（共 {formatNumber(activeMetric.steps.length)} 步）
                      </h3>
                      {changedFieldsSet.has('steps') ? <ProChip tone="warning">算子步骤较上月已修改</ProChip> : null}
                    </div>

                    {activeMetric.steps.map((step, idx) => (
                      <div
                        key={`${step.op}-${String(idx)}`}
                        className={`flex flex-col gap-2 rounded-lg border p-3 ${
                          changedFieldsSet.has('steps')
                            ? 'border-warning-border bg-surface-secondary'
                            : 'border-separator bg-surface-secondary'
                        }`}
                      >
                        <div className="flex flex-wrap items-center gap-2">
                          <ProChip tone="accent" className="font-mono tabular-nums">
                            步骤 {formatNumber(idx + 1)}
                          </ProChip>
                          <span className="text-xs font-semibold text-foreground">{OPERATOR_STEP_LABELS[step.op]}</span>
                          <span className="text-xs text-muted">{formatOperatorStepSummary(step, inputLabelMap)}</span>
                        </div>

                        {step.op === 'piecewise_score' ? (
                          <div className="overflow-x-auto rounded-md border border-separator bg-surface">
                            <table
                              aria-label={`${activeMetric.name}分段规则表`}
                              className="w-full min-w-[420px] border-separate border-spacing-0 text-left text-xs"
                            >
                              <thead>
                                <tr className="bg-surface-secondary text-muted">
                                  <th className="border-b border-separator px-3 py-2 font-medium whitespace-nowrap">
                                    段号
                                  </th>
                                  <th className="border-b border-separator px-3 py-2 font-medium whitespace-nowrap">
                                    区间范围
                                  </th>
                                  <th className="border-b border-separator px-3 py-2 font-medium whitespace-nowrap">
                                    {step.mode === PiecewiseScoreStepMode.linear ? '起点得分' : '区间得分'}
                                  </th>
                                  {step.mode === PiecewiseScoreStepMode.linear ? (
                                    <th className="border-b border-separator px-3 py-2 font-medium whitespace-nowrap">
                                      终点得分
                                    </th>
                                  ) : null}
                                </tr>
                              </thead>
                              <tbody>
                                {step.bands.map((band, bandIdx) => (
                                  <tr key={bandIdx}>
                                    <td className="border-b border-separator px-3 py-2 text-muted tabular-nums">
                                      第 {formatNumber(bandIdx + 1)} 段
                                    </td>
                                    <td className="border-b border-separator px-3 py-2 font-mono text-foreground tabular-nums">
                                      {formatPiecewiseBandInterval(band)}
                                    </td>
                                    <td className="border-b border-separator px-3 py-2 font-medium text-foreground tabular-nums">
                                      {formatNumber(band.score, { maximumFractionDigits: 2 })} 分
                                    </td>
                                    {step.mode === PiecewiseScoreStepMode.linear ? (
                                      <td className="border-b border-separator px-3 py-2 font-medium text-foreground tabular-nums">
                                        {band.end_score !== null && band.end_score !== undefined
                                          ? `${formatNumber(band.end_score, { maximumFractionDigits: 2 })} 分`
                                          : '恒定分'}
                                      </td>
                                    ) : null}
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </div>
                        ) : null}
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </Card.Content>
          </>
        )}
      </Card>
    </div>
  )
}
