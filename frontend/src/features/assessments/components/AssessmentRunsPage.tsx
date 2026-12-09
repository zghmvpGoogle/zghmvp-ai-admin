import { Alert, Button, CloseButton } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Calculator, Play } from 'lucide-react'
import { useCallback, useMemo, useState } from 'react'

import { AssessmentRunBatchStatus, type AssessmentRunBatchItem } from '@/api/generated/model'
import { Can } from '@/components/common/Can'
import { ProChip, ProRowActions, ProStatusDot, type ProRowActionItem } from '@/components/common/ProChip'
import { ProMonthPicker } from '@/components/common/ProDateTimePicker'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { QueryFilter, type QueryFilterItem } from '@/components/common/QueryFilter'
import { AssessmentRunDetailModal } from '@/features/assessments/components/AssessmentRunDetailModal'
import { LaunchAssessmentRunModal } from '@/features/assessments/components/LaunchAssessmentRunModal'
import {
  ASSESSMENT_DEFAULT_PAGE,
  ASSESSMENT_PAGE_SIZE_OPTIONS,
  ASSESSMENT_PERMISSIONS,
  ASSESSMENT_RUN_POLLING_INTERVAL_MS,
  ASSESSMENT_RUN_STATUS_FILTER_OPTIONS,
  ASSESSMENT_RUN_STATUS_META,
} from '@/features/assessments/constants'
import {
  getListAssessmentRunsQueryKey,
  useAssessmentRunSchemeOptionsQuery,
  useAssessmentRunsListQuery,
  useAssessmentRunsSseSync,
} from '@/features/assessments/hooks'
import {
  computeRunProgressPercent,
  formatDurationMs,
  isAssessmentRunActive,
  resolveRunPageError,
} from '@/features/assessments/utils/run-helpers'
import {
  toListAssessmentRunsApiParams,
  type AssessmentRunsSearchParams,
} from '@/features/assessments/utils/search-params'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AssessmentRunsPageProps {
  search: AssessmentRunsSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: AssessmentRunsSearchParams) => void
}

interface RunsFilterBarProps {
  search: AssessmentRunsSearchParams
  schemeFilterOptions: readonly ProSelectOption[]
  isSubmitting: boolean
  onApply: (next: AssessmentRunsSearchParams) => void
  onReset: () => void
}

function RunsFilterBar({ search, schemeFilterOptions, isSubmitting, onApply, onReset }: RunsFilterBarProps) {
  const [draftSchemeId, setDraftSchemeId] = useState<string>(search.scheme_id ?? '')
  const [draftMonth, setDraftMonth] = useState<string>(search.assessment_month ?? '')
  const [draftStatus, setDraftStatus] = useState<string>(search.status ?? '')

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'scheme_id',
        label: '考核方案',
        htmlFor: 'filter-assessment-runs-scheme',
        className: 'sm:min-w-[200px]',
        content: (
          <ProSelect
            id="filter-assessment-runs-scheme"
            aria-label="筛选考核方案"
            size="sm"
            searchable
            value={draftSchemeId}
            options={schemeFilterOptions}
            onChange={setDraftSchemeId}
          />
        ),
      },
      {
        key: 'assessment_month',
        label: '考核月份',
        htmlFor: 'filter-assessment-runs-month',
        className: 'sm:min-w-[160px]',
        content: (
          <ProMonthPicker
            id="filter-assessment-runs-month"
            aria-label="筛选考核月份"
            size="sm"
            clearable
            placeholder="全部月份"
            value={draftMonth}
            className="w-full"
            onChange={setDraftMonth}
          />
        ),
      },
      {
        key: 'status',
        label: '计算状态',
        htmlFor: 'filter-assessment-runs-status',
        className: 'sm:min-w-[140px]',
        content: (
          <ProSelect
            id="filter-assessment-runs-status"
            aria-label="筛选计算状态"
            size="sm"
            value={draftStatus}
            options={ASSESSMENT_RUN_STATUS_FILTER_OPTIONS}
            onChange={setDraftStatus}
          />
        ),
      },
    ],
    [draftMonth, draftSchemeId, draftStatus, schemeFilterOptions],
  )

  return (
    <QueryFilter
      ariaLabel="计算批次筛选条件"
      items={filterItems}
      defaultVisibleCount={3}
      isSubmitting={isSubmitting}
      onSearch={() => {
        const schemeId = draftSchemeId.trim() || undefined
        const month = /^\d{4}-(0[1-9]|1[0-2])$/.test(draftMonth.trim()) ? draftMonth.trim() : undefined
        const status =
          draftStatus && Object.values(AssessmentRunBatchStatus).includes(draftStatus as AssessmentRunBatchStatus)
            ? (draftStatus as AssessmentRunBatchStatus)
            : undefined
        onApply({
          page: ASSESSMENT_DEFAULT_PAGE,
          page_size: search.page_size,
          ...(schemeId ? { scheme_id: schemeId } : {}),
          ...(month ? { assessment_month: month } : {}),
          ...(status ? { status } : {}),
        })
      }}
      onReset={() => {
        setDraftSchemeId('')
        setDraftMonth('')
        setDraftStatus('')
        onReset()
      }}
    />
  )
}

