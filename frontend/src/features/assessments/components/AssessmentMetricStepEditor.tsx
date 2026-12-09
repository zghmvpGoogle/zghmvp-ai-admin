import { Button, Input } from '@heroui/react'
import { ArrowDown, ArrowUp, Plus, Trash2 } from 'lucide-react'
import { useState } from 'react'

import {
  AchievementRateStepDirection,
  AdjustmentStepOperation,
  PiecewiseScoreStepMode,
  type InputBindingSpec,
  type OperatorStep,
  type PiecewiseBand,
} from '@/api/generated/model'
import { FormField } from '@/components/common/FormField'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProChip } from '@/components/common/ProChip'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import {
  ACHIEVEMENT_DIRECTION_OPTIONS,
  ADJUSTMENT_OPERATION_OPTIONS,
  OPERATOR_STEP_KIND_OPTIONS,
  OPERATOR_STEP_LABELS,
  PIECEWISE_MODE_OPTIONS,
  type OperatorStepKind,
} from '@/features/assessments/constants'
import { createDefaultOperatorStep } from '@/features/assessments/utils/formula-helpers'
import { formatNumber } from '@/lib/format'

export interface AssessmentMetricStepEditorProps {
  steps: readonly OperatorStep[]
  inputs: readonly InputBindingSpec[]
  disabled?: boolean
  onChange: (nextSteps: OperatorStep[]) => void
}

