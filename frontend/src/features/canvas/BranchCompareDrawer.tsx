/**
 * 双分支并排对比弹窗（P2-05 / #340，ADR 0024 Q23/Q45）。
 *
 * 遵循 DESIGN.md 第 6.4 节居中弹窗规范：支持在画布中任选两个已计算节点端口，
 * 并排对比列结构差异、行数差异、同名数值度量差值（Δ 与变化率%）以及前若干行样本。
 * 隐私红线：受小样本抑制或仅结构端口绝不暴露原始业务行或伪造聚合数值。
 */

import { Alert, Button, Chip, Modal } from '@heroui/react'
import { ArrowLeftRight, GitCompareArrows, Minus, ShieldAlert, TrendingDown, TrendingUp } from 'lucide-react'
import { useMemo, useState } from 'react'

import type { DatasetItem, Plan, Scalar } from '@/api/generated/model'
import { ProSelect } from '@/components/common/ProSelect'
import { EMPTY_DISPLAY, formatNumber, formatPercent } from '@/lib/format'
import { computeBranchAttribution } from './branchAttribution'
import { formatRunParametersSummary, type PortResult, type PortRunSnapshot } from './model'
import { formatDataType, type Catalogue } from './schema'

export interface BranchCompareOption {
  key: string
  nodeId: string
  port: string
  label: string
  result: PortResult
  runSnapshot?: Pick<PortRunSnapshot, 'runId' | 'parameters' | 'parametersSignature' | 'candidate'>
}

export function isBranchRunParameterMismatch(
  left?: Pick<BranchCompareOption, 'runSnapshot'>,
  right?: Pick<BranchCompareOption, 'runSnapshot'>,
): boolean {
  const leftSig = left?.runSnapshot?.parametersSignature
  const rightSig = right?.runSnapshot?.parametersSignature
  if (leftSig === undefined && rightSig === undefined) return false
  return leftSig !== rightSig
}

export interface ColumnDiffItem {
  name: string
  leftType: string
  rightType: string
  typeChanged: boolean
}

export interface MeasureDiffRow {
  column: string
  leftSum: number | null
  rightSum: number | null
  deltaSum: number | null
  deltaSumPct: number | null
  leftAvg: number | null
  rightAvg: number | null
  deltaAvg: number | null
  deltaAvgPct: number | null
  leftCount: number
  rightCount: number
}

export interface BranchComparisonReport {
  leftRowCount: number | null
  rightRowCount: number | null
  rowCountDelta: number | null
  rowCountDeltaPct: number | null
  leftVisibleRows: number
  rightVisibleRows: number
  leftTruncated: boolean
  rightTruncated: boolean
  leftProtected: boolean
  rightProtected: boolean
  leftSchemaOnly: boolean
  rightSchemaOnly: boolean
  commonColumns: ColumnDiffItem[]
  onlyLeftColumns: Array<{ name: string; type: string }>
  onlyRightColumns: Array<{ name: string; type: string }>
  measureDiffs: MeasureDiffRow[]
}

const SAMPLE_LIMIT = 8

function isProtectedPort(result: PortResult): boolean {
  return Boolean(result.suppressed || result.protected_display)
}

function formatCellValue(value: Scalar | null | undefined): string {
  if (value === null || value === undefined) return EMPTY_DISPLAY
  if (typeof value === 'number') return formatNumber(value, { maximumFractionDigits: 4 })
  if (typeof value === 'boolean') return value ? '是' : '否'
  return value
}

function formatDeltaSigned(delta: number | null, maxDigits = 2): string {
  if (delta === null || !Number.isFinite(delta)) return EMPTY_DISPLAY
  if (delta === 0) return '0'
  const sign = delta > 0 ? '+' : '-'
  return `${sign}${formatNumber(Math.abs(delta), { maximumFractionDigits: maxDigits })}`
}

