import { Alert, Button, Card, Skeleton } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Activity, CheckCircle2, Lock, RefreshCw } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  HealthStatusLiteral,
  OpsAlertSeverityLiteral,
  type OpsHealthComponentRead,
  type OpsOpenAlertRead,
} from '@/api/generated/model'
import { hasPermission } from '@/components/common/Can'
import { ProChip, ProRowActions, ProStatusDot } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { OpsDetailModal, type OpsDetailTarget } from '@/features/ops/components/OpsDetailModal'
import {
  OPS_ALERT_SEVERITY_META,
  OPS_HEALTH_STATUS_META,
  OPS_STATUS_FILTER_OPTIONS,
  type OpsStatusFilterValue,
  PLATFORM_OPS_PERMISSIONS,
  resolveOpsCategoryLabel,
  resolveOpsComponentCategoryLabel,
  resolveOpsHealthErrorMessage,
  summarizeComponentKeyMetric,
} from '@/features/ops/constants'
import { getPlatformScopedOpsHealthQueryKey, usePlatformOpsHealthQuery } from '@/features/ops/hooks'
import { formatDateTime, formatNumber, formatPercent } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface PlatformOpsHealthPageProps {
  sessionManager?: SessionManager
}

const EMPTY_COMPONENTS: readonly OpsHealthComponentRead[] = []
const EMPTY_ALERTS: readonly OpsOpenAlertRead[] = []

function matchesStatusFilter(status: HealthStatusLiteral, filter: OpsStatusFilterValue): boolean {
  if (filter === 'all') {
    return true
  }
  if (filter === 'abnormal') {
    return status === HealthStatusLiteral.critical || status === HealthStatusLiteral.warning
  }
  return status === filter
}

function OpsLoadingSkeleton() {
  return (
    <div role="status" aria-label="正在执行平台运维健康巡检" className="flex flex-col gap-4">
      <span className="sr-only">正在执行平台运维健康巡检…</span>
      <div className="grid grid-cols-1 gap-3 @lg:grid-cols-2 @4xl:grid-cols-4">
        {[0, 1, 2, 3].map((idx) => (
          <Card key={idx} className="flex flex-col gap-2 rounded-lg border border-separator bg-surface p-3.5">
            <Skeleton className="h-3.5 w-24 rounded-sm" />
            <Skeleton className="h-7 w-28 rounded-sm" />
            <Skeleton className="h-3.5 w-36 rounded-sm" />
          </Card>
        ))}
      </div>
      <Card className="flex flex-col gap-3 rounded-lg border border-separator bg-surface p-4">
        <Skeleton className="h-4 w-36 rounded-sm" />
        <Skeleton className="h-10 w-full rounded-sm" />
      </Card>
      <Card className="flex flex-col gap-3 rounded-lg border border-separator bg-surface p-4">
        <Skeleton className="h-4 w-40 rounded-sm" />
        {[0, 1, 2, 3, 4].map((idx) => (
          <Skeleton key={idx} className="h-9 w-full rounded-sm" />
        ))}
      </Card>
    </div>
  )
}

