import { Alert, Button, Card } from '@heroui/react'
import { ArrowRight, GitCompareArrows, RefreshCw } from 'lucide-react'
import { useMemo, useState } from 'react'

import {
  AssessmentFormulaVersionStatus,
  FormulaMetricDiffItemChangeType,
  type AssessmentFormulaVersionItem,
  type FormulaDefinition,
  type FormulaDiffResponse,
} from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { FORMULA_DIFF_CHANGE_META, FORMULA_DIFF_FIELD_LABELS } from '@/features/assessments/constants'
import { buildInputLabelMap, formatDiffFieldValue } from '@/features/assessments/utils/formula-helpers'
import { formatNumber } from '@/lib/format'

export type DiffChangeFilter = 'all' | 'changes_only' | FormulaMetricDiffItemChangeType

export interface AssessmentFormulaDiffPanelProps {
  currentVersion: AssessmentFormulaVersionItem
  formula: FormulaDefinition
  allVersions: readonly AssessmentFormulaVersionItem[]
  selectedBaselineId: string
  diff: FormulaDiffResponse | null
  isLoading: boolean
  isFetching: boolean
  errorMessage: string | null
  onSelectBaseline: (baselineVersionId: string) => void
  onRefresh: () => void
  onJumpToMetric: (metricCode: string) => void
}

const CHANGE_BORDER_CLASSES: Readonly<Record<FormulaMetricDiffItemChangeType, string>> = {
  [FormulaMetricDiffItemChangeType.added]: 'border-success-border bg-success-soft',
  [FormulaMetricDiffItemChangeType.removed]: 'border-danger-border bg-danger-soft',
  [FormulaMetricDiffItemChangeType.modified]: 'border-warning-border bg-warning-soft',
  [FormulaMetricDiffItemChangeType.unchanged]: 'border-separator bg-surface-secondary',
}

