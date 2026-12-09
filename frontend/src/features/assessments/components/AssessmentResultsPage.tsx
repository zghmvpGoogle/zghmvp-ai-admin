import { Alert, Button, Input } from '@heroui/react'
import { Award, Download, History, RotateCcw } from 'lucide-react'
import { type ReactNode, useCallback, useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  FieldPolicyLevel,
  ListAssessmentResultsSortBy,
  ListAssessmentResultsSortOrder,
  type AssessmentResultBatchOption,
  type AssessmentResultDetail,
  type AssessmentResultItem,
} from '@/api/generated/model'
import { Sparkline } from '@/components/charts/Sparkline'
import { hasPermission } from '@/components/common/Can'
import { ExportDialog } from '@/components/common/ExportDialog'
import { ProChip, ProRowActions, type ProRowActionItem } from '@/components/common/ProChip'
import { ProMonthPicker } from '@/components/common/ProDateTimePicker'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { QueryFilter, type QueryFilterItem } from '@/components/common/QueryFilter'
import { AiFilter } from '@/features/ai/components/AiFilter'
import { AssessmentResultDrillDownModal } from '@/features/assessments/components/AssessmentResultDrillDownModal'
import {
  ASSESSMENT_DEFAULT_PAGE,
  ASSESSMENT_PAGE_SIZE_OPTIONS,
  ASSESSMENT_PERMISSIONS,
} from '@/features/assessments/constants'
import {
  useAssessmentResultOptionsQuery,
  useAssessmentResultsListQuery,
  useCreateAssessmentResultExport,
  useDownloadAssessmentResultExportFileMutation,
  usePollAssessmentResultExportMutation,
} from '@/features/assessments/hooks'
import { resolveRunPageError } from '@/features/assessments/utils/run-helpers'
import {
  parseProTableResultSortValue,
  toListAssessmentResultsApiParams,
  toProTableResultSortValue,
  type AssessmentResultsSearchParams,
} from '@/features/assessments/utils/search-params'
import { EMPTY_DISPLAY, formatDateTimeMinute, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AssessmentResultsPageProps {
  search: AssessmentResultsSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: AssessmentResultsSearchParams) => void
  /** #218 预留：QueryFilter 右侧自然语言筛选 <AiFilter> 入口 */
  aiFilterSlot?: ReactNode
  /** #216 预留：表格工具栏主操作区（正式导出按钮） */
  toolbarPrimaryActions?: ReactNode
  /** 工具栏次操作区扩展槽位 */
  toolbarSecondaryActions?: ReactNode
  /** 得分下钻弹窗回调（未传入时默认打开居中得分下钻弹窗 AssessmentResultDrillDownModal） */
  onDrillDown?: (item: AssessmentResultItem) => void
  /** #218 预留：得分下钻弹窗头部单条结果 AI 摘要（<AiSummary>）扩展槽位 */
  renderDrillDownAiSlot?: (detail: AssessmentResultDetail) => ReactNode
  /** #218 预留：单行附加操作按钮（如 AI 摘要） */
  renderExtraRowActions?: (item: AssessmentResultItem) => readonly ProRowActionItem[]
  /** #217 预留：员工近 6 个月得分迷你趋势列渲染 */
  renderTrendCell?: (item: AssessmentResultItem) => ReactNode
  /** 异步导出等待态跳转任务中心回调 */
  onOpenTaskCenter?: () => void
  /** 浏览器文件下载触发器（供测试注入断言） */
  triggerDownload?: (blob: Blob, fileName: string) => void
}

