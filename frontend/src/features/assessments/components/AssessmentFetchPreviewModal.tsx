import { Alert, Button, CloseButton, Label, Modal } from '@heroui/react'
import { Database, Play, Table2 } from 'lucide-react'
import { useCallback, useMemo, useState } from 'react'

import type { PreviewAssessmentFetchResponse } from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { getCurrentShanghaiMonthString, ProMonthPicker } from '@/components/common/ProDateTimePicker'
import { ProSelect } from '@/components/common/ProSelect'
import {
  ASSESSMENT_FETCH_MONTH_PARAMETER,
  ASSESSMENT_FETCH_PREVIEW_DEFAULT_LIMIT,
  ASSESSMENT_FETCH_PREVIEW_DEFAULT_TIMEOUT_SECONDS,
  ASSESSMENT_FETCH_PREVIEW_LIMIT_OPTIONS,
} from '@/features/assessments/constants'
import { usePreviewAssessmentSchemeFetch } from '@/features/assessments/hooks'
import {
  resolveFetchPreviewError,
  type ResolvedFetchPreviewError,
} from '@/features/assessments/utils/assessment-helpers'
import { EMPTY_DISPLAY, formatNumber } from '@/lib/format'

export interface AssessmentFetchPreviewModalProps {
  isOpen: boolean
  schemeId: string
  schemeName: string
  defaultMonth?: string | null
  canOverrideDraft: boolean
  isDraftDirty: boolean
  draftDataSourceId: string
  draftFetchSql: string
  onClose: () => void
}

function isNumericValue(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value)
}

function formatPreviewCellValue(value: unknown): string {
  if (value === null || value === undefined || value === '') {
    return EMPTY_DISPLAY
  }
  if (typeof value === 'string') {
    return value
  }
  if (typeof value === 'number') {
    return Number.isFinite(value) ? formatNumber(value, { maximumFractionDigits: 4 }) : EMPTY_DISPLAY
  }
  if (typeof value === 'boolean') {
    return value ? '是' : '否'
  }
  if (typeof value === 'object') {
    try {
      return JSON.stringify(value)
    } catch {
      return EMPTY_DISPLAY
    }
  }
  return EMPTY_DISPLAY
}