export function PlatformOpsHealthPage({ sessionManager = defaultSessionManager }: PlatformOpsHealthPageProps) {
  const queryClient = useQueryClient()
  const session = useStore(sessionManager.store, (state) => state.session)
  const permissions = session?.permissions
  const canReadOps = hasPermission(permissions, PLATFORM_OPS_PERMISSIONS.read)

  const [statusFilter, setStatusFilter] = useState<OpsStatusFilterValue>('all')
  const [detailTarget, setDetailTarget] = useState<OpsDetailTarget | null>(null)

  const healthQuery = usePlatformOpsHealthQuery(sessionManager)
  const report = healthQuery.data?.status === 200 ? healthQuery.data.data : undefined

  const components = report?.components ?? EMPTY_COMPONENTS
  const openAlerts = report?.open_alerts ?? EMPTY_ALERTS

  const counts = useMemo(() => {
    let okCount = 0
    let warningCount = 0
    let criticalCount = 0
    for (const item of components) {
      if (item.status === HealthStatusLiteral.ok) {
        okCount += 1
      } else if (item.status === HealthStatusLiteral.warning) {
        warningCount += 1
      } else {
        criticalCount += 1
      }
    }

    let criticalAlertCount = 0
    let warningAlertCount = 0
    for (const alert of openAlerts) {
      if (alert.severity === OpsAlertSeverityLiteral.critical) {
        criticalAlertCount += 1
      } else {
        warningAlertCount += 1
      }
    }

    return {
      okCount,
      warningCount,
      criticalCount,
      abnormalCount: warningCount + criticalCount,
      okRatio: components.length > 0 ? okCount / components.length : 1,
      criticalAlertCount,
      warningAlertCount,
    }
  }, [components, openAlerts])

  const filteredComponents = useMemo(() => {
    if (statusFilter === 'all') {
      return components
    }
    return components.filter((item) => matchesStatusFilter(item.status, statusFilter))
  }, [components, statusFilter])

  const handleRefresh = async () => {
    await queryClient.invalidateQueries({ queryKey: getPlatformScopedOpsHealthQueryKey() })
    await healthQuery.refetch()
  }

  const alertColumns = useMemo<readonly ProTableColumn<OpsOpenAlertRead>[]>(
    () => [
      {
        id: 'severity',
        header: '级别',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => {
          const meta = OPS_ALERT_SEVERITY_META[row.severity]
          return <ProStatusDot tone={meta.dotTone} label={meta.label} />
        },
      },
      {
        id: 'title',
        header: '告警标题',
        isRowHeader: true,
        cellClassName: 'min-w-[220px] max-w-[340px]',
        cell: (row) => (
          <div className="flex min-w-0 flex-col gap-0.5">
            <span className="truncate text-xs font-medium text-foreground" title={row.title}>
              {row.title}
            </span>
            <span className="truncate font-mono text-xs text-muted" title={row.alert_key}>
              {row.alert_key}
            </span>
          </div>
        ),
      },
      {
        id: 'category',
        header: '所属分类',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => (
          <ProChip tone={OPS_ALERT_SEVERITY_META[row.severity].chipTone}>
            {resolveOpsCategoryLabel(row.category)}
          </ProChip>
        ),
      },
      {
        id: 'first_seen_at',
        header: '首次触发',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (row) => <span className="text-xs text-muted tabular-nums">{formatDateTime(row.first_seen_at)}</span>,
      },
      {
        id: 'last_seen_at',
        header: '最近命中',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (row) => <span className="text-xs text-muted tabular-nums">{formatDateTime(row.last_seen_at)}</span>,
      },
      {
        id: 'last_notified_at',
        header: '最近通知',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (row) => (
          <span className="text-xs text-muted tabular-nums">
            {row.last_notified_at ? formatDateTime(row.last_notified_at) : '未发送'}
          </span>
        ),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (row) => (
          <ProRowActions
            items={[
              {
                key: 'inspect-alert',
                label: '查看详情',
                onPress: () => {
                  setDetailTarget({ kind: 'alert', alert: row })
                },
              },
            ]}
          />
        ),
      },
    ],
    [],
  )

  const componentColumns = useMemo<readonly ProTableColumn<OpsHealthComponentRead>[]>(
    () => [
      {
        id: 'label',
        header: '检查组件',
        isRowHeader: true,
        cellClassName: 'whitespace-nowrap',
        cell: (row) => <span className="text-xs font-medium text-foreground">{row.label}</span>,
      },
      {
        id: 'category',
        header: '所属分类',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => <ProChip tone="default">{resolveOpsComponentCategoryLabel(row.key)}</ProChip>,
      },
      {
        id: 'status',
        header: '健康状态',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => {
          const meta = OPS_HEALTH_STATUS_META[row.status]
          return <ProStatusDot tone={meta.dotTone} label={meta.label} />
        },
      },
      {
        id: 'summary',
        header: '巡检摘要',
        cellClassName: 'min-w-[260px] max-w-[440px]',
        cell: (row) => (
          <span className="block truncate text-xs text-foreground" title={row.summary}>
            {row.summary}
          </span>
        ),
      },
      {
        id: 'key_metric',
        header: '关键观测值',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (row) => <span className="text-xs text-muted tabular-nums">{summarizeComponentKeyMetric(row)}</span>,
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (row) => (
          <ProRowActions
            items={[
              {
                key: 'inspect-metrics',
                label: '查看指标',
                onPress: () => {
                  setDetailTarget({ kind: 'component', component: row })
                },
              },
            ]}
          />
        ),
      },
    ],
    [],
  )

  if (session !== null && !canReadOps) {
    return (
      <Card
        role="region"
        aria-label="无权限访问运维监控"
        data-testid="platform-ops-unauthorized"
        className="rounded-lg border border-separator bg-surface p-10"
      >
        <div className="mx-auto flex max-w-md flex-col items-center gap-3 text-center">
          <span
            aria-hidden="true"
            className="flex size-11 items-center justify-center rounded-md border border-separator bg-surface-secondary text-muted"
          >
            <Lock className="size-5" />
          </span>
          <h1 className="text-base font-semibold text-foreground">无权限访问运维监控</h1>
          <p className="text-sm text-muted">当前平台账号缺少运维健康查看权限，请联系平台超级管理员确认授权配置。</p>
        </div>
      </Card>
    )
  }

  const overallMeta = report ? OPS_HEALTH_STATUS_META[report.overall] : null

  return (
    <div data-testid="platform-ops-health-page" className="flex min-w-0 flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-2.5">
          <span
            aria-hidden="true"
            className="flex size-8 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
          >
            <Activity className="size-4" />
          </span>
          <div className="min-w-0">
            <h1 className="text-base font-semibold text-foreground">运维监控</h1>
            <p className="text-xs text-muted">
              实时巡检平台与租户数据库、异步任务队列、存储磁盘及备份归档状态，并汇总当前未恢复告警。
            </p>
          </div>
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-2.5">
          {report ? (
            <span data-testid="platform-ops-checked-at" className="text-xs text-muted tabular-nums">
              最近检测：{formatDateTime(report.checked_at)}
            </span>
          ) : null}
          <Button
            type="button"
            size="sm"
            variant="outline"
            data-testid="platform-ops-refresh-btn"
            isPending={healthQuery.isFetching}
            onPress={() => {
              void handleRefresh()
            }}
          >
            <RefreshCw className="size-3.5" aria-hidden="true" />
            刷新检测
          </Button>
        </div>
      </div>

      {healthQuery.isLoading && !report ? (
        <OpsLoadingSkeleton />
      ) : healthQuery.isError && !report ? (
        <Alert status="danger" data-testid="platform-ops-error-alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title className="text-xs font-semibold">无法加载平台运维健康状态</Alert.Title>
            <Alert.Description className="text-xs">{resolveOpsHealthErrorMessage(healthQuery.error)}</Alert.Description>
          </Alert.Content>
          <Button
            type="button"
            size="sm"
            variant="outline"
            onPress={() => {
              void handleRefresh()
            }}
          >
            重试检测
          </Button>
        </Alert>
      ) : report && overallMeta ? (
        <>
          {healthQuery.isError ? (
            <Alert status="warning">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title className="text-xs">
                  最新刷新未成功，当前展示最近一次检测快照：{resolveOpsHealthErrorMessage(healthQuery.error)}
                </Alert.Title>
              </Alert.Content>
            </Alert>
          ) : null}

          {/* 顶部 4 列关键运行指标 */}
          <div
            role="region"
            aria-label="运维健康总览指标"
            className="grid grid-cols-1 gap-3 @lg:grid-cols-2 @4xl:grid-cols-4"
          >
            <Card
              data-testid="ops-stat-overall"
              className="flex flex-col gap-1.5 rounded-lg border border-separator bg-surface p-3.5"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs text-muted">整体运行状态</span>
                <ProChip tone={overallMeta.chipTone}>{overallMeta.shortLabel}</ProChip>
              </div>
              <ProStatusDot
                tone={overallMeta.dotTone}
                label={<span className="text-xl font-semibold text-foreground">{overallMeta.label}</span>}
              />
              <span className="text-xs text-muted tabular-nums">
                共覆盖 {formatNumber(components.length)} 项核心巡检组件
              </span>
            </Card>

            <Card
              data-testid="ops-stat-healthy"
              className="flex flex-col gap-1.5 rounded-lg border border-separator bg-surface p-3.5"
            >
              <span className="text-xs text-muted">运行正常组件</span>
              <span className="text-xl font-semibold text-foreground tabular-nums">{formatNumber(counts.okCount)}</span>
              <span className="text-xs text-muted tabular-nums">
                健康占比 {formatPercent(counts.okRatio, { maximumFractionDigits: 0 })}
              </span>
            </Card>

            <Card
              data-testid="ops-stat-abnormal"
              className="flex flex-col gap-1.5 rounded-lg border border-separator bg-surface p-3.5"
            >
              <span className="text-xs text-muted">异常与关注组件</span>
              <span
                className={`text-xl font-semibold tabular-nums ${
                  counts.criticalCount > 0
                    ? 'text-danger-soft-foreground'
                    : counts.warningCount > 0
                      ? 'text-warning-soft-foreground'
                      : 'text-foreground'
                }`}
              >
                {formatNumber(counts.abnormalCount)}
              </span>
              <span className="text-xs text-muted tabular-nums">
                严重 {formatNumber(counts.criticalCount)} 项 · 关注 {formatNumber(counts.warningCount)} 项
              </span>
            </Card>

            <Card
              data-testid="ops-stat-open-alerts"
              className="flex flex-col gap-1.5 rounded-lg border border-separator bg-surface p-3.5"
            >
              <span className="text-xs text-muted">当前未恢复告警</span>
              <span
                className={`text-xl font-semibold tabular-nums ${
                  counts.criticalAlertCount > 0
                    ? 'text-danger-soft-foreground'
                    : counts.warningAlertCount > 0
                      ? 'text-warning-soft-foreground'
                      : 'text-foreground'
                }`}
              >
                {formatNumber(openAlerts.length)}
              </span>
              <span className="text-xs text-muted tabular-nums">
                严重 {formatNumber(counts.criticalAlertCount)} 条 · 关注 {formatNumber(counts.warningAlertCount)} 条
              </span>
            </Card>
          </div>

          {/* 未恢复告警区块 */}
          {openAlerts.length === 0 ? (
            <Card
              data-testid="ops-alerts-empty-card"
              className="flex flex-row flex-wrap items-center justify-between gap-3 rounded-lg border border-separator bg-surface px-4 py-3"
            >
              <div className="flex min-w-0 items-center gap-2.5">
                <CheckCircle2 className="size-4 shrink-0 text-success-soft-foreground" aria-hidden="true" />
                <div className="min-w-0">
                  <h2 className="text-xs font-semibold text-foreground">当前无未恢复告警</h2>
                  <p className="text-xs text-muted">
                    后台周期巡检未发现持续中的未恢复告警；如实时指标刚出现波动，将在下一轮后台巡检去重记录。
                  </p>
                </div>
              </div>
              <ProChip tone="success">零活跃告警</ProChip>
            </Card>
          ) : (
            <div data-testid="ops-open-alerts-section" className="min-w-0">
              <ProTable
                title="当前未恢复告警"
                description="展示平台巡检落库且尚未恢复的活跃告警条目，恢复后由后台巡检自动归档。"
                ariaLabel="当前未恢复告警列表"
                columns={alertColumns}
                data={openAlerts}
                getRowId={(row) => row.id}
                total={openAlerts.length}
                isFetching={healthQuery.isFetching}
                minTableWidthClassName="min-w-[820px]"
                getRowTone={(row) => (row.severity === OpsAlertSeverityLiteral.critical ? 'danger' : 'default')}
              />
            </div>
          )}

          {/* 11 项健康检查组件明细表 */}
          <div data-testid="ops-components-section" className="min-w-0">
            <ProTable
              title="组件健康检查明细"
              description="涵盖平台库与租户库迁移版本一致性、队列积压与卡死作业、任务失败率、存储空间及备份归档新鲜度。"
              ariaLabel="运维健康检查组件列表"
              columns={componentColumns}
              data={filteredComponents}
              getRowId={(row) => row.key}
              total={filteredComponents.length}
              isFetching={healthQuery.isFetching}
              minTableWidthClassName="min-w-[780px]"
              getRowTone={(row) => (row.status === HealthStatusLiteral.critical ? 'danger' : 'default')}
              secondaryActions={
                <div className="w-[148px]">
                  <ProSelect
                    id="ops-component-status-filter"
                    aria-label="按健康状态筛选组件"
                    data-testid="ops-component-status-filter"
                    value={statusFilter}
                    options={OPS_STATUS_FILTER_OPTIONS}
                    onChange={(nextValue) => {
                      setStatusFilter(nextValue as OpsStatusFilterValue)
                    }}
                  />
                </div>
              }
              emptyState={
                <div className="flex flex-col items-center gap-2 py-8 text-center">
                  <p className="text-xs font-medium text-foreground">当前筛选条件下没有匹配的检查组件</p>
                  <p className="text-xs text-muted">可切换回全部状态查看完整巡检清单。</p>
                  {statusFilter !== 'all' ? (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      onPress={() => {
                        setStatusFilter('all')
                      }}
                    >
                      显示全部状态
                    </Button>
                  ) : null}
                </div>
              }
            />
          </div>
        </>
      ) : null}

      <OpsDetailModal
        target={detailTarget}
        onClose={() => {
          setDetailTarget(null)
        }}
      />
    </div>
  )
}