function formatScore(value: number): string {
  return formatNumber(value, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

function AssessmentResultTrendCell({ item }: { item: AssessmentResultItem }) {
  const trend = item.recent_trend ?? []
  if (trend.length < 2) {
    const singlePoint = trend[0]
    const emptyLabel = singlePoint
      ? `${item.employee_name}近 6 月仅 1 期数据（${singlePoint.assessment_month} ${formatScore(singlePoint.total_score)} 分），暂无法绘制趋势`
      : `${item.employee_name}暂无近 6 月趋势数据`
    const emptyTitle = singlePoint
      ? `${singlePoint.assessment_month}: ${formatScore(singlePoint.total_score)} 分（不足 2 期）`
      : '暂无近 6 月趋势数据'
    return (
      <span
        data-testid={`result-trend-empty-${item.id}`}
        aria-label={emptyLabel}
        title={emptyTitle}
        className="inline-flex items-center text-xs text-muted tabular-nums"
      >
        {EMPTY_DISPLAY}
      </span>
    )
  }

  const first = trend[0]
  const last = trend[trend.length - 1]
  const scores = trend.map((pt) => pt.total_score)
  const directionText =
    first !== undefined && last !== undefined
      ? last.total_score > first.total_score
        ? '整体上升'
        : last.total_score < first.total_score
          ? '整体下降'
          : '整体持平'
      : ''
  const ariaLabel =
    first !== undefined && last !== undefined
      ? `${item.employee_name}近 ${String(trend.length)} 个月得分趋势（${first.assessment_month} ${formatScore(first.total_score)} 分至 ${last.assessment_month} ${formatScore(last.total_score)} 分，${directionText}）`
      : `${item.employee_name}近 6 月得分趋势`
  const tooltipTitle = trend.map((pt) => `${pt.assessment_month} ${formatScore(pt.total_score)} 分`).join(' → ')

  return (
    <div className="inline-flex items-center whitespace-nowrap" title={tooltipTitle}>
      <Sparkline
        data={scores}
        width={84}
        height={24}
        showArea
        showEndDot
        unit="分"
        ariaLabel={ariaLabel}
        data-testid={`result-trend-sparkline-${item.id}`}
      />
    </div>
  )
}

const VALID_SORT_BY_VALUES = new Set<string>(Object.values(ListAssessmentResultsSortBy))
const VALID_SORT_ORDER_VALUES = new Set<string>(Object.values(ListAssessmentResultsSortOrder))

const SORT_BY_LABELS: Readonly<Record<string, string>> = {
  [ListAssessmentResultsSortBy.rank]: '批次排名',
  [ListAssessmentResultsSortBy.total_score]: '综合总分',
  [ListAssessmentResultsSortBy.employee_no]: '员工工号',
  [ListAssessmentResultsSortBy.employee_name]: '员工姓名',
}

const SORT_ORDER_LABELS: Readonly<Record<string, string>> = {
  [ListAssessmentResultsSortOrder.asc]: '升序',
  [ListAssessmentResultsSortOrder.desc]: '降序',
}

function formatBatchOptionLabel(batch: AssessmentResultBatchOption): string {
  const statusTag = batch.is_current ? '当前生效' : '历史批次'
  const timeText = formatDateTimeMinute(batch.completed_at ?? batch.created_at)
  return `${statusTag} · ${batch.assessment_month} · 公式 v${String(batch.formula_version_no)}（${timeText}）`
}

function formatBatchOptionDescription(batch: AssessmentResultBatchOption): string {
  return `${batch.scheme_name} · 可见 ${formatNumber(batch.visible_row_count)} 人`
}

interface ResultsFilterBarProps {
  search: AssessmentResultsSearchParams
  schemeFilterOptions: readonly ProSelectOption[]
  batchFilterOptions: readonly ProSelectOption[]
  departmentFilterOptions: readonly ProSelectOption[]
  isSubmitting: boolean
  aiFilterSlot?: ReactNode
  onApply: (next: AssessmentResultsSearchParams) => void
  onReset: () => void
  onDraftContextChange: (context: { schemeId?: string; assessmentMonth?: string }) => void
}

function ResultsFilterBar({
  search,
  schemeFilterOptions,
  batchFilterOptions,
  departmentFilterOptions,
  isSubmitting,
  aiFilterSlot,
  onApply,
  onReset,
  onDraftContextChange,
}: ResultsFilterBarProps) {
  const [draftSchemeId, setDraftSchemeId] = useState<string>(search.scheme_id ?? '')
  const [draftMonth, setDraftMonth] = useState<string>(search.assessment_month ?? '')
  const [draftBatchId, setDraftBatchId] = useState<string>(search.batch_id ?? '')
  const [draftDepartmentId, setDraftDepartmentId] = useState<string>(search.department_id ?? '')
  const [draftKeyword, setDraftKeyword] = useState<string>(search.keyword ?? '')
  const [draftMinScore, setDraftMinScore] = useState<number | null>(search.min_score ?? null)
  const [draftMaxScore, setDraftMaxScore] = useState<number | null>(search.max_score ?? null)
  const [rangeError, setRangeError] = useState<string | null>(null)

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'scheme_id',
        label: '考核方案',
        htmlFor: 'filter-assessment-results-scheme',
        className: 'sm:min-w-[190px]',
        content: (
          <ProSelect
            id="filter-assessment-results-scheme"
            aria-label="筛选考核方案"
            size="sm"
            searchable
            value={draftSchemeId}
            options={schemeFilterOptions}
            onChange={(nextVal) => {
              setDraftSchemeId(nextVal)
              setDraftBatchId('')
              onDraftContextChange({
                schemeId: nextVal || undefined,
                assessmentMonth: /^\d{4}-(0[1-9]|1[0-2])$/.test(draftMonth.trim()) ? draftMonth.trim() : undefined,
              })
            }}
          />
        ),
      },
      {
        key: 'assessment_month',
        label: '考核月份',
        htmlFor: 'filter-assessment-results-month',
        className: 'sm:min-w-[155px]',
        content: (
          <ProMonthPicker
            id="filter-assessment-results-month"
            aria-label="筛选考核月份"
            size="sm"
            clearable
            placeholder="全部月份"
            value={draftMonth}
            className="w-full"
            onChange={(nextMonth) => {
              setDraftMonth(nextMonth)
              setDraftBatchId('')
              onDraftContextChange({
                schemeId: draftSchemeId || undefined,
                assessmentMonth: /^\d{4}-(0[1-9]|1[0-2])$/.test(nextMonth.trim()) ? nextMonth.trim() : undefined,
              })
            }}
          />
        ),
      },
      {
        key: 'batch_id',
        label: '计算批次',
        htmlFor: 'filter-assessment-results-batch',
        className: 'sm:min-w-[240px]',
        content: (
          <ProSelect
            id="filter-assessment-results-batch"
            aria-label="切换计算批次"
            size="sm"
            searchable
            value={draftBatchId}
            options={batchFilterOptions}
            onChange={setDraftBatchId}
          />
        ),
      },
      {
        key: 'keyword',
        label: '员工关键字',
        htmlFor: 'filter-assessment-results-keyword',
        className: 'sm:min-w-[180px]',
        content: (
          <Input
            id="filter-assessment-results-keyword"
            aria-label="按员工姓名或工号搜索"
            placeholder="姓名或工号"
            value={draftKeyword}
            maxLength={64}
            onChange={(event) => {
              setDraftKeyword(event.target.value)
            }}
            className="h-8 w-full text-sm"
          />
        ),
      },
      {
        key: 'department_id',
        label: '固化部门',
        htmlFor: 'filter-assessment-results-department',
        className: 'sm:min-w-[175px]',
        content: (
          <ProSelect
            id="filter-assessment-results-department"
            aria-label="筛选固化部门"
            size="sm"
            searchable
            value={draftDepartmentId}
            options={departmentFilterOptions}
            onChange={setDraftDepartmentId}
          />
        ),
      },
      {
        key: 'score_range',
        label: '分数区间',
        htmlFor: 'filter-assessment-results-min-score',
        className: 'sm:min-w-[230px]',
        content: (
          <div className="flex flex-col gap-1">
            <div className="flex items-center gap-1.5">
              <ProNumberInput
                id="filter-assessment-results-min-score"
                aria-label="最低分"
                aria-describedby={rangeError ? 'filter-assessment-results-score-error' : undefined}
                size="sm"
                step={1}
                placeholder="最低分"
                value={draftMinScore}
                isInvalid={rangeError !== null}
                onChange={(val) => {
                  setDraftMinScore(val)
                  setRangeError(null)
                }}
                className="min-w-0 flex-1 sm:w-[104px] sm:flex-none"
              />
              <span className="text-xs text-muted" aria-hidden="true">
                至
              </span>
              <ProNumberInput
                id="filter-assessment-results-max-score"
                aria-label="最高分"
                aria-describedby={rangeError ? 'filter-assessment-results-score-error' : undefined}
                size="sm"
                step={1}
                placeholder="最高分"
                value={draftMaxScore}
                isInvalid={rangeError !== null}
                onChange={(val) => {
                  setDraftMaxScore(val)
                  setRangeError(null)
                }}
                className="min-w-0 flex-1 sm:w-[104px] sm:flex-none"
              />
            </div>
            {rangeError ? (
              <span id="filter-assessment-results-score-error" role="alert" className="text-xs text-danger">
                {rangeError}
              </span>
            ) : null}
          </div>
        ),
      },
    ],
    [
      batchFilterOptions,
      departmentFilterOptions,
      draftBatchId,
      draftDepartmentId,
      draftKeyword,
      draftMaxScore,
      draftMinScore,
      draftMonth,
      draftSchemeId,
      onDraftContextChange,
      rangeError,
      schemeFilterOptions,
    ],
  )

  return (
    <QueryFilter
      ariaLabel="考核结果筛选条件"
      items={filterItems}
      defaultVisibleCount={4}
      isSubmitting={isSubmitting}
      aiEntrySlot={aiFilterSlot}
      onSearch={() => {
        if (draftMinScore !== null && draftMaxScore !== null && draftMinScore > draftMaxScore) {
          setRangeError('最低分不能大于最高分')
          return
        }
        setRangeError(null)
        const schemeId = draftSchemeId.trim() || undefined
        const month = /^\d{4}-(0[1-9]|1[0-2])$/.test(draftMonth.trim()) ? draftMonth.trim() : undefined
        const batchId = draftBatchId.trim() || undefined
        const departmentId = draftDepartmentId.trim() || undefined
        const keyword = draftKeyword.trim() || undefined
        onApply({
          page: ASSESSMENT_DEFAULT_PAGE,
          page_size: search.page_size,
          ...(schemeId ? { scheme_id: schemeId } : {}),
          ...(month ? { assessment_month: month } : {}),
          ...(batchId ? { batch_id: batchId } : {}),
          ...(departmentId ? { department_id: departmentId } : {}),
          ...(keyword ? { keyword } : {}),
          ...(draftMinScore !== null ? { min_score: draftMinScore } : {}),
          ...(draftMaxScore !== null ? { max_score: draftMaxScore } : {}),
          ...(search.sort_by ? { sort_by: search.sort_by } : {}),
          ...(search.sort_order ? { sort_order: search.sort_order } : {}),
        })
      }}
      onReset={() => {
        setDraftSchemeId('')
        setDraftMonth('')
        setDraftBatchId('')
        setDraftDepartmentId('')
        setDraftKeyword('')
        setDraftMinScore(null)
        setDraftMaxScore(null)
        setRangeError(null)
        onDraftContextChange({})
        onReset()
      }}
    />
  )
}

