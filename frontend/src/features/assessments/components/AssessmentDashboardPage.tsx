import { Alert, Button, Card } from '@heroui/react'
import { BarChart3, RefreshCw, RotateCcw } from 'lucide-react'
import { useMemo } from 'react'

import { Chart } from '@/components/charts/Chart'
import { KpiCard, type KpiDelta } from '@/components/charts/KpiCard'
import { ProMonthPicker } from '@/components/common/ProDateTimePicker'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { useAssessmentDashboardOptionsQuery, useAssessmentDashboardQuery } from '@/features/assessments/hooks'
import {
  buildDepartmentComparisonChartOption,
  buildMonthlyTrendChartOption,
  buildScoreDistributionChartOption,
} from '@/features/assessments/utils/dashboard-charts'
import { resolveDashboardPageError } from '@/features/assessments/utils/run-helpers'
import {
  toGetAssessmentDashboardApiParams,
  type AssessmentDashboardSearchParams,
} from '@/features/assessments/utils/search-params'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AssessmentDashboardPageProps {
  search: AssessmentDashboardSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: AssessmentDashboardSearchParams) => void
}

function buildNumberDelta(
  value: number | null | undefined,
  options: { unit: string; label: string; fractionDigits: number },
): KpiDelta | null {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return null
  }
  return {
    value,
    format: 'number',
    unit: options.unit,
    label: options.label,
    minimumFractionDigits: options.fractionDigits,
    maximumFractionDigits: options.fractionDigits,
  }
}