export function AssessmentFetchPreviewModal({
  isOpen,
  schemeId,
  schemeName,
  defaultMonth,
  canOverrideDraft,
  isDraftDirty,
  draftDataSourceId,
  draftFetchSql,
  onClose,
}: AssessmentFetchPreviewModalProps) {
  const initialMonth = useMemo(
    () =>
      defaultMonth && /^\d{4}-(0[1-9]|1[0-2])$/.test(defaultMonth) ? defaultMonth : getCurrentShanghaiMonthString(),
    [defaultMonth],
  )
  const [effectiveMonth, setEffectiveMonth] = useState<string>(initialMonth)
  const [limitValue, setLimitValue] = useState<string>(String(ASSESSMENT_FETCH_PREVIEW_DEFAULT_LIMIT))
  const [result, setResult] = useState<PreviewAssessmentFetchResponse | null>(null)
  const [previewError, setPreviewError] = useState<ResolvedFetchPreviewError | null>(null)

  const previewMutation = usePreviewAssessmentSchemeFetch()

  const shouldSendDraftOverride = canOverrideDraft && isDraftDirty

  const handleClose = () => {
    setPreviewError(null)
    onClose()
  }

  const handleRunPreview = useCallback(async () => {
    setPreviewError(null)
    const parsedLimit = Number.parseInt(limitValue, 10)
    const safeLimit =
      Number.isFinite(parsedLimit) && parsedLimit >= 1 ? parsedLimit : ASSESSMENT_FETCH_PREVIEW_DEFAULT_LIMIT
    try {
      const res = await previewMutation.mutateAsync({
        schemeId,
        data: {
          effective_month: effectiveMonth,
          limit: safeLimit,
          timeout_seconds: ASSESSMENT_FETCH_PREVIEW_DEFAULT_TIMEOUT_SECONDS,
          ...(shouldSendDraftOverride
            ? {
                data_source_id: draftDataSourceId || null,
                fetch_sql: draftFetchSql,
              }
            : {}),
        },
      })
      if (res.status === 200) {
        setResult(res.data)
      }
    } catch (error) {
      setResult(null)
      const resolved = resolveFetchPreviewError(error)
      if (resolved) {
        setPreviewError(resolved)
      }
    }
  }, [draftDataSourceId, draftFetchSql, effectiveMonth, limitValue, previewMutation, schemeId, shouldSendDraftOverride])

  const requiredSet = useMemo(() => new Set(result?.required_columns ?? []), [result?.required_columns])

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open && !previewMutation.isPending) {
          handleClose()
        }
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[880px] flex-col overflow-hidden rounded-lg">
          <Modal.CloseTrigger />
          <Modal.Header className="shrink-0">
            <div className="flex min-w-0 flex-col gap-1 pr-8">
              <div className="flex flex-wrap items-center gap-2">
                <Modal.Heading className="text-base font-semibold text-foreground">取数预览</Modal.Heading>
                <ProChip tone="default">{schemeName}</ProChip>
                {shouldSendDraftOverride ? <ProChip tone="warning">预览未保存草稿</ProChip> : null}
              </div>
              <p className="text-xs leading-relaxed text-muted">
                按所选月份绑定 <code className="font-mono text-foreground">{ASSESSMENT_FETCH_MONTH_PARAMETER}</code>{' '}
                只读执行取数 SQL，自动限制返回行数与超时并核验员工工号列及已发布公式必填输入列。
              </p>
            </div>
          </Modal.Header>

          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
            <div className="flex flex-col gap-3">
              <div className="flex flex-wrap items-end gap-3 rounded-lg border border-separator bg-surface-secondary p-3">
                <div className="flex flex-col gap-1">
                  <Label htmlFor="fetch-preview-month" className="text-xs font-medium text-foreground">
                    考核月份（YYYY-MM）
                  </Label>
                  <ProMonthPicker
                    id="fetch-preview-month"
                    value={effectiveMonth}
                    onChange={setEffectiveMonth}
                    disabled={previewMutation.isPending}
                    aria-label="选择预览考核月份"
                    data-testid="fetch-preview-month-picker"
                  />
                </div>

                <div className="flex min-w-[140px] flex-col gap-1">
                  <Label htmlFor="fetch-preview-limit" className="text-xs font-medium text-foreground">
                    预览行数上限
                  </Label>
                  <ProSelect
                    id="fetch-preview-limit"
                    aria-label="选择预览行数上限"
                    value={limitValue}
                    onChange={setLimitValue}
                    options={ASSESSMENT_FETCH_PREVIEW_LIMIT_OPTIONS}
                    disabled={previewMutation.isPending}
                  />
                </div>

                <div className="flex items-center gap-2">
                  <Button
                    type="button"
                    size="sm"
                    variant="primary"
                    isPending={previewMutation.isPending}
                    onPress={() => {
                      void handleRunPreview()
                    }}
                  >
                    <Play className="size-3.5" aria-hidden="true" />
                    执行预览
                  </Button>
                </div>

                <div className="ml-auto hidden items-center gap-1.5 text-xs text-muted sm:flex">
                  <span>参数绑定：</span>
                  <code className="rounded-sm border border-separator bg-surface px-1.5 py-0.5 font-mono text-foreground tabular-nums">
                    {ASSESSMENT_FETCH_MONTH_PARAMETER} = &apos;{effectiveMonth}&apos;
                  </code>
                </div>
              </div>

              {previewError !== null ? (
                <div role="alert" className="flex flex-col gap-2">
                  <Alert status="danger">
                    <Alert.Indicator />
                    <Alert.Content>
                      <Alert.Title>{previewError.title}</Alert.Title>
                      <Alert.Description>{previewError.description}</Alert.Description>
                    </Alert.Content>
                    <CloseButton
                      aria-label="关闭取数预览错误提示"
                      onPress={() => {
                        setPreviewError(null)
                      }}
                    />
                  </Alert>

                  {previewError.kind === 'missing_columns' && previewError.missingColumns.length > 0 ? (
                    <div className="flex flex-col gap-2 rounded-lg border border-danger-border bg-danger-soft p-3 text-xs">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-medium text-danger-soft-foreground">缺失列清单：</span>
                        {previewError.missingColumns.map((col) => (
                          <ProChip key={col} tone="danger" className="font-mono">
                            {col}
                            {previewError.keyColumn === col ? '（工号列）' : ''}
                          </ProChip>
                        ))}
                      </div>
                      {previewError.returnedColumns.length > 0 ? (
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="font-medium text-muted">SQL 实际返回列：</span>
                          {previewError.returnedColumns.map((col) => (
                            <ProChip key={col} tone="default" className="font-mono">
                              {col}
                            </ProChip>
                          ))}
                        </div>
                      ) : null}
                    </div>
                  ) : null}
                </div>
              ) : null}

              {previewMutation.isPending ? (
                <div
                  role="status"
                  className="flex flex-col items-center justify-center gap-2 rounded-lg border border-separator bg-surface py-12 text-sm text-muted"
                >
                  正在按月份 {effectiveMonth} 连接只读业务库执行取数预览…
                </div>
              ) : null}

              {!previewMutation.isPending && result === null && previewError === null ? (
                <div className="flex flex-col items-center justify-center gap-2 rounded-lg border border-separator bg-surface py-12 text-center">
                  <span
                    aria-hidden="true"
                    className="flex size-10 items-center justify-center rounded-md border border-separator bg-surface-secondary text-muted"
                  >
                    <Database className="size-5" />
                  </span>
                  <p className="text-sm font-medium text-foreground">选择月份后点击「执行预览」</p>
                  <p className="max-w-md text-xs leading-relaxed text-muted">
                    系统将在零外网只读沙箱中执行取数
                    SQL，展示列清单与前若干行数据，并提前检查是否缺少工号列或已发布公式的必填输入列。
                  </p>
                </div>
              ) : null}

              {!previewMutation.isPending && result !== null ? (
                <div className="flex flex-col gap-3">
                  <div
                    role="status"
                    className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-separator bg-surface px-3 py-2.5 text-xs"
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <ProChip tone="success">必填列校验通过</ProChip>
                      <span className="text-foreground tabular-nums">
                        返回 <strong>{formatNumber(result.returned_row_count)}</strong> 行
                      </span>
                      <span className="text-muted">·</span>
                      <span className="text-foreground tabular-nums">
                        共 <strong>{formatNumber(result.columns.length)}</strong> 列
                      </span>
                      <span className="text-muted">·</span>
                      <span className="text-muted tabular-nums">耗时 {formatNumber(result.elapsed_ms)} ms</span>
                      {result.truncated ? (
                        <ProChip tone="warning" className="tabular-nums">
                          仅展示前 {formatNumber(result.limit)} 行（结果已截断）
                        </ProChip>
                      ) : null}
                    </div>

                    {result.checked_formula_effective_month && result.checked_formula_version_no ? (
                      <ProChip tone="accent" className="tabular-nums">
                        核验公式：{result.checked_formula_effective_month} v
                        {formatNumber(result.checked_formula_version_no)}
                      </ProChip>
                    ) : (
                      <ProChip tone="default">按默认工号列 {result.key_column} 核验</ProChip>
                    )}
                  </div>

                  <div className="flex flex-col gap-1.5 rounded-lg border border-separator bg-surface p-3">
                    <div className="flex items-center gap-1.5 text-xs font-medium text-foreground">
                      <Table2 className="size-3.5 text-muted" aria-hidden="true" />
                      <span>返回列清单</span>
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      {result.columns.map((col) => {
                        const isKey = col.name === result.key_column
                        const isRequired = requiredSet.has(col.name)
                        return (
                          <ProChip
                            key={col.name}
                            tone={isKey ? 'accent' : isRequired ? 'success' : 'default'}
                            className="font-mono"
                          >
                            {col.name}
                            <span className="ml-1 font-sans text-[11px] opacity-80">{col.data_type}</span>
                          </ProChip>
                        )
                      })}
                    </div>
                  </div>

                  <div className="overflow-hidden rounded-lg border border-separator bg-surface">
                    {result.rows.length === 0 ? (
                      <div className="flex flex-col items-center justify-center gap-1.5 py-10 text-center">
                        <p className="text-sm font-medium text-foreground">
                          月份 {result.effective_month} 未查询到数据行
                        </p>
                        <p className="text-xs text-muted">
                          列结构与必填列校验均已通过；如预期该月有数据，请核对业务库数据或 WHERE 条件中的月份口径。
                        </p>
                      </div>
                    ) : (
                      <div className="overflow-x-auto">
                        <table className="w-full border-separate border-spacing-0 text-left text-[13px]">
                          <thead>
                            <tr className="bg-surface-secondary">
                              <th className="h-10 border-r border-b border-separator px-3 font-semibold whitespace-nowrap text-muted tabular-nums">
                                #
                              </th>
                              {result.columns.map((col) => (
                                <th
                                  key={col.name}
                                  className="h-10 border-r border-b border-separator px-3 font-mono font-semibold whitespace-nowrap text-foreground last:border-r-0"
                                >
                                  {col.name}
                                </th>
                              ))}
                            </tr>
                          </thead>
                          <tbody>
                            {result.rows.map((row, rowIdx) => (
                              <tr
                                key={`preview-row-${String(rowIdx)}`}
                                className="transition-colors hover:bg-surface-secondary motion-reduce:transition-none"
                              >
                                <td className="h-11 border-r border-b border-separator px-3 text-xs whitespace-nowrap text-muted tabular-nums">
                                  {formatNumber(rowIdx + 1)}
                                </td>
                                {result.columns.map((col) => {
                                  const rawVal = row[col.name]
                                  const formatted = formatPreviewCellValue(rawVal)
                                  const numeric = isNumericValue(rawVal)
                                  return (
                                    <td
                                      key={col.name}
                                      title={formatted}
                                      className={`h-11 max-w-[260px] truncate border-r border-b border-separator px-3 whitespace-nowrap text-foreground last:border-r-0 ${
                                        numeric ? 'text-right tabular-nums' : ''
                                      }`}
                                    >
                                      {formatted}
                                    </td>
                                  )
                                })}
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}
                  </div>
                </div>
              ) : null}
            </div>
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button
              type="button"
              size="sm"
              variant="outline"
              isDisabled={previewMutation.isPending}
              onPress={handleClose}
            >
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