export function AssessmentResultsPage({
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
  aiFilterSlot,
  toolbarPrimaryActions,
  toolbarSecondaryActions,
  onDrillDown,
  renderDrillDownAiSlot,
  renderExtraRowActions,
  renderTrendCell,
  onOpenTaskCenter,
  triggerDownload,
}: AssessmentResultsPageProps) {
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canExport = hasPermission(permissions, ASSESSMENT_PERMISSIONS.resultExport)

  const [drillDownItem, setDrillDownItem] = useState<AssessmentResultItem | null>(null)
  const [isExportOpen, setIsExportOpen] = useState(false)
  const [optionsContext, setOptionsContext] = useState<{ schemeId?: string; assessmentMonth?: string }>({
    schemeId: search.scheme_id,
    assessmentMonth: search.assessment_month,
  })

  const apiParams = useMemo(() => toListAssessmentResultsApiParams(search), [search])
  const listQuery = useAssessmentResultsListQuery(apiParams, sessionManager)
  const optionsQuery = useAssessmentResultOptionsQuery(
    {
      ...(optionsContext.schemeId ? { scheme_id: optionsContext.schemeId } : {}),
      ...(optionsContext.assessmentMonth ? { assessment_month: optionsContext.assessmentMonth } : {}),
    },
    sessionManager,
  )

  const createExportMutation = useCreateAssessmentResultExport()
  const pollExportMutation = usePollAssessmentResultExportMutation()
  const downloadExportMutation = useDownloadAssessmentResultExportFileMutation()

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: AssessmentResultItem[] = useMemo(() => listData?.items ?? [], [listData?.items])
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? search.page_size
  const activeBatch = listData?.active_batch ?? null

  const optionsData = optionsQuery.data?.status === 200 ? optionsQuery.data.data : undefined

  const schemeFilterOptions = useMemo<readonly ProSelectOption[]>(() => {
    const schemes = optionsData?.schemes ?? []
    return [
      { value: '', label: '全部方案' },
      ...schemes.map((s) => ({
        value: s.id,
        label: s.name,
        description: s.code,
      })),
    ]
  }, [optionsData?.schemes])

  const batchFilterOptions = useMemo<readonly ProSelectOption[]>(() => {
    const batches = optionsData?.batches ?? []
    return [
      { value: '', label: '当前生效批次（默认）' },
      ...batches.map((b) => ({
        value: b.id,
        label: formatBatchOptionLabel(b),
        description: formatBatchOptionDescription(b),
      })),
    ]
  }, [optionsData?.batches])

  const departmentFilterOptions = useMemo<readonly ProSelectOption[]>(() => {
    const departments = optionsData?.departments ?? []
    return [
      { value: '', label: '全部可见部门' },
      ...departments.map((d) => ({
        value: d.department_id,
        label: d.department_name,
      })),
    ]
  }, [optionsData?.departments])

  const currentAiFilter = useMemo<Record<string, unknown>>(
    () => ({
      ...(search.scheme_id ? { scheme_id: search.scheme_id } : {}),
      ...(search.assessment_month ? { assessment_month: search.assessment_month } : {}),
      ...(search.department_id ? { department_id: search.department_id } : {}),
      ...(search.keyword ? { keyword: search.keyword } : {}),
      ...(search.min_score !== undefined ? { min_score: search.min_score } : {}),
      ...(search.max_score !== undefined ? { max_score: search.max_score } : {}),
      ...(search.sort_by ? { sort_by: search.sort_by } : {}),
      ...(search.sort_order ? { sort_order: search.sort_order } : {}),
    }),
    [
      search.assessment_month,
      search.department_id,
      search.keyword,
      search.max_score,
      search.min_score,
      search.scheme_id,
      search.sort_by,
      search.sort_order,
    ],
  )

  const formatAiFilterEntry = useCallback(
    (key: string, value: unknown): { label: string; value: string } | null => {
      if (value === null || value === undefined || value === '') {
        return null
      }
      if (key === 'scheme_id' && typeof value === 'string') {
        const matched = (optionsData?.schemes ?? []).find((s) => s.id === value)
        return { label: '考核方案', value: matched?.name ?? value }
      }
      if (key === 'department_id' && typeof value === 'string') {
        const matched = (optionsData?.departments ?? []).find((d) => d.department_id === value)
        return { label: '固化部门', value: matched?.department_name ?? value }
      }
      if (key === 'assessment_month' && typeof value === 'string') {
        return { label: '考核月份', value }
      }
      if (key === 'min_score' && typeof value === 'number') {
        return { label: '最低分', value: `${formatNumber(value)} 分` }
      }
      if (key === 'max_score' && typeof value === 'number') {
        return { label: '最高分', value: `${formatNumber(value)} 分` }
      }
      if (key === 'sort_by' && typeof value === 'string') {
        return { label: '排序字段', value: SORT_BY_LABELS[value] ?? value }
      }
      if (key === 'sort_order' && typeof value === 'string') {
        return { label: '排序方向', value: SORT_ORDER_LABELS[value] ?? value }
      }
      if (key === 'keyword' && typeof value === 'string') {
        return { label: '员工关键字', value }
      }
      if (typeof value === 'string' || typeof value === 'number') {
        return { label: key, value: String(value) }
      }
      return null
    },
    [optionsData?.departments, optionsData?.schemes],
  )

  const handleAiFilterApply = useCallback(
    (proposed: Record<string, unknown>) => {
      const nextSchemeId =
        typeof proposed.scheme_id === 'string' && proposed.scheme_id.trim() ? proposed.scheme_id.trim() : undefined
      const nextMonth =
        typeof proposed.assessment_month === 'string' &&
        /^\d{4}-(0[1-9]|1[0-2])$/.test(proposed.assessment_month.trim())
          ? proposed.assessment_month.trim()
          : undefined
      const nextDeptId =
        typeof proposed.department_id === 'string' && proposed.department_id.trim()
          ? proposed.department_id.trim()
          : undefined
      const nextKeyword =
        typeof proposed.keyword === 'string' && proposed.keyword.trim()
          ? proposed.keyword.trim().slice(0, 64)
          : undefined
      const nextMinScore =
        typeof proposed.min_score === 'number' && Number.isFinite(proposed.min_score) ? proposed.min_score : undefined
      const nextMaxScore =
        typeof proposed.max_score === 'number' && Number.isFinite(proposed.max_score) ? proposed.max_score : undefined
      const nextSortBy =
        typeof proposed.sort_by === 'string' && VALID_SORT_BY_VALUES.has(proposed.sort_by)
          ? (proposed.sort_by as ListAssessmentResultsSortBy)
          : undefined
      const nextSortOrder =
        typeof proposed.sort_order === 'string' && VALID_SORT_ORDER_VALUES.has(proposed.sort_order)
          ? (proposed.sort_order as ListAssessmentResultsSortOrder)
          : undefined

      setOptionsContext({
        schemeId: nextSchemeId,
        assessmentMonth: nextMonth,
      })

      onSearchChange({
        page: ASSESSMENT_DEFAULT_PAGE,
        page_size: search.page_size,
        ...(nextSchemeId ? { scheme_id: nextSchemeId } : {}),
        ...(nextMonth ? { assessment_month: nextMonth } : {}),
        ...(nextDeptId ? { department_id: nextDeptId } : {}),
        ...(nextKeyword ? { keyword: nextKeyword } : {}),
        ...(nextMinScore !== undefined ? { min_score: nextMinScore } : {}),
        ...(nextMaxScore !== undefined ? { max_score: nextMaxScore } : {}),
        ...(nextSortBy ? { sort_by: nextSortBy } : {}),
        ...(nextSortOrder ? { sort_order: nextSortOrder } : {}),
      })
    },
    [onSearchChange, search.page_size],
  )

  const effectiveAiFilterSlot =
    aiFilterSlot !== undefined ? (
      aiFilterSlot
    ) : (
      <AiFilter
        pageKey="assessments.results"
        currentFilter={currentAiFilter}
        requiredPermission={ASSESSMENT_PERMISSIONS.resultRead}
        placeholder="例如：销售一部 80 分以下的人，按总分从低到高排序"
        helperText="用自然语言描述筛选意图，系统将在您当前可见方案与固化部门范围内生成筛选建议；确认后将应用到列表筛选条件。"
        applyLabel="应用筛选条件"
        sessionManager={sessionManager}
        formatFilterEntry={formatAiFilterEntry}
        onApply={handleAiFilterApply}
      />
    )

  const listErrorMessage = useMemo(() => {
    if (!listQuery.isError) {
      return null
    }
    return resolveRunPageError(listQuery.error)
  }, [listQuery.error, listQuery.isError])

  const hasActiveFilters = Boolean(
    search.scheme_id ||
    search.assessment_month ||
    search.batch_id ||
    search.department_id ||
    search.keyword ||
    search.min_score !== undefined ||
    search.max_score !== undefined,
  )

  const isViewingHistoricalBatch = Boolean(search.batch_id && activeBatch && !activeBatch.is_current)

  const tableDescription = useMemo(() => {
    if (activeBatch) {
      const modeLabel = activeBatch.is_current ? '当前生效批次' : '历史批次'
      return `${modeLabel} · ${activeBatch.scheme_name} · ${activeBatch.assessment_month} · 公式 v${String(activeBatch.formula_version_no)}`
    }
    return '默认展示当前生效批次，按计算时固化主部门与数据范围过滤'
  }, [activeBatch])

  const columns = useMemo<readonly ProTableColumn<AssessmentResultItem>[]>(() => {
    const baseCols: ProTableColumn<AssessmentResultItem>[] = [
      {
        id: 'rank',
        header: '排名',
        sortable: true,
        sortField: ListAssessmentResultsSortBy.rank,
        cell: (item) => (
          <div className="flex flex-col gap-0.5 whitespace-nowrap">
            <span className="font-mono text-sm font-semibold text-foreground tabular-nums">
              #{formatNumber(item.rank)}
            </span>
            <span className="text-xs text-muted tabular-nums">部门第 {formatNumber(item.department_rank)}</span>
          </div>
        ),
      },
      {
        id: 'employee',
        header: '员工',
        isRowHeader: true,
        sortable: true,
        sortField: ListAssessmentResultsSortBy.employee_name,
        cell: (item) => (
          <div className="flex max-w-[180px] min-w-[120px] flex-col gap-0.5">
            <span className="truncate text-sm font-medium text-foreground" title={item.employee_name}>
              {item.employee_name}
            </span>
            <span className="truncate font-mono text-xs text-muted tabular-nums" title={item.employee_no}>
              {item.employee_no}
            </span>
          </div>
        ),
      },
      {
        id: 'department',
        header: '固化部门',
        cell: (item) => (
          <span
            className="block max-w-[160px] min-w-[96px] truncate text-sm text-foreground"
            title={item.department_name}
          >
            {item.department_name}
          </span>
        ),
      },
      {
        id: 'total_score',
        header: '综合总分',
        sortable: true,
        sortField: ListAssessmentResultsSortBy.total_score,
        cell: (item) => (
          <span className="font-mono text-sm font-semibold whitespace-nowrap text-foreground tabular-nums">
            {formatScore(item.total_score)}
          </span>
        ),
      },
      {
        id: 'metric_summaries',
        header: '分项指标概览',
        cell: (item) => {
          const summaries = item.metric_summaries ?? []
          if (summaries.length === 0) {
            return <span className="text-xs text-muted">{EMPTY_DISPLAY}</span>
          }
          const visible = summaries.slice(0, 2)
          const remaining = summaries.length - visible.length
          const fullTitle = summaries.map((m) => `${m.metric_name}: ${formatScore(m.final_metric_score)}`).join('；')
          return (
            <div className="flex max-w-[260px] min-w-[180px] items-center gap-1 whitespace-nowrap" title={fullTitle}>
              {visible.map((metric) => (
                <ProChip key={metric.metric_code} tone="default" className="tabular-nums">
                  {metric.metric_name} {formatScore(metric.final_metric_score)}
                </ProChip>
              ))}
              {remaining > 0 ? (
                <span className="text-xs text-muted tabular-nums">+{formatNumber(remaining)}</span>
              ) : null}
            </div>
          )
        },
      },
      {
        id: 'employee_phone',
        header: '手机号',
        cell: (item) => {
          if (item.employee_phone_level === FieldPolicyLevel.hide) {
            return <ProChip tone="default">已隐藏</ProChip>
          }
          return (
            <div className="flex items-center gap-1.5 whitespace-nowrap">
              <span className="font-mono text-xs text-foreground tabular-nums">
                {item.employee_phone ?? EMPTY_DISPLAY}
              </span>
              {item.employee_phone_level === FieldPolicyLevel.mask ? <ProChip tone="warning">脱敏</ProChip> : null}
            </div>
          )
        },
      },
      {
        id: 'batch_meta',
        header: '方案与批次',
        cell: (item) => (
          <div className="flex max-w-[220px] min-w-[150px] flex-col gap-0.5">
            <div className="flex items-center gap-1.5 whitespace-nowrap">
              <span className="font-mono text-xs font-medium text-foreground tabular-nums">
                {item.assessment_month}
              </span>
              <ProChip tone={item.is_current_batch ? 'success' : 'default'}>
                {item.is_current_batch ? '当前生效' : '历史批次'}
              </ProChip>
              <span className="font-mono text-xs text-muted tabular-nums">
                v{formatNumber(item.formula_version_no)}
              </span>
            </div>
            <span className="truncate text-xs text-muted" title={item.scheme_name}>
              {item.scheme_name}
            </span>
          </div>
        ),
      },
    ]

    baseCols.push({
      id: 'trend',
      header: '近 6 月趋势',
      cell: (item) => (renderTrendCell ? renderTrendCell(item) : <AssessmentResultTrendCell item={item} />),
    })

    baseCols.push({
      id: 'actions',
      header: '操作',
      fixed: 'right',
      enableHiding: false,
      cell: (item) => {
        const extraActions = renderExtraRowActions ? renderExtraRowActions(item) : []
        const actions: ProRowActionItem[] = [
          {
            key: 'drill-down',
            label: '得分下钻',
            onPress: () => {
              if (onDrillDown) {
                onDrillDown(item)
              } else {
                setDrillDownItem(item)
              }
            },
          },
          ...extraActions,
        ]
        return <ProRowActions items={actions} />
      },
    })

    return baseCols
  }, [onDrillDown, renderExtraRowActions, renderTrendCell])

  const filterBarKey = [
    search.scheme_id ?? '',
    search.assessment_month ?? '',
    search.batch_id ?? '',
    search.department_id ?? '',
    search.keyword ?? '',
    search.min_score ?? '',
    search.max_score ?? '',
  ].join('|')

  const emptyState = (
    <div className="flex flex-col items-center justify-center gap-2 py-10 text-center">
      <div className="flex size-10 items-center justify-center rounded-lg bg-surface-secondary text-muted">
        <Award className="size-5" aria-hidden="true" />
      </div>
      <p className="text-sm font-medium text-foreground">
        {hasActiveFilters ? '当前筛选条件下暂无匹配的考核结果' : '暂无可查看的考核结果'}
      </p>
      <p className="max-w-md text-xs text-muted">
        {hasActiveFilters
          ? '请调整方案、月份、固化部门或分数区间，或切回当前生效批次重新查询。'
          : '当数据范围内有月度考核计算批次完成后，当前生效结果将展示在此处。'}
      </p>
      {hasActiveFilters ? (
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="mt-1"
          onPress={() => {
            setOptionsContext({})
            onSearchChange({
              page: ASSESSMENT_DEFAULT_PAGE,
              page_size: search.page_size,
            })
          }}
        >
          <RotateCcw className="size-3.5" aria-hidden="true" />
          清空筛选条件
        </Button>
      ) : null}
    </div>
  )

  return (
    <div className="flex min-w-0 flex-col gap-3">
      <ResultsFilterBar
        key={filterBarKey}
        search={search}
        schemeFilterOptions={schemeFilterOptions}
        batchFilterOptions={batchFilterOptions}
        departmentFilterOptions={departmentFilterOptions}
        isSubmitting={listQuery.isFetching}
        aiFilterSlot={effectiveAiFilterSlot}
        onDraftContextChange={setOptionsContext}
        onApply={onSearchChange}
        onReset={() => {
          onSearchChange({
            page: ASSESSMENT_DEFAULT_PAGE,
            page_size: search.page_size,
          })
        }}
      />

      {isViewingHistoricalBatch && activeBatch ? (
        <Alert status="accent" className="rounded-lg">
          <Alert.Indicator>
            <History className="size-4" aria-hidden="true" />
          </Alert.Indicator>
          <Alert.Content className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <Alert.Title>正在查看历史计算批次</Alert.Title>
              <Alert.Description>
                {activeBatch.scheme_name}（{activeBatch.assessment_month} · 公式 v
                {formatNumber(activeBatch.formula_version_no)} · 完成于{' '}
                {formatDateTimeMinute(activeBatch.completed_at ?? activeBatch.created_at)}），该批次已被后续重算替代。
              </Alert.Description>
            </div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onPress={() => {
                const nextSearch: AssessmentResultsSearchParams = { ...search, page: ASSESSMENT_DEFAULT_PAGE }
                delete nextSearch.batch_id
                onSearchChange(nextSearch)
              }}
            >
              切回当前生效批次
            </Button>
          </Alert.Content>
        </Alert>
      ) : null}

      <ProTable
        title="考核结果"
        description={tableDescription}
        ariaLabel="月度考核结果列表"
        columns={columns}
        data={items}
        getRowId={(row) => row.id}
        total={total}
        isLoading={listQuery.isPending}
        loadingText="正在加载考核结果…"
        isFetching={listQuery.isFetching}
        errorMessage={listErrorMessage}
        onRefresh={() => {
          void listQuery.refetch()
          void optionsQuery.refetch()
        }}
        primaryActions={
          canExport || toolbarPrimaryActions ? (
            <div className="flex flex-wrap items-center gap-2">
              {canExport ? (
                <Button
                  type="button"
                  size="sm"
                  variant="primary"
                  onPress={() => {
                    setIsExportOpen(true)
                  }}
                >
                  <Download className="size-3.5" aria-hidden="true" />
                  导出结果
                </Button>
              ) : null}
              {toolbarPrimaryActions}
            </div>
          ) : undefined
        }
        secondaryActions={toolbarSecondaryActions}
        emptyState={emptyState}
        sort={toProTableResultSortValue(search.sort_by, search.sort_order)}
        onSortChange={(nextSort) => {
          const parsedSort = parseProTableResultSortValue(nextSort)
          const nextSearch: AssessmentResultsSearchParams = {
            ...search,
            page: ASSESSMENT_DEFAULT_PAGE,
          }
          delete nextSearch.sort_by
          delete nextSearch.sort_order
          onSearchChange({
            ...nextSearch,
            ...parsedSort,
          })
        }}
        pagination={{
          page: search.page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: ASSESSMENT_PAGE_SIZE_OPTIONS,
          onChange: ({ page, page_size }) => {
            onSearchChange({
              ...search,
              page,
              page_size,
            })
          },
        }}
        minTableWidthClassName="min-w-[1140px]"
      />

      {!onDrillDown ? (
        <AssessmentResultDrillDownModal
          resultId={drillDownItem?.id ?? null}
          initialItem={drillDownItem}
          sessionManager={sessionManager}
          aiSummarySlot={renderDrillDownAiSlot}
          onClose={() => {
            setDrillDownItem(null)
          }}
        />
      ) : null}

      <ExportDialog
        isOpen={isExportOpen}
        onClose={() => {
          setIsExportOpen(false)
        }}
        title="导出考核结果"
        defaultFileName="考核结果.xlsx"
        sseClient={sessionManager.sseClient}
        triggerBrowserDownload={triggerDownload}
        onOpenTaskCenter={onOpenTaskCenter}
        createExport={async (scope) => {
          const res = await createExportMutation.mutateAsync({
            data: {
              scope,
              query: apiParams,
            },
          })
          if (res.status !== 201 && res.status !== 202) {
            throw new Error('创建考核结果导出任务失败')
          }
          return res.data
        }}
        getExport={(exportId) => pollExportMutation.mutateAsync(exportId)}
        downloadExport={(exportId) => downloadExportMutation.mutateAsync(exportId)}
      />
    </div>
  )
}