export function AssessmentDashboardPage({
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
}: AssessmentDashboardPageProps) {
  const optionsQuery = useAssessmentDashboardOptionsQuery(
    search.scheme_id ? { scheme_id: search.scheme_id } : undefined,
    sessionManager,
  )
  const dashboardParams = useMemo(() => toGetAssessmentDashboardApiParams(search), [search])
  const dashboardQuery = useAssessmentDashboardQuery(dashboardParams, sessionManager)

  const optionsData = optionsQuery.data?.status === 200 ? optionsQuery.data.data : undefined
  const dashboardData = dashboardQuery.data?.status === 200 ? dashboardQuery.data.data : undefined

  const activeSchemeId = search.scheme_id ?? dashboardData?.scheme_id ?? optionsData?.default_scheme_id ?? ''
  const activeMonth = search.assessment_month ?? dashboardData?.assessment_month ?? optionsData?.default_month ?? ''

  const schemeOptions = useMemo<readonly ProSelectOption[]>(() => {
    const schemes = optionsData?.schemes ?? []
    return schemes.map((s) => ({
      value: s.id,
      label: s.name,
      description: s.code,
    }))
  }, [optionsData?.schemes])

  const isLoading = dashboardQuery.isPending && !dashboardData
  const errorMessage = useMemo(() => {
    if (!dashboardQuery.isError) {
      return null
    }
    return resolveDashboardPageError(dashboardQuery.error)
  }, [dashboardQuery.error, dashboardQuery.isError])

  const hasData = Boolean(dashboardData?.has_data)
  const kpi = dashboardData?.kpi
  const prevMonthLabel = kpi?.previous_month ? `较 ${kpi.previous_month}` : '较上月'

  const scoreDistOption = useMemo(
    () =>
      hasData && dashboardData?.score_distribution?.length
        ? buildScoreDistributionChartOption(dashboardData.score_distribution ?? [])
        : null,
    [dashboardData, hasData],
  )
  const deptAvgOption = useMemo(
    () =>
      hasData && dashboardData?.department_averages?.length
        ? buildDepartmentComparisonChartOption(dashboardData.department_averages ?? [])
        : null,
    [dashboardData, hasData],
  )
  const monthlyTrendOption = useMemo(
    () =>
      hasData && dashboardData?.monthly_trend?.length
        ? buildMonthlyTrendChartOption(
            dashboardData.monthly_trend ?? [],
            dashboardData.assessment_month,
            dashboardData.protected_months,
          )
        : null,
    [dashboardData, hasData],
  )

  const deptChartHeight = useMemo(() => {
    const count = dashboardData?.department_averages?.length ?? 0
    return Math.max(280, Math.min(460, count * 40 + 76))
  }, [dashboardData?.department_averages?.length])

  const subtitle = useMemo(() => {
    const batch = dashboardData?.batch
    if (hasData && batch) {
      return `${batch.scheme_name} · ${batch.assessment_month} 当前生效批次 · 公式 v${formatNumber(batch.formula_version_no)} · 完成于 ${formatDateTimeMinute(batch.completed_at ?? batch.created_at)}`
    }
    return '在当前数据范围内基于当前生效计算批次聚合核心指标、得分分布、部门对比与近 12 个月走势'
  }, [dashboardData?.batch, hasData])

  const canJumpToDefaultMonth = Boolean(
    optionsData?.default_month &&
    (search.assessment_month !== optionsData.default_month ||
      (optionsData.default_scheme_id && search.scheme_id !== optionsData.default_scheme_id)),
  )

  const handleRefresh = () => {
    void optionsQuery.refetch()
    void dashboardQuery.refetch()
  }

  return (
    <div className="flex min-w-0 flex-col gap-3">
      <Card className="flex min-w-0 flex-col gap-3 rounded-lg border border-separator bg-surface p-4">
        <div className="flex min-w-0 flex-wrap items-start justify-between gap-3">
          <div className="flex min-w-0 flex-col gap-0.5">
            <h1 className="text-base font-semibold text-foreground">考核看板</h1>
            <p className="text-xs leading-relaxed text-muted tabular-nums">{subtitle}</p>
          </div>

          <div className="flex w-full flex-wrap items-end gap-2 sm:w-auto">
            <div className="flex w-full flex-col gap-1 sm:w-auto sm:min-w-[200px]">
              <label htmlFor="dashboard-scheme-select" className="text-xs font-medium text-muted">
                考核方案
              </label>
              <ProSelect
                id="dashboard-scheme-select"
                aria-label="选择考核方案"
                size="sm"
                searchable
                placeholder={schemeOptions.length > 0 ? '请选择考核方案' : '暂无可用方案'}
                value={activeSchemeId}
                options={schemeOptions}
                disabled={schemeOptions.length === 0}
                onChange={(nextSchemeId) => {
                  onSearchChange(nextSchemeId ? { scheme_id: nextSchemeId } : {})
                }}
              />
            </div>

            <div className="flex w-full flex-col gap-1 sm:w-auto sm:min-w-[164px]">
              <label htmlFor="dashboard-month-picker" className="text-xs font-medium text-muted">
                考核月份
              </label>
              <ProMonthPicker
                id="dashboard-month-picker"
                aria-label="选择考核月份"
                size="sm"
                placeholder="选择月份"
                value={activeMonth}
                onChange={(nextMonth) => {
                  const trimmed = nextMonth.trim()
                  if (/^\d{4}-(0[1-9]|1[0-2])$/.test(trimmed)) {
                    onSearchChange({
                      ...(activeSchemeId ? { scheme_id: activeSchemeId } : {}),
                      assessment_month: trimmed,
                    })
                  }
                }}
              />
            </div>

            <Button
              type="button"
              size="sm"
              variant="outline"
              isPending={dashboardQuery.isFetching}
              onPress={handleRefresh}
            >
              <RefreshCw className="size-3.5" aria-hidden="true" />
              刷新
            </Button>
          </div>
        </div>
      </Card>

      {errorMessage ? (
        <Alert status="danger" className="rounded-lg">
          <Alert.Indicator />
          <Alert.Content className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <Alert.Title>考核看板加载失败</Alert.Title>
              <Alert.Description>{errorMessage}</Alert.Description>
            </div>
            <Button type="button" size="sm" variant="outline" onPress={handleRefresh}>
              重新加载
            </Button>
          </Alert.Content>
        </Alert>
      ) : null}

      {errorMessage && !dashboardData ? null : !isLoading && !errorMessage && !hasData ? (
        <Card
          role="status"
          data-testid="assessment-dashboard-empty"
          className="rounded-lg border border-separator bg-surface p-10"
        >
          <div className="mx-auto flex max-w-md flex-col items-center gap-2.5 text-center">
            <div className="flex size-10 items-center justify-center rounded-lg bg-surface-secondary text-muted">
              <BarChart3 className="size-5" aria-hidden="true" />
            </div>
            <h2 className="text-sm font-semibold text-foreground">
              {search.assessment_month ? `${search.assessment_month} 暂无考核看板数据` : '暂无可查看的考核看板数据'}
            </h2>
            <p className="text-xs leading-relaxed text-muted">
              {search.assessment_month
                ? '所选方案在该月份尚未完成正式计算，或当前数据范围内无可查看的参评结果。'
                : '当数据范围内有月度考核计算批次成功生效后，关键指标、分布与趋势图表将在此展示。'}
            </p>
            {canJumpToDefaultMonth && optionsData?.default_month ? (
              <Button
                type="button"
                size="sm"
                variant="primary"
                className="mt-1"
                onPress={() => {
                  onSearchChange({
                    ...(optionsData.default_scheme_id ? { scheme_id: optionsData.default_scheme_id } : {}),
                    assessment_month: optionsData.default_month ?? undefined,
                  })
                }}
              >
                <RotateCcw className="size-3.5" aria-hidden="true" />
                查看最新一期（{optionsData.default_month}）
              </Button>
            ) : null}
          </div>
        </Card>
      ) : (
        <>
          {dashboardData?.protected_sections?.length ? (
            <p role="status" className="text-sm text-muted">
              — 已启用小样本保护，隐藏人数不足的统计及可反推该统计的对比数据。
            </p>
          ) : null}
          <section aria-label="核心指标汇总" className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5">
            <KpiCard
              data-testid="kpi-participant-count"
              label="参评人数"
              value={hasData ? (kpi?.participant_count ?? null) : null}
              unit="人"
              formatOptions={{ maximumFractionDigits: 0 }}
              delta={buildNumberDelta(kpi?.participant_count_delta, {
                unit: '人',
                label: prevMonthLabel,
                fractionDigits: 0,
              })}
              loading={isLoading}
            />
            <KpiCard
              data-testid="kpi-avg-score"
              label="平均分"
              value={hasData ? (kpi?.avg_score ?? null) : null}
              unit="分"
              formatOptions={{ minimumFractionDigits: 2, maximumFractionDigits: 2 }}
              delta={buildNumberDelta(kpi?.avg_score_delta, {
                unit: '分',
                label: prevMonthLabel,
                fractionDigits: 2,
              })}
              loading={isLoading}
            />
            <KpiCard
              data-testid="kpi-median-score"
              label="中位数"
              value={hasData ? (kpi?.median_score ?? null) : null}
              unit="分"
              formatOptions={{ minimumFractionDigits: 2, maximumFractionDigits: 2 }}
              delta={buildNumberDelta(kpi?.median_score_delta, {
                unit: '分',
                label: prevMonthLabel,
                fractionDigits: 2,
              })}
              loading={isLoading}
            />
            <KpiCard
              data-testid="kpi-max-score"
              label="最高分"
              value={hasData ? (kpi?.max_score ?? null) : null}
              unit="分"
              formatOptions={{ minimumFractionDigits: 2, maximumFractionDigits: 2 }}
              delta={buildNumberDelta(kpi?.max_score_delta, {
                unit: '分',
                label: prevMonthLabel,
                fractionDigits: 2,
              })}
              loading={isLoading}
            />
            <KpiCard
              data-testid="kpi-min-score"
              label="最低分"
              value={hasData ? (kpi?.min_score ?? null) : null}
              unit="分"
              formatOptions={{ minimumFractionDigits: 2, maximumFractionDigits: 2 }}
              delta={buildNumberDelta(kpi?.min_score_delta, {
                unit: '分',
                label: prevMonthLabel,
                fractionDigits: 2,
              })}
              loading={isLoading}
            />
          </section>

          <section aria-label="得分分布与部门对比" className="grid grid-cols-1 gap-3 lg:grid-cols-2">
            <Chart
              data-testid="chart-score-distribution"
              title="得分分布"
              description="按每 10 分一档统计当月参评人员得分分布"
              option={scoreDistOption}
              loading={isLoading}
              error={errorMessage}
              onRetry={handleRefresh}
              empty={!isLoading && !errorMessage && !scoreDistOption}
              emptyTitle={
                dashboardData?.protected_sections?.includes('distribution') ? '— 小样本保护' : '暂无得分分布数据'
              }
              height={280}
            />
            <Chart
              data-testid="chart-department-comparison"
              title="各部门平均分对比"
              description="按计算时固化主部门统计平均分（由高到低排序）"
              option={deptAvgOption}
              loading={isLoading}
              error={errorMessage}
              onRetry={handleRefresh}
              empty={!isLoading && !errorMessage && !deptAvgOption}
              emptyTitle={
                dashboardData?.protected_sections?.includes('departments') ? '— 小样本保护' : '暂无部门对比数据'
              }
              height={deptChartHeight}
            />
          </section>

          <section aria-label="近 12 个月平均分趋势">
            <Chart
              data-testid="chart-monthly-trend"
              title="近 12 个月平均分趋势"
              description="截至所选月份在当前数据范围内各月当前生效批次的平均分与中位数走势"
              option={monthlyTrendOption}
              loading={isLoading}
              error={errorMessage}
              onRetry={handleRefresh}
              empty={!isLoading && !errorMessage && !monthlyTrendOption}
              emptyTitle={dashboardData?.protected_sections?.includes('trend') ? '— 小样本保护' : '暂无历史趋势数据'}
              height={300}
            />
          </section>
        </>
      )}
    </div>
  )
}
