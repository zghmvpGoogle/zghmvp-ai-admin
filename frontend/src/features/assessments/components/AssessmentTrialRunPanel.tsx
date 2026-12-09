import { Alert, Button, Card, Chip, Input, TextArea } from '@heroui/react'
import {
  AlertTriangle,
  CheckCircle2,
  ClipboardPaste,
  FileSpreadsheet,
  FlaskConical,
  Play,
  Plus,
  Send,
  ShieldAlert,
  Trash2,
  XCircle,
} from 'lucide-react'
import { useMemo, useRef, useState } from 'react'

import {
  InputColumnType,
  type AssessmentFormulaVersionItem,
  type FormulaDefinition,
  type TrialRunEmployeeComparison,
  type TrialRunFormulaRequest,
  type TrialRunFormulaResponse,
} from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { useTableScrollPing } from '@/components/common/useTableScrollPing'
import {
  buildTrialSampleTemplate,
  createEmptyTrialRow,
  formatTrialDelta,
  getFormulaKeyColumn,
  parsePastedTrialData,
  serializeTrialRowsToRequest,
  type TrialEditableRow,
} from '@/features/assessments/utils/trial-run-helpers'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'

export interface AssessmentTrialRunPanelProps {
  version: AssessmentFormulaVersionItem
  formula: FormulaDefinition
  allMetricsConfirmed: boolean
  unconfirmedCount: number
  canEdit: boolean
  canRequestPublish: boolean
  isRunning: boolean
  latestResult: TrialRunFormulaResponse | null
  onRunTrial: (request: TrialRunFormulaRequest) => Promise<void>
  onJumpToConfirm: () => void
  onOpenPublishModal: () => void
}

type InputMode = 'table' | 'paste'
type ComparisonFilter = 'all' | 'mismatches'

interface FlattenedComparisonRow {
  key: string
  employeeNo: string
  departmentCode: string
  isFirstRowOfEmployee: boolean
  rowSpan: number
  itemKind: 'total' | 'metric'
  itemLabel: string
  itemSubLabel: string
  expectedScore: number | null | undefined
  actualScore: number
  delta: number | null | undefined
  hasExpectation: boolean
  passed: boolean
}

function flattenComparisons(
  comparisons: readonly TrialRunEmployeeComparison[],
  filter: ComparisonFilter,
): FlattenedComparisonRow[] {
  const rows: FlattenedComparisonRow[] = []

  for (const emp of comparisons) {
    const empItems: Omit<FlattenedComparisonRow, 'isFirstRowOfEmployee' | 'rowSpan'>[] = [
      {
        key: `${emp.employee_no}::__total__`,
        employeeNo: emp.employee_no,
        departmentCode: emp.department_code,
        itemKind: 'total',
        itemLabel: '综合总分',
        itemSubLabel: 'total_score',
        expectedScore: emp.expected_total_score,
        actualScore: emp.actual_total_score,
        delta: emp.total_delta,
        hasExpectation: emp.expected_total_score !== null && emp.expected_total_score !== undefined,
        passed: emp.total_passed,
      },
      ...emp.metrics.map((metric) => ({
        key: `${emp.employee_no}::${metric.metric_code}`,
        employeeNo: emp.employee_no,
        departmentCode: emp.department_code,
        itemKind: 'metric' as const,
        itemLabel: metric.metric_name,
        itemSubLabel: metric.metric_code,
        expectedScore: metric.expected_final_score,
        actualScore: metric.actual_final_score,
        delta: metric.delta,
        hasExpectation: metric.expected_final_score !== null && metric.expected_final_score !== undefined,
        passed: metric.passed,
      })),
    ]

    const filteredItems =
      filter === 'mismatches' ? empItems.filter((item) => item.hasExpectation && !item.passed) : empItems

    filteredItems.forEach((item, idx) => {
      rows.push({
        ...item,
        isFirstRowOfEmployee: idx === 0,
        rowSpan: filteredItems.length,
      })
    })
  }

  return rows
}