function formatDeltaPercentSigned(ratio: number | null): string {
  if (ratio === null || !Number.isFinite(ratio)) return EMPTY_DISPLAY
  if (ratio === 0) return '0%'
  const sign = ratio > 0 ? '+' : '-'
  return `${sign}${formatPercent(Math.abs(ratio), { maximumFractionDigits: 2 })}`
}

function isNumericDtype(dtype?: string): boolean {
  if (!dtype) return false
  return /^(?:u?int(?:8|16|32|64|128)?|integer|bigint|smallint|float(?:32|64)?|double|real|numeric|decimal|number)/i.test(
    dtype.trim(),
  )
}

function extractNumericSeries(result: PortResult, column: string): number[] {
  const nums: number[] = []
  for (const row of result.rows) {
    const val = row[column]
    if (typeof val === 'number' && Number.isFinite(val)) {
      nums.push(val)
    }
  }
  return nums
}

/** 计算两个已计算端口的列结构差异、行数差异及同名数值度量差值。 */
export function computeBranchComparison(left: PortResult, right: PortResult): BranchComparisonReport {
  const leftProtected = isProtectedPort(left)
  const rightProtected = isProtectedPort(right)
  const leftSchemaOnly = left.schema_only
  const rightSchemaOnly = right.schema_only

  const leftRowCount = leftProtected || leftSchemaOnly ? null : (left.row_count ?? left.rows.length)
  const rightRowCount = rightProtected || rightSchemaOnly ? null : (right.row_count ?? right.rows.length)
  const rowCountDelta = leftRowCount !== null && rightRowCount !== null ? rightRowCount - leftRowCount : null
  const rowCountDeltaPct =
    rowCountDelta !== null && leftRowCount !== null && leftRowCount !== 0
      ? rowCountDelta / Math.abs(leftRowCount)
      : null

  const leftKeys = Object.keys(left.columns)
  const rightKeys = Object.keys(right.columns)
  const rightKeySet = new Set(rightKeys)
  const leftKeySet = new Set(leftKeys)

  const commonColumns: ColumnDiffItem[] = []
  const onlyLeftColumns: Array<{ name: string; type: string }> = []
  const onlyRightColumns: Array<{ name: string; type: string }> = []

  for (const name of leftKeys) {
    const leftType = left.columns[name] ?? ''
    if (rightKeySet.has(name)) {
      const rightType = right.columns[name] ?? ''
      commonColumns.push({
        name,
        leftType,
        rightType,
        typeChanged: leftType !== rightType,
      })
    } else {
      onlyLeftColumns.push({ name, type: leftType })
    }
  }
  for (const name of rightKeys) {
    if (!leftKeySet.has(name)) {
      onlyRightColumns.push({ name, type: right.columns[name] ?? '' })
    }
  }

  const measureDiffs: MeasureDiffRow[] = []
  if (!leftProtected && !rightProtected && !leftSchemaOnly && !rightSchemaOnly) {
    for (const col of commonColumns) {
      const leftNums = extractNumericSeries(left, col.name)
      const rightNums = extractNumericSeries(right, col.name)
      const isMeasure =
        leftNums.length > 0 || rightNums.length > 0 || isNumericDtype(col.leftType) || isNumericDtype(col.rightType)
      if (!isMeasure) continue
      const leftSum = leftNums.length > 0 ? leftNums.reduce((acc, v) => acc + v, 0) : null
      const rightSum = rightNums.length > 0 ? rightNums.reduce((acc, v) => acc + v, 0) : null
      const deltaSum = leftSum !== null && rightSum !== null ? rightSum - leftSum : null
      const deltaSumPct = deltaSum !== null && leftSum !== null && leftSum !== 0 ? deltaSum / Math.abs(leftSum) : null
      const leftAvg = leftSum !== null && leftNums.length > 0 ? leftSum / leftNums.length : null
      const rightAvg = rightSum !== null && rightNums.length > 0 ? rightSum / rightNums.length : null
      const deltaAvg = leftAvg !== null && rightAvg !== null ? rightAvg - leftAvg : null
      const deltaAvgPct = deltaAvg !== null && leftAvg !== null && leftAvg !== 0 ? deltaAvg / Math.abs(leftAvg) : null
      measureDiffs.push({
        column: col.name,
        leftSum,
        rightSum,
        deltaSum,
        deltaSumPct,
        leftAvg,
        rightAvg,
        deltaAvg,
        deltaAvgPct,
        leftCount: leftNums.length,
        rightCount: rightNums.length,
      })
    }
  }

  return {
    leftRowCount,
    rightRowCount,
    rowCountDelta,
    rowCountDeltaPct,
    leftVisibleRows: leftProtected || leftSchemaOnly ? 0 : left.rows.length,
    rightVisibleRows: rightProtected || rightSchemaOnly ? 0 : right.rows.length,
    leftTruncated: left.truncated || (left.row_count != null && left.row_count > left.rows.length),
    rightTruncated: right.truncated || (right.row_count != null && right.row_count > right.rows.length),
    leftProtected,
    rightProtected,
    leftSchemaOnly,
    rightSchemaOnly,
    commonColumns,
    onlyLeftColumns,
    onlyRightColumns,
    measureDiffs,
  }
}