export function AssessmentFormulaDiffPanel({
  currentVersion,
  formula,
  allVersions,
  selectedBaselineId,
  diff,
  isLoading,
  isFetching,
  errorMessage,
  onSelectBaseline,
  onRefresh,
  onJumpToMetric,
}: AssessmentFormulaDiffPanelProps) {
  const [changeFilter, setChangeFilter] = useState<DiffChangeFilter>('all')
  const inputLabelMap = useMemo(() => buildInputLabelMap(formula.inputs), [formula.inputs])

  const baselineOptions = useMemo<readonly ProSelectOption[]>(() => {
    const candidates = allVersions.filter(
      (ver) =>
        ver.id !== currentVersion.id &&
        ver.formula_definition !== null &&
        ver.formula_definition !== undefined &&
        (ver.status === AssessmentFormulaVersionStatus.published ||
          ver.status === AssessmentFormulaVersionStatus.superseded),
    )
    return [
      { value: '', label: '自动匹配（上月最新已发布版本）' },
      ...candidates.map((ver) => ({
        value: ver.id,
        label: `${ver.effective_month} v${formatNumber(ver.version_no)}（${ver.status === AssessmentFormulaVersionStatus.published ? '已发布' : '已被替代'}）`,
      })),
    ]
  }, [allVersions, currentVersion.id])

  const filteredItems = useMemo(() => {
    if (!diff) {
      return []
    }
    return diff.items.filter((item) => {
      if (changeFilter === 'all') {
        return true
      }
      if (changeFilter === 'changes_only') {
        return item.change_type !== FormulaMetricDiffItemChangeType.unchanged
      }
      return item.change_type === changeFilter
    })
  }, [changeFilter, diff])

  return (
    <div className="flex flex-col gap-3" data-testid="formula-diff-panel">
      <Card className="rounded-lg border border-separator bg-surface p-0">
        <Card.Header className="flex flex-row flex-wrap items-center justify-between gap-3 border-b border-separator px-4 py-3">
          <div className="flex flex-wrap items-center gap-2">
            <GitCompareArrows className="size-4 text-accent" aria-hidden="true" />
            <Card.Title className="text-sm font-semibold text-foreground">与上月已发布版本差异对比</Card.Title>
            {diff?.baseline_version_id && diff.baseline_effective_month ? (
              <ProChip tone="accent" className="font-mono tabular-nums">
                基线：{diff.baseline_effective_month} v{formatNumber(diff.baseline_version_no ?? 1)}
              </ProChip>
            ) : diff ? (
              <ProChip tone="default">首次对比（无历史已发布基线）</ProChip>
            ) : null}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <div className="w-full sm:w-60">
              <ProSelect
                aria-label="选择对比基线版本"
                size="sm"
                value={selectedBaselineId}
                options={baselineOptions}
                onChange={onSelectBaseline}
              />
            </div>
            <Button type="button" size="sm" variant="outline" isPending={isFetching && !isLoading} onPress={onRefresh}>
              <RefreshCw className="size-3.5" aria-hidden="true" />
              重新对比
            </Button>
          </div>
        </Card.Header>

        <Card.Content className="flex flex-col gap-4 p-4">
          {errorMessage ? (
            <div role="alert">
              <Alert status="danger">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>{errorMessage}</Alert.Title>
                </Alert.Content>
                <Button type="button" size="sm" variant="outline" onPress={onRefresh}>
                  重试
                </Button>
              </Alert>
            </div>
          ) : isLoading || !diff ? (
            <div className="py-8 text-center text-sm text-muted" role="status">
              正在计算与上月已发布版本的指标差异…
            </div>
          ) : (
            <>
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                <div className="rounded-lg border border-success-border bg-success-soft px-3.5 py-2.5">
                  <span className="text-xs text-success-soft-foreground">新增指标</span>
                  <p className="mt-1 text-xl font-semibold text-success-soft-foreground tabular-nums">
                    {formatNumber(diff.added_count)}
                  </p>
                </div>
                <div className="rounded-lg border border-warning-border bg-warning-soft px-3.5 py-2.5">
                  <span className="text-xs text-warning-soft-foreground">修改指标</span>
                  <p className="mt-1 text-xl font-semibold text-warning-soft-foreground tabular-nums">
                    {formatNumber(diff.modified_count)}
                  </p>
                </div>
                <div className="rounded-lg border border-danger-border bg-danger-soft px-3.5 py-2.5">
                  <span className="text-xs text-danger-soft-foreground">已取消指标</span>
                  <p className="mt-1 text-xl font-semibold text-danger-soft-foreground tabular-nums">
                    {formatNumber(diff.removed_count)}
                  </p>
                </div>
                <div className="rounded-lg border border-separator bg-surface-secondary px-3.5 py-2.5">
                  <span className="text-xs text-muted">未变更指标</span>
                  <p className="mt-1 text-xl font-semibold text-foreground tabular-nums">
                    {formatNumber(diff.unchanged_count)}
                  </p>
                </div>
              </div>

              {!diff.baseline_version_id ? (
                <Alert status="accent">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>当前方案尚无历史已发布基线版本</Alert.Title>
                    <Alert.Description className="text-xs">
                      本版本包含的全部 {formatNumber(diff.added_count)}{' '}
                      项指标均标记为「新增」。后续月份发布新版本时将自动与本版本进行差异对比。
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : null}

              <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="差异类型筛选">
                <Button
                  type="button"
                  size="sm"
                  variant={changeFilter === 'all' ? 'primary' : 'outline'}
                  onPress={() => {
                    setChangeFilter('all')
                  }}
                >
                  全部（{formatNumber(diff.items.length)}）
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant={changeFilter === 'changes_only' ? 'primary' : 'outline'}
                  onPress={() => {
                    setChangeFilter('changes_only')
                  }}
                >
                  仅看变化（{formatNumber(diff.added_count + diff.modified_count + diff.removed_count)}）
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant={changeFilter === FormulaMetricDiffItemChangeType.added ? 'primary' : 'outline'}
                  onPress={() => {
                    setChangeFilter(FormulaMetricDiffItemChangeType.added)
                  }}
                >
                  新增（{formatNumber(diff.added_count)}）
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant={changeFilter === FormulaMetricDiffItemChangeType.modified ? 'primary' : 'outline'}
                  onPress={() => {
                    setChangeFilter(FormulaMetricDiffItemChangeType.modified)
                  }}
                >
                  已修改（{formatNumber(diff.modified_count)}）
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant={changeFilter === FormulaMetricDiffItemChangeType.removed ? 'primary' : 'outline'}
                  onPress={() => {
                    setChangeFilter(FormulaMetricDiffItemChangeType.removed)
                  }}
                >
                  已取消（{formatNumber(diff.removed_count)}）
                </Button>
              </div>

              {filteredItems.length === 0 ? (
                <div className="rounded-md border border-separator bg-surface-secondary px-4 py-8 text-center text-xs text-muted">
                  当前筛选条件下暂无差异项。
                </div>
              ) : (
                <div className="flex flex-col gap-3">
                  {filteredItems.map((item) => {
                    const meta = FORMULA_DIFF_CHANGE_META[item.change_type]
                    const isRemoved = item.change_type === FormulaMetricDiffItemChangeType.removed
                    const changedFields = item.changed_fields ?? []

                    return (
                      <div
                        key={item.metric_code}
                        data-testid={`diff-item-${item.metric_code}`}
                        className={`flex flex-col gap-2.5 rounded-lg border p-3.5 ${CHANGE_BORDER_CLASSES[item.change_type]}`}
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex flex-wrap items-center gap-2">
                            <ProChip tone={meta.chipColor}>{meta.label}</ProChip>
                            <span
                              className={`text-sm font-semibold text-foreground ${isRemoved ? 'line-through' : ''}`}
                            >
                              {item.metric_name}
                            </span>
                            <span className="font-mono text-xs text-muted">{item.metric_code}</span>
                          </div>

                          {!isRemoved ? (
                            <Button
                              type="button"
                              size="sm"
                              variant="ghost"
                              className="text-link"
                              onPress={() => {
                                onJumpToMetric(item.metric_code)
                              }}
                            >
                              前往逐条确认
                              <ArrowRight className="size-3.5" aria-hidden="true" />
                            </Button>
                          ) : null}
                        </div>

                        {isRemoved ? (
                          <p className="text-xs text-danger-soft-foreground">
                            该指标存在于上月已发布基线版本中，本月考核公式中已取消。
                          </p>
                        ) : null}

                        {item.change_type === FormulaMetricDiffItemChangeType.added ? (
                          <p className="text-xs text-success-soft-foreground">
                            本月考核方案新增指标，请在原文对照工作台中重点核对原文出处与算子步骤后确认。
                          </p>
                        ) : null}

                        {item.change_type === FormulaMetricDiffItemChangeType.modified && changedFields.length > 0 ? (
                          <div className="overflow-x-auto rounded-md border border-separator bg-surface">
                            <table
                              aria-label={`${item.metric_name}字段差异对比表`}
                              className="w-full min-w-[560px] border-separate border-spacing-0 text-left text-xs"
                            >
                              <thead>
                                <tr className="bg-surface-secondary text-muted">
                                  <th className="w-32 border-b border-separator px-3 py-2 font-medium whitespace-nowrap">
                                    变更字段
                                  </th>
                                  <th className="border-b border-separator px-3 py-2 font-medium whitespace-nowrap">
                                    上月基线值
                                  </th>
                                  <th className="border-b border-separator px-3 py-2 font-medium whitespace-nowrap">
                                    本月当前值
                                  </th>
                                </tr>
                              </thead>
                              <tbody>
                                {changedFields.map((change) => (
                                  <tr key={change.field}>
                                    <td className="border-b border-separator px-3 py-2.5 align-top font-medium whitespace-nowrap text-foreground">
                                      {FORMULA_DIFF_FIELD_LABELS[change.field] ?? change.field}
                                    </td>
                                    <td className="border-b border-separator bg-danger-soft px-3 py-2.5 align-top break-words whitespace-pre-line text-danger-soft-foreground">
                                      {formatDiffFieldValue(change.field, change.before, inputLabelMap)}
                                    </td>
                                    <td className="border-b border-separator bg-success-soft px-3 py-2.5 align-top font-medium break-words whitespace-pre-line text-success-soft-foreground">
                                      {formatDiffFieldValue(change.field, change.after, inputLabelMap)}
                                    </td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </div>
                        ) : null}
                      </div>
                    )
                  })}
                </div>
              )}
            </>
          )}
        </Card.Content>
      </Card>
    </div>
  )
}