function readPersistedTrialSummary(summary: AssessmentFormulaVersionItem['trial_summary']): {
  ranAt: string | null
  sampleCount: number | null
  expectationCount: number | null
  tolerance: number | null
  trialPassed: boolean
  allExpectationsPassed: boolean
} | null {
  if (!summary || typeof summary !== 'object') {
    return null
  }
  const obj = summary as Record<string, unknown>
  return {
    ranAt: typeof obj.ran_at === 'string' ? obj.ran_at : null,
    sampleCount: typeof obj.sample_count === 'number' ? obj.sample_count : null,
    expectationCount: typeof obj.expectation_count === 'number' ? obj.expectation_count : null,
    tolerance: typeof obj.tolerance === 'number' ? obj.tolerance : null,
    trialPassed: obj.trial_passed === true,
    allExpectationsPassed: obj.all_expectations_passed === true,
  }
}

export function AssessmentTrialRunPanel({
  version,
  formula,
  allMetricsConfirmed,
  unconfirmedCount,
  canEdit,
  canRequestPublish,
  isRunning,
  latestResult,
  onRunTrial,
  onJumpToConfirm,
  onOpenPublishModal,
}: AssessmentTrialRunPanelProps) {
  const sampleTemplate = useMemo(() => buildTrialSampleTemplate(formula), [formula])
  const keyColumn = useMemo(() => getFormulaKeyColumn(formula), [formula])

  const [inputMode, setInputMode] = useState<InputMode>('table')
  const [rows, setRows] = useState<TrialEditableRow[]>(() => sampleTemplate.rows)
  const [pasteText, setPasteText] = useState<string>('')
  const [pasteFeedback, setPasteFeedback] = useState<{ status: 'success' | 'danger'; messages: string[] } | null>(null)
  const [validationErrors, setValidationErrors] = useState<string[]>([])
  const [comparisonFilter, setComparisonFilter] = useState<ComparisonFilter>('all')
  const sampleTableScrollRef = useRef<HTMLDivElement | null>(null)
  const { pingLeft: samplePingLeft, pingRight: samplePingRight } = useTableScrollPing(sampleTableScrollRef, rows.length)

  const persistedSummary = useMemo(() => readPersistedTrialSummary(version.trial_summary), [version.trial_summary])

  const mismatchCount = useMemo(() => {
    if (!latestResult) {
      return 0
    }
    let count = 0
    for (const emp of latestResult.comparisons) {
      if (emp.expected_total_score !== null && emp.expected_total_score !== undefined && !emp.total_passed) {
        count += 1
      }
      for (const m of emp.metrics) {
        if (m.expected_final_score !== null && m.expected_final_score !== undefined && !m.passed) {
          count += 1
        }
      }
    }
    return count
  }, [latestResult])

  const flattenedRows = useMemo(
    () => (latestResult ? flattenComparisons(latestResult.comparisons, comparisonFilter) : []),
    [comparisonFilter, latestResult],
  )

  const canExecuteTrial = canEdit && allMetricsConfirmed && !isRunning

  const handleUpdateInputCell = (rowId: string, columnName: string, value: string) => {
    setRows((prev) =>
      prev.map((row) =>
        row.id === rowId
          ? {
              ...row,
              inputs: {
                ...row.inputs,
                [columnName]: value,
              },
            }
          : row,
      ),
    )
    setValidationErrors([])
  }

  const handleUpdateExpectedTotal = (rowId: string, value: string) => {
    setRows((prev) => prev.map((row) => (row.id === rowId ? { ...row, expectedTotalScore: value } : row)))
    setValidationErrors([])
  }

  const handleUpdateExpectedMetric = (rowId: string, metricCode: string, value: string) => {
    setRows((prev) =>
      prev.map((row) =>
        row.id === rowId
          ? {
              ...row,
              expectedMetrics: {
                ...row.expectedMetrics,
                [metricCode]: value,
              },
            }
          : row,
      ),
    )
    setValidationErrors([])
  }

  const handleAddRow = () => {
    setRows((prev) => [...prev, createEmptyTrialRow(formula)])
    setValidationErrors([])
  }

  const handleRemoveRow = (rowId: string) => {
    setRows((prev) => prev.filter((row) => row.id !== rowId))
    setValidationErrors([])
  }

  const handleLoadTemplateRows = () => {
    const fresh = buildTrialSampleTemplate(formula)
    setRows(fresh.rows)
    setValidationErrors([])
    setPasteFeedback(null)
  }

  const handleParsePaste = () => {
    const parsed = parsePastedTrialData(pasteText, formula)
    if (!parsed.ok) {
      setPasteFeedback({ status: 'danger', messages: parsed.errors })
      return
    }
    setRows(parsed.rows)
    setValidationErrors([])
    setPasteFeedback({
      status: 'success',
      messages: [
        `已解析 ${formatNumber(parsed.rows.length)} 条样本员工数据（识别格式：${parsed.detectedFormat.toUpperCase()}），已载入下方表格。`,
      ],
    })
    setInputMode('table')
  }

  const handleExecuteTrial = async () => {
    setValidationErrors([])
    const serialized = serializeTrialRowsToRequest(rows, formula, version.row_version)
    if (!serialized.ok) {
      setValidationErrors(serialized.errors)
      return
    }
    await onRunTrial(serialized.request)
  }

  const totalEmpCount = latestResult?.comparisons.length ?? 0
  const passedEmpCount = latestResult ? latestResult.comparisons.filter((c) => c.passed).length : 0

  return (
    <div className="flex flex-col gap-3" data-testid="formula-trial-run-panel">
      {/* 前置条件门禁提示 */}
      {!allMetricsConfirmed ? (
        <Alert status="warning" data-testid="trial-unconfirmed-blocker">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>尚有 {formatNumber(unconfirmedCount)} 项指标未完成逐条确认，暂不可执行试算</Alert.Title>
            <Alert.Description className="text-xs">
              请先在「原文对照与逐条确认」页签中逐条核对并确认全部指标，再使用标准答案样本验证公式计算结果。
            </Alert.Description>
          </Alert.Content>
          <Button type="button" size="sm" variant="outline" onPress={onJumpToConfirm}>
            返回逐条确认
          </Button>
        </Alert>
      ) : null}

      {/* 试算总体状态概览卡 */}
      <Card className="rounded-lg border border-separator bg-surface p-4" data-testid="trial-overall-status">
        <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
          <div className="flex min-w-0 flex-1 flex-col gap-1.5">
            <div className="flex flex-wrap items-center gap-2">
              <FlaskConical className="size-4 text-accent" aria-hidden="true" />
              <span className="text-sm font-semibold text-foreground">标准答案试算状态</span>
              {latestResult ? (
                latestResult.trial_passed ? (
                  <Chip color="success" size="sm" variant="primary" className="rounded-sm">
                    <CheckCircle2 className="size-3.5" aria-hidden="true" />
                    <Chip.Label>试算通过</Chip.Label>
                  </Chip>
                ) : (
                  <Chip color="danger" size="sm" variant="primary" className="rounded-sm">
                    <XCircle className="size-3.5" aria-hidden="true" />
                    <Chip.Label>存在不一致项</Chip.Label>
                  </Chip>
                )
              ) : version.trial_passed ? (
                <Chip color="success" size="sm" variant="primary" className="rounded-sm">
                  <CheckCircle2 className="size-3.5" aria-hidden="true" />
                  <Chip.Label>试算通过</Chip.Label>
                </Chip>
              ) : (
                <ProChip tone="warning">待执行标准答案试算</ProChip>
              )}

              {latestResult ? (
                <ProChip tone="default" className="tabular-nums">
                  通过员工 {formatNumber(passedEmpCount)} / {formatNumber(totalEmpCount)}
                </ProChip>
              ) : null}

              {latestResult ? (
                <ProChip tone="default" className="tabular-nums">
                  允许容差 ±{formatNumber(latestResult.tolerance, { maximumFractionDigits: 6 })}
                </ProChip>
              ) : persistedSummary?.tolerance !== null && persistedSummary?.tolerance !== undefined ? (
                <ProChip tone="default" className="tabular-nums">
                  上次容差 ±{formatNumber(persistedSummary.tolerance, { maximumFractionDigits: 6 })}
                </ProChip>
              ) : null}
            </div>

            <p className="text-xs leading-relaxed text-muted">
              {latestResult
                ? latestResult.trial_passed
                  ? '全部样本员工的期望总分与逐指标得分均在容差范围内完全一致，已解锁双人高危发布审批。'
                  : `本次试算发现 ${formatNumber(mismatchCount)} 处得分不一致项（详见下方逐员工逐指标对比表），请核对公式算子或修正样本期望值后重新试算。`
                : version.trial_passed
                  ? `当前版本已通过标准答案试算${persistedSummary?.ranAt ? `（最近试算时间：${formatDateTime(persistedSummary.ranAt)}）` : ''}，已满足发起发布审批条件。`
                  : '录入或粘贴已知标准答案的样本员工输入数据及期望得分，系统将通过纯计算引擎核验逐员工逐指标计算结果。'}
            </p>
          </div>

          <div className="flex shrink-0 flex-wrap items-center gap-2">
            {version.trial_passed && allMetricsConfirmed && canRequestPublish ? (
              <Button type="button" size="sm" variant="primary" onPress={onOpenPublishModal}>
                <Send className="size-3.5" aria-hidden="true" />
                发起发布审批
              </Button>
            ) : null}
          </div>
        </div>
      </Card>

      {/* 样本录入 / 批量粘贴导入卡片 */}
      <Card className="rounded-lg border border-separator bg-surface p-0">
        <Card.Header className="flex flex-row flex-wrap items-center justify-between gap-2 border-b border-separator px-4 py-3">
          <div className="flex flex-wrap items-center gap-2">
            <Card.Title className="text-sm font-semibold text-foreground">标准答案样本数据录入</Card.Title>
            <ProChip tone="default" className="tabular-nums">
              已录入 {formatNumber(rows.length)} 条样本
            </ProChip>
            <ProChip tone="default" className="tabular-nums">
              {formatNumber(formula.inputs.length)} 个输入列 · {formatNumber(formula.metrics.length)} 项指标
            </ProChip>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <div
              role="group"
              aria-label="样本录入方式"
              className="inline-flex items-center rounded-md border border-border bg-surface-secondary p-0.5"
            >
              <Button
                type="button"
                size="sm"
                variant={inputMode === 'table' ? 'primary' : 'ghost'}
                className="h-7 px-2.5 text-xs"
                onPress={() => {
                  setInputMode('table')
                }}
              >
                <FileSpreadsheet className="size-3.5" aria-hidden="true" />
                表格录入
              </Button>
              <Button
                type="button"
                size="sm"
                variant={inputMode === 'paste' ? 'primary' : 'ghost'}
                className="h-7 px-2.5 text-xs"
                onPress={() => {
                  setInputMode('paste')
                }}
              >
                <ClipboardPaste className="size-3.5" aria-hidden="true" />
                批量粘贴导入
              </Button>
            </div>
          </div>
        </Card.Header>

        <Card.Content className="flex flex-col gap-3 p-4">
          {pasteFeedback ? (
            <div role={pasteFeedback.status === 'danger' ? 'alert' : 'status'}>
              <Alert status={pasteFeedback.status}>
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>
                    {pasteFeedback.status === 'danger' ? '粘贴数据格式校验未通过' : '样本数据已导入'}
                  </Alert.Title>
                  <Alert.Description className="text-xs">
                    <ul className="list-inside list-disc space-y-0.5">
                      {pasteFeedback.messages.map((msg) => (
                        <li key={msg}>{msg}</li>
                      ))}
                    </ul>
                  </Alert.Description>
                </Alert.Content>
              </Alert>
            </div>
          ) : null}

          {validationErrors.length > 0 ? (
            <div role="alert" data-testid="trial-validation-errors">
              <Alert status="danger">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>样本数据校验未通过（共 {formatNumber(validationErrors.length)} 项）</Alert.Title>
                  <Alert.Description className="text-xs">
                    <ul className="list-inside list-disc space-y-0.5">
                      {validationErrors.map((err) => (
                        <li key={err}>{err}</li>
                      ))}
                    </ul>
                  </Alert.Description>
                </Alert.Content>
              </Alert>
            </div>
          ) : null}

          {inputMode === 'paste' ? (
            <div className="flex flex-col gap-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="text-xs leading-relaxed text-muted">
                  支持直接粘贴 Excel 复制的制表符（TSV）、CSV 或 JSON（支持{' '}
                  <code className="font-mono text-foreground">{'{ sample_rows, expectations }'}</code>{' '}
                  或扁平数组）。表头支持列英文名与中文名，期望分列使用{' '}
                  <code className="font-mono text-foreground">expected_total_score</code>（或「期望总分」）及{' '}
                  <code className="font-mono text-foreground">expected_&lt;指标编码&gt;</code>。
                </p>
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    isDisabled={!canEdit}
                    onPress={() => {
                      setPasteText(sampleTemplate.tsvText)
                      setPasteFeedback(null)
                    }}
                  >
                    填入 TSV 示例
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    isDisabled={!canEdit}
                    onPress={() => {
                      setPasteText(sampleTemplate.jsonText)
                      setPasteFeedback(null)
                    }}
                  >
                    填入 JSON 示例
                  </Button>
                </div>
              </div>

              <TextArea
                aria-label="粘贴样本与期望结果数据"
                rows={7}
                value={pasteText}
                disabled={!canEdit}
                placeholder={sampleTemplate.tsvText}
                className="font-mono text-xs"
                onChange={(event) => {
                  setPasteText(event.target.value)
                  setPasteFeedback(null)
                }}
              />

              <div className="flex flex-wrap items-center justify-end gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  isDisabled={!canEdit || !pasteText.trim()}
                  onPress={() => {
                    setPasteText('')
                    setPasteFeedback(null)
                  }}
                >
                  清空粘贴区
                </Button>
                <Button type="button" size="sm" variant="primary" isDisabled={!canEdit} onPress={handleParsePaste}>
                  解析并载入表格
                </Button>
              </div>
            </div>
          ) : (
            <div className="flex flex-col gap-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="text-xs text-muted">
                  每条样本须填写员工工号（<code className="font-mono text-foreground">{keyColumn}</code>
                  ）、公式必填输入列，以及至少一项期望总分或指标期望得分。
                </p>
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    isDisabled={!canEdit}
                    onPress={handleLoadTemplateRows}
                  >
                    填入示例样本
                  </Button>
                  <Button type="button" size="sm" variant="outline" isDisabled={!canEdit} onPress={handleAddRow}>
                    <Plus className="size-3.5" aria-hidden="true" />
                    新增样本行
                  </Button>
                </div>
              </div>

              <div
                ref={sampleTableScrollRef}
                data-table-scroll="true"
                data-ping-left={samplePingLeft ? 'true' : 'false'}
                data-ping-right={samplePingRight ? 'true' : 'false'}
                className="overflow-x-auto rounded-md border border-separator"
              >
                <table
                  aria-label="标准答案样本录入表"
                  className="w-full min-w-[760px] border-separate border-spacing-0 text-left text-xs"
                >
                  <thead>
                    <tr className="bg-surface-secondary text-foreground">
                      <th className="border-b border-separator px-3 py-2.5 font-semibold whitespace-nowrap">#</th>
                      {formula.inputs.map((spec) => (
                        <th
                          key={spec.column_name}
                          className="border-b border-separator px-3 py-2.5 font-semibold whitespace-nowrap"
                        >
                          <div className="flex flex-col gap-0.5">
                            <span>
                              {spec.label}
                              {spec.required !== false ? <span className="ml-0.5 text-danger">*</span> : null}
                            </span>
                            <span className="font-mono text-[11px] font-normal text-muted">{spec.column_name}</span>
                          </div>
                        </th>
                      ))}
                      <th className="border-b border-separator bg-accent-soft px-3 py-2.5 font-semibold whitespace-nowrap text-accent-soft-foreground">
                        <div className="flex flex-col gap-0.5">
                          <span>期望总分</span>
                          <span className="font-mono text-[11px] font-normal">expected_total</span>
                        </div>
                      </th>
                      {formula.metrics.map((metric) => (
                        <th
                          key={metric.code}
                          className="border-b border-separator bg-accent-soft px-3 py-2.5 font-semibold whitespace-nowrap text-accent-soft-foreground"
                        >
                          <div className="flex flex-col gap-0.5">
                            <span>期望·{metric.name}</span>
                            <span className="font-mono text-[11px] font-normal">{metric.code}</span>
                          </div>
                        </th>
                      ))}
                      <th
                        data-sticky-edge="right"
                        className="sticky right-0 z-20 border-b border-separator bg-surface-secondary px-3 py-2.5 text-right font-semibold whitespace-nowrap"
                      >
                        操作
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {rows.length === 0 ? (
                      <tr>
                        <td
                          colSpan={formula.inputs.length + formula.metrics.length + 3}
                          className="px-4 py-8 text-center text-xs text-muted"
                        >
                          当前暂无样本行，请点击「新增样本行」「填入示例样本」或切换至「批量粘贴导入」。
                        </td>
                      </tr>
                    ) : (
                      rows.map((row, rowIndex) => (
                        <tr key={row.id} className="group/tr transition-colors hover:bg-surface-secondary">
                          <td className="border-b border-separator px-3 py-2 font-mono text-muted tabular-nums">
                            {formatNumber(rowIndex + 1)}
                          </td>
                          {formula.inputs.map((spec) => (
                            <td key={spec.column_name} className="border-b border-separator px-2 py-1.5">
                              <Input
                                aria-label={`第 ${String(rowIndex + 1)} 行 ${spec.label}`}
                                type="text"
                                inputMode={
                                  spec.data_type === InputColumnType.int
                                    ? 'numeric'
                                    : spec.data_type === InputColumnType.float
                                      ? 'decimal'
                                      : 'text'
                                }
                                value={row.inputs[spec.column_name] ?? ''}
                                disabled={!canEdit}
                                className="h-8 min-w-[100px] text-xs tabular-nums"
                                onChange={(event) => {
                                  handleUpdateInputCell(row.id, spec.column_name, event.target.value)
                                }}
                              />
                            </td>
                          ))}
                          <td className="border-b border-separator px-2 py-1.5">
                            <Input
                              aria-label={`第 ${String(rowIndex + 1)} 行 期望总分`}
                              type="text"
                              inputMode="decimal"
                              placeholder="选填"
                              value={row.expectedTotalScore}
                              disabled={!canEdit}
                              className="h-8 min-w-[92px] text-xs tabular-nums"
                              onChange={(event) => {
                                handleUpdateExpectedTotal(row.id, event.target.value)
                              }}
                            />
                          </td>
                          {formula.metrics.map((metric) => (
                            <td key={metric.code} className="border-b border-separator px-2 py-1.5">
                              <Input
                                aria-label={`第 ${String(rowIndex + 1)} 行 期望 ${metric.name}`}
                                type="text"
                                inputMode="decimal"
                                placeholder="选填"
                                value={row.expectedMetrics[metric.code] ?? ''}
                                disabled={!canEdit}
                                className="h-8 min-w-[92px] text-xs tabular-nums"
                                onChange={(event) => {
                                  handleUpdateExpectedMetric(row.id, metric.code, event.target.value)
                                }}
                              />
                            </td>
                          ))}
                          <td
                            data-sticky-edge="right"
                            className="sticky right-0 z-10 border-b border-separator bg-surface px-3 py-1.5 text-right whitespace-nowrap group-hover/tr:bg-surface-secondary"
                          >
                            <Button
                              type="button"
                              size="sm"
                              variant="ghost"
                              isIconOnly
                              aria-label={`删除第 ${String(rowIndex + 1)} 行样本`}
                              isDisabled={!canEdit || rows.length <= 1}
                              className="text-danger"
                              onPress={() => {
                                handleRemoveRow(row.id)
                              }}
                            >
                              <Trash2 className="size-3.5" aria-hidden="true" />
                            </Button>
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>

              <div className="flex flex-wrap items-center justify-between gap-3 border-t border-separator pt-3">
                <div className="flex items-center gap-1.5 text-xs text-muted">
                  {!canEdit ? (
                    <>
                      <ShieldAlert className="size-3.5 shrink-0 text-warning-soft-foreground" aria-hidden="true" />
                      <span>当前版本为只读状态或缺少公式编辑权限，不可执行试算。</span>
                    </>
                  ) : !allMetricsConfirmed ? (
                    <>
                      <ShieldAlert className="size-3.5 shrink-0 text-warning-soft-foreground" aria-hidden="true" />
                      <span>
                        需先完成全部 {formatNumber(formula.metrics.length)} 项指标的逐条确认后才可执行标准答案试算。
                      </span>
                    </>
                  ) : (
                    <span>点击执行后将通过纯 Polars 计算引擎比对逐员工逐指标得分（含容差校验）。</span>
                  )}
                </div>

                <Button
                  type="button"
                  size="sm"
                  variant="primary"
                  isDisabled={!canExecuteTrial}
                  isPending={isRunning}
                  onPress={() => {
                    void handleExecuteTrial()
                  }}
                >
                  <Play className="size-3.5" aria-hidden="true" />
                  执行标准答案试算
                </Button>
              </div>
            </div>
          )}
        </Card.Content>
      </Card>

      {/* 逐员工逐指标试算对比结果 */}
      {latestResult ? (
        <Card className="rounded-lg border border-separator bg-surface p-0">
          <Card.Header className="flex flex-row flex-wrap items-center justify-between gap-2 border-b border-separator px-4 py-3">
            <div className="flex flex-wrap items-center gap-2">
              <Card.Title className="text-sm font-semibold text-foreground">逐员工逐指标试算对比明细</Card.Title>
              <ProChip tone={latestResult.all_expectations_passed ? 'success' : 'danger'} className="tabular-nums">
                {latestResult.all_expectations_passed
                  ? `全部 ${formatNumber(totalEmpCount)} 名员工通过`
                  : `发现 ${formatNumber(mismatchCount)} 处不一致`}
              </ProChip>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <div
                role="group"
                aria-label="试算结果筛选"
                className="inline-flex items-center rounded-md border border-border bg-surface-secondary p-0.5"
              >
                <Button
                  type="button"
                  size="sm"
                  variant={comparisonFilter === 'all' ? 'primary' : 'ghost'}
                  className="h-7 px-2.5 text-xs"
                  onPress={() => {
                    setComparisonFilter('all')
                  }}
                >
                  全部对比
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant={comparisonFilter === 'mismatches' ? 'primary' : 'ghost'}
                  className="h-7 px-2.5 text-xs tabular-nums"
                  onPress={() => {
                    setComparisonFilter('mismatches')
                  }}
                >
                  仅看不一致（{formatNumber(mismatchCount)}）
                </Button>
              </div>
            </div>
          </Card.Header>

          <Card.Content className="p-0">
            {flattenedRows.length === 0 ? (
              <div className="px-4 py-8 text-center text-xs text-muted">
                {comparisonFilter === 'mismatches' ? '本次试算无不一致项，全部断言均已通过。' : '暂无试算对比结果。'}
              </div>
            ) : (
              <div className="overflow-x-auto">
                <table
                  aria-label="逐员工逐指标试算对比表"
                  data-testid="trial-comparison-table"
                  className="w-full min-w-[780px] border-separate border-spacing-0 text-left text-xs"
                >
                  <thead>
                    <tr className="bg-surface-secondary text-foreground">
                      <th className="border-b border-separator px-4 py-2.5 font-semibold whitespace-nowrap">
                        员工工号
                      </th>
                      <th className="border-b border-separator px-4 py-2.5 font-semibold whitespace-nowrap">
                        部门编码
                      </th>
                      <th className="border-b border-separator px-4 py-2.5 font-semibold whitespace-nowrap">
                        对比项（总分 / 指标）
                      </th>
                      <th className="border-b border-separator px-4 py-2.5 text-right font-semibold whitespace-nowrap">
                        期望值
                      </th>
                      <th className="border-b border-separator px-4 py-2.5 text-right font-semibold whitespace-nowrap">
                        实际计算值
                      </th>
                      <th className="border-b border-separator px-4 py-2.5 text-right font-semibold whitespace-nowrap">
                        差值（实际 − 期望）
                      </th>
                      <th className="border-b border-separator px-4 py-2.5 text-right font-semibold whitespace-nowrap">
                        比对结果
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {flattenedRows.map((item) => {
                      const isMismatch = item.hasExpectation && !item.passed
                      const rowClassName = isMismatch
                        ? 'bg-danger-soft text-foreground'
                        : item.itemKind === 'total'
                          ? 'bg-surface-secondary text-foreground'
                          : 'bg-surface text-foreground'
                      return (
                        <tr key={item.key} data-mismatch={isMismatch ? 'true' : 'false'} className={rowClassName}>
                          <td className="border-b border-separator px-4 py-2.5 font-mono font-medium whitespace-nowrap tabular-nums">
                            {item.employeeNo}
                          </td>
                          <td className="border-b border-separator px-4 py-2.5 font-mono whitespace-nowrap text-muted">
                            {item.departmentCode || EMPTY_DISPLAY}
                          </td>
                          <td className="border-b border-separator px-4 py-2.5 whitespace-nowrap">
                            <div className="flex items-center gap-2">
                              <span
                                className={
                                  item.itemKind === 'total' ? 'font-semibold text-foreground' : 'text-foreground'
                                }
                              >
                                {item.itemLabel}
                              </span>
                              <span className="font-mono text-[11px] text-muted">{item.itemSubLabel}</span>
                            </div>
                          </td>
                          <td className="border-b border-separator px-4 py-2.5 text-right font-mono whitespace-nowrap tabular-nums">
                            {item.hasExpectation
                              ? formatNumber(item.expectedScore, { maximumFractionDigits: 4 })
                              : EMPTY_DISPLAY}
                          </td>
                          <td className="border-b border-separator px-4 py-2.5 text-right font-mono font-medium whitespace-nowrap tabular-nums">
                            {formatNumber(item.actualScore, { maximumFractionDigits: 4 })}
                          </td>
                          <td
                            className={`border-b border-separator px-4 py-2.5 text-right font-mono whitespace-nowrap tabular-nums ${
                              isMismatch ? 'font-semibold text-danger-soft-foreground' : 'text-muted'
                            }`}
                          >
                            {item.hasExpectation ? formatTrialDelta(item.delta) : EMPTY_DISPLAY}
                          </td>
                          <td className="border-b border-separator px-4 py-2.5 text-right whitespace-nowrap">
                            {!item.hasExpectation ? (
                              <ProChip tone="default">未设期望</ProChip>
                            ) : isMismatch ? (
                              <Chip color="danger" size="sm" variant="primary" className="rounded-sm">
                                <AlertTriangle className="size-3" aria-hidden="true" />
                                <Chip.Label>不一致</Chip.Label>
                              </Chip>
                            ) : (
                              <Chip color="success" size="sm" variant="soft" className="rounded-sm">
                                <CheckCircle2 className="size-3" aria-hidden="true" />
                                <Chip.Label>一致</Chip.Label>
                              </Chip>
                            )}
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </Card.Content>
        </Card>
      ) : null}
    </div>
  )
}