export function AssessmentRunsPage({
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
}: AssessmentRunsPageProps) {
  const queryClient = useQueryClient()
  const [launchOpen, setLaunchOpen] = useState(false)
  const [localBatchId, setLocalBatchId] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<{
    status: 'success' | 'danger'
    message: string
    batchId?: string
  } | null>(null)

  const activeDetailBatchId = localBatchId ?? search.batch_id ?? null

  useAssessmentRunsSseSync(sessionManager, {
    enabled: true,
    activeBatchId: activeDetailBatchId,
  })

  const apiParams = useMemo(() => toListAssessmentRunsApiParams(search), [search])
  const [hasActiveBatch, setHasActiveBatch] = useState(false)

  const listQuery = useAssessmentRunsListQuery(apiParams, sessionManager, {
    refetchInterval: hasActiveBatch ? ASSESSMENT_RUN_POLLING_INTERVAL_MS : false,
  })
  const schemeOptionsQuery = useAssessmentRunSchemeOptionsQuery(sessionManager)

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: AssessmentRunBatchItem[] = useMemo(() => listData?.items ?? [], [listData?.items])
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? search.page_size

  const nextHasActiveBatch = items.some((item) => isAssessmentRunActive(item.status))
  if (nextHasActiveBatch !== hasActiveBatch) {
    setHasActiveBatch(nextHasActiveBatch)
  }

  const schemeOptions = useMemo(
    () => (schemeOptionsQuery.data?.status === 200 ? schemeOptionsQuery.data.data.items : []),
    [schemeOptionsQuery.data],
  )

  const schemeFilterOptions = useMemo<readonly ProSelectOption[]>(
    () => [
      { value: '', label: '全部方案' },
      ...schemeOptions.map((item) => ({
        value: item.id,
        label: item.name,
        description: item.code,
      })),
    ],
    [schemeOptions],
  )

  const listErrorMessage = useMemo(() => {
    if (!listQuery.isError) {
      return null
    }
    return resolveRunPageError(listQuery.error)
  }, [listQuery.error, listQuery.isError])

  const openDetailModal = useCallback((batchId: string) => {
    setLocalBatchId(batchId)
  }, [])

  const closeDetailModal = useCallback(() => {
    setLocalBatchId(null)
    if (search.batch_id) {
      const nextSearch: AssessmentRunsSearchParams = {
        page: search.page,
        page_size: search.page_size,
        ...(search.scheme_id ? { scheme_id: search.scheme_id } : {}),
        ...(search.assessment_month ? { assessment_month: search.assessment_month } : {}),
        ...(search.status ? { status: search.status } : {}),
      }
      onSearchChange(nextSearch)
    }
  }, [onSearchChange, search])

  const columns = useMemo<readonly ProTableColumn<AssessmentRunBatchItem>[]>(
    () => [
      {
        id: 'scheme',
        header: '考核方案',
        cell: (item) => (
          <div className="flex max-w-[240px] min-w-[160px] flex-col gap-0.5">
            <span className="truncate text-sm font-medium text-foreground" title={item.scheme_name}>
              {item.scheme_name}
            </span>
            <span className="truncate font-mono text-xs text-muted" title={item.scheme_code}>
              {item.scheme_code}
            </span>
          </div>
        ),
      },
      {
        id: 'assessment_month',
        header: '考核月份',
        cell: (item) => (
          <div className="flex items-center gap-1.5 whitespace-nowrap">
            <span className="font-mono text-sm font-medium text-foreground tabular-nums">{item.assessment_month}</span>
            {item.is_current ? <ProChip tone="success">现行生效</ProChip> : null}
          </div>
        ),
      },
      {
        id: 'status',
        header: '状态与进度',
        cell: (item) => {
          const meta = ASSESSMENT_RUN_STATUS_META[item.status]
          const percent = computeRunProgressPercent(item)
          const active = isAssessmentRunActive(item.status)
          return (
            <div className="flex max-w-[230px] min-w-[180px] flex-col gap-1">
              <div className="flex items-center justify-between gap-2">
                <ProStatusDot tone={meta.tone} label={meta.label} />
                {active ? (
                  <span className="font-mono text-xs text-muted tabular-nums">{percent}%</span>
                ) : item.status === AssessmentRunBatchStatus.failed && item.issue_count > 0 ? (
                  <ProChip tone="danger" className="tabular-nums">
                    {formatNumber(item.issue_count)} 项问题
                  </ProChip>
                ) : null}
              </div>
              {active ? (
                <div
                  role="progressbar"
                  aria-label={`${item.scheme_name} ${item.assessment_month} 计算进度`}
                  aria-valuemin={0}
                  aria-valuemax={100}
                  aria-valuenow={percent}
                  className="h-1.5 w-full overflow-hidden rounded-sm bg-surface-secondary"
                >
                  <div
                    className="h-full rounded-sm bg-accent transition-[width] duration-200 motion-reduce:transition-none"
                    style={{ width: `${String(percent)}%` }}
                  />
                </div>
              ) : null}
              {item.stage_label && active ? (
                <span className="truncate text-xs text-muted" title={item.stage_label}>
                  {item.stage_label}
                </span>
              ) : item.status === AssessmentRunBatchStatus.failed && item.error_message ? (
                <span className="truncate text-xs text-danger" title={item.error_message}>
                  {item.error_message}
                </span>
              ) : null}
            </div>
          )
        },
      },
      {
        id: 'formula',
        header: '公式版本',
        cell: (item) => (
          <div className="flex flex-col gap-0.5 whitespace-nowrap">
            <span className="font-mono text-xs font-medium text-foreground tabular-nums">
              v{formatNumber(item.formula_version_no)}
            </span>
            <span className="text-xs text-muted tabular-nums">{item.formula_effective_month} 生效</span>
          </div>
        ),
      },
      {
        id: 'snapshot',
        header: '输入快照',
        cell: (item) => {
          if (item.input_row_count === null || item.input_row_count === undefined) {
            return <span className="text-xs text-muted">{EMPTY_DISPLAY}</span>
          }
          return (
            <div className="flex flex-col gap-0.5 whitespace-nowrap">
              <span className="text-xs font-medium text-foreground tabular-nums">
                {formatNumber(item.input_row_count)} 行
              </span>
              {item.input_snapshot_sha256 ? (
                <span className="font-mono text-xs text-muted" title={item.input_snapshot_sha256}>
                  {item.input_snapshot_sha256.slice(0, 10)}…
                </span>
              ) : null}
            </div>
          )
        },
      },
      {
        id: 'initiator',
        header: '发起人',
        cell: (item) => (
          <span className="block max-w-[120px] truncate text-xs text-foreground" title={item.initiator_name}>
            {item.initiator_name}
          </span>
        ),
      },
      {
        id: 'duration',
        header: '总耗时',
        cell: (item) => (
          <span className="font-mono text-xs whitespace-nowrap text-muted tabular-nums">
            {formatDurationMs(item.stage_timings_ms?.total)}
          </span>
        ),
      },
      {
        id: 'created_at',
        header: '发起时间',
        cell: (item) => (
          <span className="text-xs whitespace-nowrap text-muted tabular-nums">
            {formatDateTime(item.created_at, { emptyText: EMPTY_DISPLAY })}
          </span>
        ),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (item) => {
          const isFailed = item.status === AssessmentRunBatchStatus.failed
          const actions: ProRowActionItem[] = [
            {
              key: isFailed ? 'issues' : 'detail',
              label: isFailed ? '问题清单' : '查看详情',
              tone: 'link',
              onPress: () => {
                openDetailModal(item.id)
              },
            },
          ]
          return <ProRowActions items={actions} />
        },
      },
    ],
    [openDetailModal],
  )

  const filterBarKey = `${search.scheme_id ?? ''}|${search.assessment_month ?? ''}|${search.status ?? ''}`
  const hasFilters = Boolean(search.scheme_id || search.assessment_month || search.status)

  return (
    <div className="flex flex-col gap-3">
      <RunsFilterBar
        key={filterBarKey}
        search={search}
        schemeFilterOptions={schemeFilterOptions}
        isSubmitting={listQuery.isFetching}
        onApply={onSearchChange}
        onReset={() => {
          onSearchChange({
            page: ASSESSMENT_DEFAULT_PAGE,
            page_size: search.page_size,
          })
        }}
      />

      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            {feedback.batchId ? (
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  if (feedback.batchId) {
                    openDetailModal(feedback.batchId)
                  }
                }}
              >
                查看批次详情
              </Button>
            ) : null}
            <CloseButton
              aria-label="关闭计算批次提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="计算批次"
        description="发起月度考核异步计算，实时跟踪取数、输入快照五维校验与向量化计算进度，并排查失败问题清单"
        ariaLabel="月度考核计算批次列表"
        minTableWidthClassName="min-w-[1120px]"
        columns={columns}
        data={items}
        getRowId={(item) => item.id}
        totalLabel={(count) => `共 ${formatNumber(count)} 个计算批次`}
        isLoading={listQuery.isPending}
        loadingText="正在加载计算批次列表…"
        isFetching={listQuery.isFetching}
        errorMessage={listErrorMessage}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        primaryActions={
          <Can permission={ASSESSMENT_PERMISSIONS.runExecute} sessionManager={sessionManager}>
            <Button
              type="button"
              size="sm"
              variant="primary"
              onPress={() => {
                setFeedback(null)
                setLaunchOpen(true)
              }}
            >
              <Play className="size-3.5" aria-hidden="true" />
              发起计算
            </Button>
          </Can>
        }
        pagination={{
          page: search.page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: ASSESSMENT_PAGE_SIZE_OPTIONS,
          onChange: (next) => {
            onSearchChange({
              ...search,
              page: next.page,
              page_size: next.page_size,
            })
          },
        }}
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
            <Calculator className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">
              {hasFilters ? '未找到符合筛选条件的计算批次' : '暂无月度计算批次'}
            </p>
            <p className="text-xs text-muted">
              {hasFilters
                ? '可清空筛选条件后重新查看全部可见考核方案的历史批次。'
                : '点击右上角「发起计算」，选择考核方案与考核月份即可启动异步取数、输入快照校验与公式计算。'}
            </p>
          </div>
        }
      />

      <LaunchAssessmentRunModal
        isOpen={launchOpen}
        schemeOptions={schemeOptions}
        isLoadingSchemes={schemeOptionsQuery.isPending}
        defaultSchemeId={search.scheme_id}
        defaultMonth={search.assessment_month}
        onClose={() => {
          setLaunchOpen(false)
        }}
        onLaunched={(batch) => {
          setLaunchOpen(false)
          setFeedback({
            status: 'success',
            message: `已发起「${batch.scheme_name}」${batch.assessment_month} 月考核计算（使用公式 v${formatNumber(batch.formula_version_no)}），后台正在排队执行`,
            batchId: batch.id,
          })
          void queryClient.invalidateQueries({ queryKey: getListAssessmentRunsQueryKey() })
        }}
      />

      <AssessmentRunDetailModal
        batchId={activeDetailBatchId}
        sessionManager={sessionManager}
        onClose={closeDetailModal}
      />
    </div>
  )
}