export function AssessmentMetricStepEditor({
  steps,
  inputs,
  disabled = false,
  onChange,
}: AssessmentMetricStepEditorProps) {
  const [newStepKind, setNewStepKind] = useState<OperatorStepKind>('piecewise_score')

  const columnOptions: readonly ProSelectOption[] = inputs.map((item) => ({
    value: item.column_name,
    label: `${item.label}（${item.column_name}）`,
  }))

  const updateStepAt = (index: number, nextStep: OperatorStep) => {
    onChange(steps.map((item, idx) => (idx === index ? nextStep : item)))
  }

  const removeStepAt = (index: number) => {
    if (steps.length <= 1) {
      return
    }
    onChange(steps.filter((_, idx) => idx !== index))
  }

  const moveStep = (index: number, delta: -1 | 1) => {
    const target = index + delta
    if (target < 0 || target >= steps.length) {
      return
    }
    const copy = [...steps]
    const current = copy[index]
    const swap = copy[target]
    if (!current || !swap) {
      return
    }
    copy[index] = swap
    copy[target] = current
    onChange(copy)
  }

  const handleAddStep = () => {
    onChange([...steps, createDefaultOperatorStep(newStepKind, inputs)])
  }

  return (
    <div className="flex flex-col gap-3">
      {steps.map((step, index) => (
        <div
          key={`${step.op}-${String(index)}`}
          data-testid={`metric-step-editor-${String(index)}`}
          className="flex flex-col gap-3 rounded-lg border border-separator bg-surface-secondary p-3"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <ProChip tone="accent" className="font-mono tabular-nums">
                步骤 {formatNumber(index + 1)}
              </ProChip>
              <span className="text-xs font-semibold text-foreground">{OPERATOR_STEP_LABELS[step.op]}</span>
            </div>

            <div className="flex items-center gap-1">
              <Button
                type="button"
                isIconOnly
                size="sm"
                variant="ghost"
                aria-label={`上移第 ${String(index + 1)} 步`}
                isDisabled={disabled || index === 0}
                onPress={() => {
                  moveStep(index, -1)
                }}
              >
                <ArrowUp className="size-3.5" aria-hidden="true" />
              </Button>
              <Button
                type="button"
                isIconOnly
                size="sm"
                variant="ghost"
                aria-label={`下移第 ${String(index + 1)} 步`}
                isDisabled={disabled || index === steps.length - 1}
                onPress={() => {
                  moveStep(index, 1)
                }}
              >
                <ArrowDown className="size-3.5" aria-hidden="true" />
              </Button>
              <Button
                type="button"
                isIconOnly
                size="sm"
                variant="ghost"
                aria-label={`删除第 ${String(index + 1)} 步`}
                className="text-danger"
                isDisabled={disabled || steps.length <= 1}
                onPress={() => {
                  removeStepAt(index)
                }}
              >
                <Trash2 className="size-3.5" aria-hidden="true" />
              </Button>
            </div>
          </div>

          {step.op === 'ratio' ? (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
              <FormField label="分子列">
                <ProSelect
                  aria-label={`第 ${String(index + 1)} 步分子列`}
                  size="sm"
                  value={step.numerator_column}
                  disabled={disabled}
                  options={columnOptions}
                  onChange={(next) => {
                    updateStepAt(index, { ...step, numerator_column: next })
                  }}
                />
              </FormField>
              <FormField label="分母列">
                <ProSelect
                  aria-label={`第 ${String(index + 1)} 步分母列`}
                  size="sm"
                  value={step.denominator_column}
                  disabled={disabled}
                  options={columnOptions}
                  onChange={(next) => {
                    updateStepAt(index, { ...step, denominator_column: next })
                  }}
                />
              </FormField>
              <FormField label="零分母回退值">
                <ProNumberInput
                  aria-label={`第 ${String(index + 1)} 步零分母回退值`}
                  size="sm"
                  step={0.01}
                  value={step.zero_denominator_fallback ?? 0}
                  disabled={disabled}
                  onChange={(next) => {
                    updateStepAt(index, { ...step, zero_denominator_fallback: next ?? 0 })
                  }}
                />
              </FormField>
            </div>
          ) : null}

          {step.op === 'achievement_rate' ? (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
              <FormField label="实际值列">
                <ProSelect
                  aria-label={`第 ${String(index + 1)} 步实际值列`}
                  size="sm"
                  value={step.actual_column}
                  disabled={disabled}
                  options={columnOptions}
                  onChange={(next) => {
                    updateStepAt(index, { ...step, actual_column: next })
                  }}
                />
              </FormField>
              <FormField label="目标值列">
                <ProSelect
                  aria-label={`第 ${String(index + 1)} 步目标值列`}
                  size="sm"
                  value={step.target_column}
                  disabled={disabled}
                  options={columnOptions}
                  onChange={(next) => {
                    updateStepAt(index, { ...step, target_column: next })
                  }}
                />
              </FormField>
              <FormField label="指标方向">
                <ProSelect
                  aria-label={`第 ${String(index + 1)} 步指标方向`}
                  size="sm"
                  value={step.direction ?? AchievementRateStepDirection.higher_is_better}
                  disabled={disabled}
                  options={ACHIEVEMENT_DIRECTION_OPTIONS}
                  onChange={(next) => {
                    updateStepAt(index, {
                      ...step,
                      direction:
                        next === AchievementRateStepDirection.lower_is_better
                          ? AchievementRateStepDirection.lower_is_better
                          : AchievementRateStepDirection.higher_is_better,
                    })
                  }}
                />
              </FormField>
              <FormField label="零目标回退达成率">
                <ProNumberInput
                  aria-label={`第 ${String(index + 1)} 步零目标回退达成率`}
                  size="sm"
                  step={0.05}
                  value={step.zero_target_fallback ?? 0}
                  disabled={disabled}
                  onChange={(next) => {
                    updateStepAt(index, { ...step, zero_target_fallback: next ?? 0 })
                  }}
                />
              </FormField>
              {step.direction === AchievementRateStepDirection.lower_is_better ? (
                <FormField label="逆向零实际回退达成率">
                  <ProNumberInput
                    aria-label={`第 ${String(index + 1)} 步逆向零实际回退达成率`}
                    size="sm"
                    step={0.05}
                    value={step.zero_actual_lower_is_better_fallback ?? 0}
                    disabled={disabled}
                    onChange={(next) => {
                      updateStepAt(index, { ...step, zero_actual_lower_is_better_fallback: next ?? 0 })
                    }}
                  />
                </FormField>
              ) : null}
            </div>
          ) : null}

          {step.op === 'piecewise_score' ? (
            <div className="flex flex-col gap-3">
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <FormField label="分段打分模式">
                  <ProSelect
                    aria-label={`第 ${String(index + 1)} 步分段模式`}
                    size="sm"
                    value={step.mode ?? PiecewiseScoreStepMode.step}
                    disabled={disabled}
                    options={PIECEWISE_MODE_OPTIONS}
                    onChange={(next) => {
                      updateStepAt(index, {
                        ...step,
                        mode:
                          next === PiecewiseScoreStepMode.linear
                            ? PiecewiseScoreStepMode.linear
                            : PiecewiseScoreStepMode.step,
                      })
                    }}
                  />
                </FormField>
                <FormField label="兜底得分（未命中区间）">
                  <ProNumberInput
                    aria-label={`第 ${String(index + 1)} 步兜底得分`}
                    size="sm"
                    step={1}
                    value={step.default_score ?? 0}
                    disabled={disabled}
                    onChange={(next) => {
                      updateStepAt(index, { ...step, default_score: next ?? 0 })
                    }}
                  />
                </FormField>
              </div>

              <div className="flex flex-col gap-2">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-medium text-foreground">
                    分段区间清单（共 {formatNumber(step.bands.length)} 段）
                  </span>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    isDisabled={disabled}
                    onPress={() => {
                      const nextBand: PiecewiseBand = {
                        min_value: 0,
                        max_value: 1,
                        include_min: true,
                        include_max: false,
                        score: 80,
                        end_score: step.mode === PiecewiseScoreStepMode.linear ? 100 : null,
                      }
                      updateStepAt(index, { ...step, bands: [...step.bands, nextBand] })
                    }}
                  >
                    <Plus className="size-3.5" aria-hidden="true" />
                    添加分段
                  </Button>
                </div>

                {step.bands.map((band, bandIdx) => {
                  const updateBand = (patch: Partial<PiecewiseBand>) => {
                    updateStepAt(index, {
                      ...step,
                      bands: step.bands.map((b, i) => (i === bandIdx ? { ...b, ...patch } : b)),
                    })
                  }
                  return (
                    <div
                      key={bandIdx}
                      data-testid={`piecewise-band-${String(index)}-${String(bandIdx)}`}
                      className="flex flex-col gap-2.5 rounded-md border border-separator bg-surface p-2.5"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-xs font-medium text-muted tabular-nums">
                          第 {formatNumber(bandIdx + 1)} 段区间
                        </span>
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          className="h-6 px-2 text-xs text-danger"
                          isDisabled={disabled || step.bands.length <= 1}
                          onPress={() => {
                            if (step.bands.length <= 1) {
                              return
                            }
                            updateStepAt(index, {
                              ...step,
                              bands: step.bands.filter((_, i) => i !== bandIdx),
                            })
                          }}
                        >
                          删除分段
                        </Button>
                      </div>

                      <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
                        <FormField label="区间下界（留空为 -∞）">
                          <ProNumberInput
                            aria-label={`第 ${String(index + 1)} 步第 ${String(bandIdx + 1)} 段下界`}
                            size="sm"
                            step={0.05}
                            placeholder="-∞"
                            value={band.min_value ?? null}
                            disabled={disabled}
                            onChange={(next) => {
                              updateBand({ min_value: next })
                            }}
                          />
                        </FormField>
                        <FormField label="区间上界（留空为 +∞）">
                          <ProNumberInput
                            aria-label={`第 ${String(index + 1)} 步第 ${String(bandIdx + 1)} 段上界`}
                            size="sm"
                            step={0.05}
                            placeholder="+∞"
                            value={band.max_value ?? null}
                            disabled={disabled}
                            onChange={(next) => {
                              updateBand({ max_value: next })
                            }}
                          />
                        </FormField>
                        <FormField label={step.mode === PiecewiseScoreStepMode.linear ? '起点得分' : '区间得分'}>
                          <ProNumberInput
                            aria-label={`第 ${String(index + 1)} 步第 ${String(bandIdx + 1)} 段得分`}
                            size="sm"
                            step={1}
                            value={band.score}
                            disabled={disabled}
                            onChange={(next) => {
                              updateBand({ score: next ?? 0 })
                            }}
                          />
                        </FormField>
                        {step.mode === PiecewiseScoreStepMode.linear ? (
                          <FormField label="线性终点得分（可选）">
                            <ProNumberInput
                              aria-label={`第 ${String(index + 1)} 步第 ${String(bandIdx + 1)} 段终点得分`}
                              size="sm"
                              step={1}
                              placeholder="恒定分留空"
                              value={band.end_score ?? null}
                              disabled={disabled}
                              onChange={(next) => {
                                updateBand({ end_score: next })
                              }}
                            />
                          </FormField>
                        ) : null}
                      </div>

                      <div className="flex flex-wrap items-center gap-4">
                        <ProCheckbox
                          checked={band.include_min !== false}
                          disabled={disabled}
                          label="包含下界（≥）"
                          onChange={(checked) => {
                            updateBand({ include_min: checked })
                          }}
                        />
                        <ProCheckbox
                          checked={band.include_max === true}
                          disabled={disabled}
                          label="包含上界（≤）"
                          onChange={(checked) => {
                            updateBand({ include_max: checked })
                          }}
                        />
                      </div>
                    </div>
                  )
                })}
              </div>
            </div>
          ) : null}

          {step.op === 'cap_floor' ? (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <FormField label="保底分（留空不设下限）">
                <ProNumberInput
                  aria-label={`第 ${String(index + 1)} 步保底分`}
                  size="sm"
                  step={1}
                  placeholder="不设保底"
                  value={step.min_score ?? null}
                  disabled={disabled}
                  onChange={(next) => {
                    updateStepAt(index, { ...step, min_score: next })
                  }}
                />
              </FormField>
              <FormField label="封顶分（留空不设上限）">
                <ProNumberInput
                  aria-label={`第 ${String(index + 1)} 步封顶分`}
                  size="sm"
                  step={1}
                  placeholder="不设封顶"
                  value={step.max_score ?? null}
                  disabled={disabled}
                  onChange={(next) => {
                    updateStepAt(index, { ...step, max_score: next })
                  }}
                />
              </FormField>
            </div>
          ) : null}

          {step.op === 'adjustment' ? (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
              <FormField label="调整列">
                <ProSelect
                  aria-label={`第 ${String(index + 1)} 步调整列`}
                  size="sm"
                  value={step.column}
                  disabled={disabled}
                  options={columnOptions}
                  onChange={(next) => {
                    updateStepAt(index, { ...step, column: next })
                  }}
                />
              </FormField>
              <FormField label="运算方向">
                <ProSelect
                  aria-label={`第 ${String(index + 1)} 步运算方向`}
                  size="sm"
                  value={step.operation ?? AdjustmentStepOperation.add}
                  disabled={disabled}
                  options={ADJUSTMENT_OPERATION_OPTIONS}
                  onChange={(next) => {
                    updateStepAt(index, {
                      ...step,
                      operation:
                        next === AdjustmentStepOperation.subtract
                          ? AdjustmentStepOperation.subtract
                          : AdjustmentStepOperation.add,
                    })
                  }}
                />
              </FormField>
              <FormField label="空值填充">
                <ProNumberInput
                  aria-label={`第 ${String(index + 1)} 步空值填充`}
                  size="sm"
                  step={1}
                  value={step.null_fill ?? 0}
                  disabled={disabled}
                  onChange={(next) => {
                    updateStepAt(index, { ...step, null_fill: next ?? 0 })
                  }}
                />
              </FormField>
            </div>
          ) : null}

          {step.op === 'custom' ? (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <FormField label="已登记算子名称">
                <Input
                  aria-label={`第 ${String(index + 1)} 步自定义算子名称`}
                  value={step.operator_name}
                  disabled={disabled}
                  placeholder="例如 bonus_curve"
                  className="h-7 rounded-md border border-border bg-surface px-2 font-mono text-xs text-foreground"
                  onChange={(event) => {
                    updateStepAt(index, { ...step, operator_name: event.target.value })
                  }}
                />
              </FormField>
              <FormField label="参数摘要">
                <p className="rounded-md border border-separator bg-surface px-2.5 py-1.5 font-mono text-xs break-all text-muted">
                  {step.params && Object.keys(step.params).length > 0 ? JSON.stringify(step.params) : '无额外参数'}
                </p>
              </FormField>
            </div>
          ) : null}
        </div>
      ))}

      <div className="flex flex-wrap items-center gap-2 rounded-md border border-dashed border-border bg-surface p-2.5">
        <div className="min-w-0 flex-1 sm:min-w-[220px]">
          <ProSelect
            aria-label="选择要添加的算子类型"
            size="sm"
            value={newStepKind}
            disabled={disabled}
            options={OPERATOR_STEP_KIND_OPTIONS}
            onChange={(next) => {
              if (next in OPERATOR_STEP_LABELS) {
                setNewStepKind(next as OperatorStepKind)
              }
            }}
          />
        </div>
        <Button type="button" size="sm" variant="outline" isDisabled={disabled} onPress={handleAddStep}>
          <Plus className="size-3.5" aria-hidden="true" />
          添加算子步骤
        </Button>
      </div>
    </div>
  )
}