function DeltaBadge({ delta, pct }: { delta: number | null; pct: number | null }) {
  if (delta === null) {
    return <span className="text-muted tabular-nums">{EMPTY_DISPLAY}</span>
  }
  const toneClass =
    delta > 0 ? 'text-success-soft-foreground' : delta < 0 ? 'text-danger-soft-foreground' : 'text-muted'
  return (
    <span className={`inline-flex items-center gap-1 font-medium tabular-nums ${toneClass}`}>
      {delta > 0 ? (
        <TrendingUp className="size-3.5 shrink-0" aria-hidden="true" />
      ) : delta < 0 ? (
        <TrendingDown className="size-3.5 shrink-0" aria-hidden="true" />
      ) : (
        <Minus className="size-3.5 shrink-0" aria-hidden="true" />
      )}
      <span>{formatDeltaSigned(delta)}</span>
      {pct !== null && <span className="text-xs opacity-90">({formatDeltaPercentSigned(pct)})</span>}
    </span>
  )
}

function SamplePreviewTable({ option, isProtected }: { option: BranchCompareOption; isProtected: boolean }) {
  const columns = Object.keys(option.result.columns)
  const sampleRows = option.result.rows.slice(0, SAMPLE_LIMIT)
  return (
    <div className="flex min-w-0 flex-col gap-2 rounded-lg border border-separator bg-surface p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="truncate text-xs font-semibold text-foreground" title={option.label}>
          {option.label}
        </span>
        <span className="text-[11px] text-muted tabular-nums">
          {isProtected
            ? '受保护结果'
            : option.result.schema_only
              ? '仅列结构'
              : `前 ${formatNumber(sampleRows.length)} 行 / 返回 ${formatNumber(option.result.rows.length)} 行`}
        </span>
      </div>
      {isProtected ? (
        <div className="flex items-center gap-2 rounded-md bg-warning-soft px-3 py-2 text-xs text-warning-soft-foreground">
          <ShieldAlert className="size-4 shrink-0" aria-hidden="true" />
          <span>该分支触发隐私保护或小样本抑制，隐藏样本明细行。</span>
        </div>
      ) : option.result.schema_only ? (
        <p className="py-4 text-center text-xs text-muted">仅包含列结构，暂无样本数据行。</p>
      ) : sampleRows.length === 0 ? (
        <p className="py-4 text-center text-xs text-muted">暂无数据行。</p>
      ) : (
        <div className="max-h-60 overflow-auto rounded-md border border-separator">
          <table className="w-full border-separate border-spacing-0 text-left text-xs">
            <thead>
              <tr className="bg-surface-secondary text-foreground">
                {columns.map((col) => (
                  <th
                    key={col}
                    className="sticky top-0 border-b border-separator bg-surface-secondary px-2.5 py-1.5 font-semibold whitespace-nowrap"
                  >
                    {col}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {sampleRows.map((row, idx) => (
                <tr key={String(idx)} className="hover:bg-surface-secondary">
                  {columns.map((col) => (
                    <td
                      key={col}
                      className="border-b border-separator px-2.5 py-1.5 whitespace-nowrap text-foreground tabular-nums"
                    >
                      {formatCellValue(row[col])}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}

export interface BranchCompareDrawerProps {
  isOpen: boolean
  onClose: () => void
  options: readonly BranchCompareOption[]
  initialLeftKey?: string
  initialRightKey?: string
  /** 可选：传入当前画布定义与元数据，自动比对上游配置并生成差异归因说明。 */
  plan?: Plan
  specs?: Catalogue
  datasets?: readonly DatasetItem[]
}

export function BranchCompareDrawer(props: BranchCompareDrawerProps) {
  if (!props.isOpen) return null
  const mountKey = `${props.initialLeftKey ?? ''}:${props.initialRightKey ?? ''}:${String(props.options.length)}`
  return <BranchCompareContent key={mountKey} {...props} />
}

function BranchCompareContent({
  onClose,
  options,
  initialLeftKey,
  initialRightKey,
  plan,
  specs,
  datasets,
}: BranchCompareDrawerProps) {
  const [leftKey, setLeftKey] = useState<string>(() => {
    if (initialLeftKey && options.some((o) => o.key === initialLeftKey)) return initialLeftKey
    return options[0]?.key ?? ''
  })
  const [rightKey, setRightKey] = useState<string>(() => {
    if (initialRightKey && options.some((o) => o.key === initialRightKey) && initialRightKey !== leftKey) {
      return initialRightKey
    }
    return options.find((o) => o.key !== (initialLeftKey ?? options[0]?.key))?.key ?? options[1]?.key ?? ''
  })

  const leftOption = useMemo(() => options.find((o) => o.key === leftKey), [options, leftKey])
  const rightOption = useMemo(() => options.find((o) => o.key === rightKey), [options, rightKey])
  const parameterMismatch = useMemo(
    () => isBranchRunParameterMismatch(leftOption, rightOption),
    [leftOption, rightOption],
  )

  const report = useMemo(() => {
    if (!leftOption || !rightOption || parameterMismatch) return null
    return computeBranchComparison(leftOption.result, rightOption.result)
  }, [leftOption, rightOption, parameterMismatch])

  const attribution = useMemo(() => {
    if (!plan || !leftOption || !rightOption || parameterMismatch) return null
    return computeBranchAttribution({
      plan,
      leftNodeId: leftOption.nodeId,
      leftPort: leftOption.port,
      rightNodeId: rightOption.nodeId,
      rightPort: rightOption.port,
      report,
      specs,
      datasets,
    })
  }, [plan, leftOption, rightOption, parameterMismatch, report, specs, datasets])

  const selectOptions = useMemo(
    () =>
      options.map((opt) => {
        const hasParams = opt.runSnapshot && Object.keys(opt.runSnapshot.parameters).length > 0
        return {
          value: opt.key,
          label: hasParams ? `${opt.label}（${formatRunParametersSummary(opt.runSnapshot?.parameters)}）` : opt.label,
        }
      }),
    [options],
  )

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog
          // React Flow 约定类名（isInputDOMNode），防止底层画布拦截弹窗内键盘事件
          // eslint-disable-next-line better-tailwindcss/no-unknown-classes
          className="nokey flex max-h-[min(85dvh,840px)] w-full max-w-[880px] flex-col overflow-hidden rounded-lg"
        >
          <Modal.CloseTrigger />
          <Modal.Header className="shrink-0">
            <div className="flex items-center gap-2.5">
              <GitCompareArrows className="size-5 shrink-0 text-accent" aria-hidden="true" />
              <div className="min-w-0">
                <Modal.Heading>双分支并排对比</Modal.Heading>
                <p className="mt-0.5 text-xs text-muted">
                  选择画布中任意两个已计算结果端口，并排核对列结构、行数、同名数值度量差值与样本明细。
                </p>
              </div>
            </div>
          </Modal.Header>

          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-sm">
            {options.length < 2 ? (
              <Alert status="warning" data-testid="branch-compare-insufficient">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>暂无足够的已计算结果端口</Alert.Title>
                  <Alert.Description>
                    请先运行画布或分别预览至少两个节点端口后，再打开双分支并排对比。当前已计算端口数：
                    {formatNumber(options.length)}。
                  </Alert.Description>
                </Alert.Content>
              </Alert>
            ) : (
              <div className="grid min-w-0 gap-4">
                {/* 分支选择器 */}
                <section
                  aria-label="选择对比分支"
                  className="grid grid-cols-1 items-end gap-2 rounded-lg border border-separator bg-surface-secondary p-3 sm:grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)]"
                >
                  <ProSelect
                    label="基准分支（A）"
                    value={leftKey}
                    options={selectOptions}
                    onChange={setLeftKey}
                    data-testid="branch-compare-left-select"
                  />
                  <Button
                    size="sm"
                    variant="outline"
                    isIconOnly
                    aria-label="交换对比分支 A 与 B"
                    onPress={() => {
                      setLeftKey(rightKey)
                      setRightKey(leftKey)
                    }}
                  >
                    <ArrowLeftRight className="size-4" aria-hidden="true" />
                  </Button>
                  <ProSelect
                    label="对比分支（B）"
                    value={rightKey}
                    options={selectOptions}
                    onChange={setRightKey}
                    data-testid="branch-compare-right-select"
                  />
                </section>

                {leftOption && rightOption && parameterMismatch && (
                  <Alert status="warning" data-testid="branch-compare-param-mismatch">
                    <Alert.Indicator />
                    <Alert.Content>
                      <Alert.Title>所选分支运行参数不一致，已拦截跨参数对比</Alert.Title>
                      <Alert.Description>
                        <div className="grid gap-1 text-xs">
                          <span>
                            基准分支（A）「{leftOption.label}」：
                            {formatRunParametersSummary(leftOption.runSnapshot?.parameters)}
                          </span>
                          <span>
                            对比分支（B）「{rightOption.label}」：
                            {formatRunParametersSummary(rightOption.runSnapshot?.parameters)}
                          </span>
                          <span>请使用相同的运行参数重新运行画布或分别预览两个分支后，再执行并排对比。</span>
                        </div>
                      </Alert.Description>
                    </Alert.Content>
                  </Alert>
                )}

                {leftOption && rightOption && report && (
                  <>
                    {(report.leftTruncated || report.rightTruncated) && (
                      <Alert status="warning">
                        <Alert.Indicator />
                        <Alert.Content>
                          <Alert.Title>存在截断样本</Alert.Title>
                          <Alert.Description>
                            至少一个分支的返回行已截断，下方同名数值度量的合计与均值仅基于本次返回样本行计算，不可直接作为全量结论。
                          </Alert.Description>
                        </Alert.Content>
                      </Alert>
                    )}

                    {/* 0. 分支口径差异归因（严格区分已证实的结构/配置差异与待验证可能成因） */}
                    {attribution && (
                      <section
                        aria-label="分支口径差异归因"
                        data-testid="branch-attribution-panel"
                        className="grid gap-3 rounded-lg border border-separator bg-surface p-3.5 text-xs"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <h3 className="font-semibold text-foreground">口径差异归因分析</h3>
                          <div className="flex flex-wrap items-center gap-1.5">
                            <Chip size="sm" variant="soft" color={attribution.sharedSources ? 'success' : 'warning'}>
                              {attribution.sharedSources ? '共享同一上游数据源' : '上游数据源不同'}
                            </Chip>
                            <Chip size="sm" variant="soft" color="accent">
                              已证实配置差异 {formatNumber(attribution.confirmedDiffs.length)} 项
                            </Chip>
                          </div>
                        </div>

                        {/* 已证实的结构与配置差异 */}
                        <div className="grid gap-1.5" data-testid="branch-attribution-confirmed">
                          <div className="font-medium text-foreground">已证实的结构与配置差异（确定性核对）</div>
                          {attribution.confirmedDiffs.length === 0 ? (
                            <p className="rounded-md bg-surface-secondary px-2.5 py-2 text-muted">
                              未发现上游节点结构或配置差异（两条分支路径与参数配置一致）。
                            </p>
                          ) : (
                            <ul className="grid gap-1.5">
                              {attribution.confirmedDiffs.map((diff) => (
                                <li
                                  key={diff.id}
                                  className="grid gap-1 rounded-md border border-separator bg-surface-secondary/50 p-2.5"
                                >
                                  <div className="flex flex-wrap items-center gap-1.5">
                                    <Chip size="sm" variant="soft" color="accent">
                                      已证实配置差异
                                    </Chip>
                                    <span className="font-semibold text-foreground">{diff.title}</span>
                                  </div>
                                  <div className="grid grid-cols-1 gap-1 text-[11px] sm:grid-cols-2">
                                    <div className="rounded bg-surface px-2 py-1">
                                      <span className="text-muted">基准 A：</span>
                                      <span className="text-foreground">{diff.leftSummary}</span>
                                    </div>
                                    <div className="rounded bg-surface px-2 py-1">
                                      <span className="text-muted">对比 B：</span>
                                      <span className="text-foreground">{diff.rightSummary}</span>
                                    </div>
                                  </div>
                                  <p className="text-[11px] text-muted">{diff.detail}</p>
                                </li>
                              ))}
                            </ul>
                          )}
                        </div>

                        {/* 待验证的可能成因（明确非已证实因果） */}
                        {attribution.unverifiedHypotheses.length > 0 && (
                          <div className="grid gap-1.5" data-testid="branch-attribution-hypotheses">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span className="font-medium text-foreground">待验证的可能成因</span>
                              <Chip size="sm" variant="soft" color="warning">
                                非已证实因果 · 需结合明细核查
                              </Chip>
                            </div>
                            <ul className="grid gap-1.5">
                              {attribution.unverifiedHypotheses.map((hyp) => (
                                <li
                                  key={hyp.id}
                                  className="grid gap-0.5 rounded-md border border-warning-border/60 bg-warning-soft/40 p-2.5"
                                >
                                  <span className="font-medium text-foreground">{hyp.title}</span>
                                  <p className="text-[11px] text-muted">{hyp.explanation}</p>
                                </li>
                              ))}
                            </ul>
                          </div>
                        )}

                        {attribution.caveats.length > 0 && (
                          <div
                            className="grid gap-1 rounded-md border border-separator bg-surface-secondary/70 px-2.5 py-2 text-[11px] text-muted"
                            data-testid="branch-attribution-caveats"
                          >
                            {attribution.caveats.map((note, idx) => (
                              <p key={String(idx)}>注：{note}</p>
                            ))}
                          </div>
                        )}
                      </section>
                    )}

                    {/* 1. 行数与列结构总览 */}
                    <section aria-label="行数与列结构差异" className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                      <div className="rounded-lg border border-separator bg-surface p-3">
                        <div className="text-xs text-muted">基准分支（A）行数</div>
                        <div
                          className="mt-1 text-lg font-semibold text-foreground tabular-nums"
                          data-testid="branch-left-row-count"
                        >
                          {report.leftRowCount !== null ? `${formatNumber(report.leftRowCount)} 行` : EMPTY_DISPLAY}
                        </div>
                        <div className="mt-0.5 text-[11px] text-muted tabular-nums">
                          {formatNumber(Object.keys(leftOption.result.columns).length)} 列
                        </div>
                      </div>
                      <div className="rounded-lg border border-separator bg-surface p-3">
                        <div className="text-xs text-muted">对比分支（B）行数</div>
                        <div
                          className="mt-1 text-lg font-semibold text-foreground tabular-nums"
                          data-testid="branch-right-row-count"
                        >
                          {report.rightRowCount !== null ? `${formatNumber(report.rightRowCount)} 行` : EMPTY_DISPLAY}
                        </div>
                        <div className="mt-0.5 text-[11px] text-muted tabular-nums">
                          {formatNumber(Object.keys(rightOption.result.columns).length)} 列
                        </div>
                      </div>
                      <div className="rounded-lg border border-separator bg-surface p-3">
                        <div className="text-xs text-muted">行数差值（B - A）</div>
                        <div className="mt-1 text-lg" data-testid="branch-row-delta">
                          <DeltaBadge delta={report.rowCountDelta} pct={report.rowCountDeltaPct} />
                        </div>
                        <div className="mt-0.5 text-[11px] text-muted tabular-nums">
                          共有 {formatNumber(report.commonColumns.length)} 列 · A 独有{' '}
                          {formatNumber(report.onlyLeftColumns.length)} 列 · B 独有{' '}
                          {formatNumber(report.onlyRightColumns.length)} 列
                        </div>
                      </div>
                    </section>

                    {/* 2. 列结构差异明细 */}
                    <section
                      aria-label="列结构差异"
                      data-testid="branch-column-diff"
                      className="grid gap-2 rounded-lg border border-separator bg-surface p-3"
                    >
                      <h3 className="text-xs font-semibold text-foreground">列结构差异</h3>
                      <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                        <div className="rounded-md bg-surface-secondary p-2.5 text-xs">
                          <div className="mb-1.5 font-medium text-muted">
                            共有列（{formatNumber(report.commonColumns.length)}）
                          </div>
                          {report.commonColumns.length === 0 ? (
                            <p className="text-muted">无共有列</p>
                          ) : (
                            <div className="flex flex-wrap gap-1">
                              {report.commonColumns.map((col) => (
                                <Chip
                                  key={col.name}
                                  size="sm"
                                  variant="soft"
                                  color={col.typeChanged ? 'warning' : 'default'}
                                >
                                  {col.name}
                                  {col.typeChanged
                                    ? ` (${formatDataType(col.leftType) || col.leftType} → ${formatDataType(col.rightType) || col.rightType})`
                                    : ''}
                                </Chip>
                              ))}
                            </div>
                          )}
                        </div>
                        <div className="rounded-md bg-surface-secondary p-2.5 text-xs">
                          <div className="mb-1.5 font-medium text-muted">
                            仅基准分支 A 包含（{formatNumber(report.onlyLeftColumns.length)}）
                          </div>
                          {report.onlyLeftColumns.length === 0 ? (
                            <p className="text-muted">无独有列</p>
                          ) : (
                            <div className="flex flex-wrap gap-1">
                              {report.onlyLeftColumns.map((col) => (
                                <Chip key={col.name} size="sm" variant="soft" color="accent">
                                  {col.name} · {formatDataType(col.type) || col.type}
                                </Chip>
                              ))}
                            </div>
                          )}
                        </div>
                        <div className="rounded-md bg-surface-secondary p-2.5 text-xs">
                          <div className="mb-1.5 font-medium text-muted">
                            仅对比分支 B 包含（{formatNumber(report.onlyRightColumns.length)}）
                          </div>
                          {report.onlyRightColumns.length === 0 ? (
                            <p className="text-muted">无独有列</p>
                          ) : (
                            <div className="flex flex-wrap gap-1">
                              {report.onlyRightColumns.map((col) => (
                                <Chip key={col.name} size="sm" variant="soft" color="success">
                                  {col.name} · {formatDataType(col.type) || col.type}
                                </Chip>
                              ))}
                            </div>
                          )}
                        </div>
                      </div>
                    </section>

                    {/* 3. 同名数值度量差值表 */}
                    <section
                      aria-label="同名数值度量对比"
                      data-testid="branch-measure-diff"
                      className="grid gap-2 rounded-lg border border-separator bg-surface p-3"
                    >
                      <h3 className="text-xs font-semibold text-foreground">
                        同名数值度量差值（共 {formatNumber(report.measureDiffs.length)} 项）
                      </h3>
                      {report.measureDiffs.length === 0 ? (
                        <p className="text-xs text-muted">两个分支暂无可比对的同名可见数值度量列。</p>
                      ) : (
                        <div className="overflow-x-auto rounded-md border border-separator">
                          <table className="w-full border-separate border-spacing-0 text-left text-xs">
                            <thead>
                              <tr className="bg-surface-secondary text-foreground">
                                <th className="border-b border-separator px-2.5 py-2 font-semibold whitespace-nowrap">
                                  数值列
                                </th>
                                <th className="border-b border-separator px-2.5 py-2 text-right font-semibold whitespace-nowrap">
                                  A 合计
                                </th>
                                <th className="border-b border-separator px-2.5 py-2 text-right font-semibold whitespace-nowrap">
                                  B 合计
                                </th>
                                <th className="border-b border-separator px-2.5 py-2 text-right font-semibold whitespace-nowrap">
                                  合计差值 Δ (%)
                                </th>
                                <th className="border-b border-separator px-2.5 py-2 text-right font-semibold whitespace-nowrap">
                                  A 均值
                                </th>
                                <th className="border-b border-separator px-2.5 py-2 text-right font-semibold whitespace-nowrap">
                                  B 均值
                                </th>
                                <th className="border-b border-separator px-2.5 py-2 text-right font-semibold whitespace-nowrap">
                                  均值差值 Δ (%)
                                </th>
                              </tr>
                            </thead>
                            <tbody>
                              {report.measureDiffs.map((row) => (
                                <tr key={row.column} className="hover:bg-surface-secondary">
                                  <td className="border-b border-separator px-2.5 py-2 font-mono font-medium whitespace-nowrap text-foreground">
                                    {row.column}
                                  </td>
                                  <td className="border-b border-separator px-2.5 py-2 text-right whitespace-nowrap text-foreground tabular-nums">
                                    {formatNumber(row.leftSum, { maximumFractionDigits: 2 })}
                                  </td>
                                  <td className="border-b border-separator px-2.5 py-2 text-right whitespace-nowrap text-foreground tabular-nums">
                                    {formatNumber(row.rightSum, { maximumFractionDigits: 2 })}
                                  </td>
                                  <td className="border-b border-separator px-2.5 py-2 text-right whitespace-nowrap">
                                    <DeltaBadge delta={row.deltaSum} pct={row.deltaSumPct} />
                                  </td>
                                  <td className="border-b border-separator px-2.5 py-2 text-right whitespace-nowrap text-muted tabular-nums">
                                    {formatNumber(row.leftAvg, { maximumFractionDigits: 2 })}
                                  </td>
                                  <td className="border-b border-separator px-2.5 py-2 text-right whitespace-nowrap text-muted tabular-nums">
                                    {formatNumber(row.rightAvg, { maximumFractionDigits: 2 })}
                                  </td>
                                  <td className="border-b border-separator px-2.5 py-2 text-right whitespace-nowrap">
                                    <DeltaBadge delta={row.deltaAvg} pct={row.deltaAvgPct} />
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      )}
                    </section>

                    {/* 4. 前若干行样本并排预览 */}
                    <section aria-label="前若干行样本并排预览" className="grid grid-cols-1 gap-3 lg:grid-cols-2">
                      <SamplePreviewTable option={leftOption} isProtected={report.leftProtected} />
                      <SamplePreviewTable option={rightOption} isProtected={report.rightProtected} />
                    </section>
                  </>
                )}
              </div>
            )}
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button variant="ghost" onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
