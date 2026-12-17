import { Alert, Button, Card, Input, Skeleton } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import {
  Activity,
  ArrowRight,
  BarChart3,
  Building2,
  CalendarClock,
  Database,
  FileBarChart2,
  FolderKanban,
  LayoutDashboard,
  Plus,
  RefreshCw,
  Sparkles,
  Upload,
} from 'lucide-react'
import { type SyntheticEvent, useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  getGetTenantWorkspaceOverviewQueryKey,
  useGetTenantWorkspaceOverview,
} from '@/api/generated/react-query/analysis/analysis'
import { ProChip } from '@/components/common/ProChip'
import { REPORT_MODE_LABELS } from '@/features/analysis-deliverables/reports/report-helpers'
import { formatDeliverableError } from '@/features/analysis-deliverables/utils/errors'
import { EMPTY_DISPLAY, formatDateTimeMinute, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import type { SessionManager } from '@/lib/session-manager'

const DATASET_KIND_LABELS: Readonly<Record<string, string>> = {
  file: '导入文件',
  derived: '派生数据集',
  external_query: '外部数据源',
  departments: '部门表',
  employees: '人员表',
}

const TASK_STATUS_TONES: Readonly<Record<string, 'default' | 'accent' | 'warning' | 'success' | 'danger'>> = {
  queued: 'warning',
  pending: 'warning',
  running: 'accent',
  succeeded: 'success',
  failed: 'danger',
  cancelled: 'default',
}

const TASK_STATUS_LABELS: Readonly<Record<string, string>> = {
  queued: '排队中',
  pending: '等待中',
  running: '执行中',
  succeeded: '已完成',
  failed: '失败',
  cancelled: '已取消',
}

export interface TenantWorkspaceOverviewPageProps {
  sessionManager: SessionManager
}

/**
 * 独立租户工作台概览首页（Q51 / BL-032A）。
 *
 * 严格按当前登录用户实时权限展示：
 * - 具备 analysis:canvas:read 时拉取 GET /api/v1/tenant/analysis/workspace/overview，
 *   聚合同租户下当前用户已授权的最近画布、项目、近期数据更新动态、进行中后台任务与最新报告，
 *   并提供自然语言快速提问入口与高频快捷操作；
 * - 缺少分析权限时不发起概览请求（零 403 噪音），按已授权菜单展示精简功能入口；
 * - 零菜单时保留明确无菜单提示卡片。
 */
export function TenantWorkspaceOverviewPage({ sessionManager }: TenantWorkspaceOverviewPageProps) {
  const router = useRouter()
  const session = useStore(sessionManager.store, (state) => state.session)
  const [quickPrompt, setQuickPrompt] = useState('')

  const tenantId = session?.tenant?.tenant_id ?? null
  const tenantName = session?.tenant?.name ?? '单位工作区'
  const employeeName = session?.employee?.display_name ?? session?.account.display_name ?? '成员'
  const permissions: readonly string[] = session?.permissions ?? []
  const menus = useMemo(() => session?.menus ?? [], [session?.menus])

  const canReadAnalysisOverview = permissions.includes('analysis:canvas:read')

  const overviewQuery = useGetTenantWorkspaceOverview({
    query: {
      enabled: Boolean(tenantId) && canReadAnalysisOverview,
      queryKey: withTenantQueryKey(getGetTenantWorkspaceOverviewQueryKey(), tenantId),
    },
  })

  const overview = overviewQuery.data?.status === 200 ? overviewQuery.data.data : null

  const handleQuickPromptSubmit = (event: SyntheticEvent) => {
    event.preventDefault()
    const clean = quickPrompt.trim()
    if (!clean) return
    const firstCanvas = overview?.recent_canvases?.[0]
    if (firstCanvas) {
      void router.navigate({
        href: `/analysis/canvas/${encodeURIComponent(firstCanvas.id)}?prompt=${encodeURIComponent(clean)}`,
      })
      return
    }
    void router.navigate({ href: `/analysis/canvas?prompt=${encodeURIComponent(clean)}` })
  }

  if (!canReadAnalysisOverview) {
    if (menus.length === 0) {
      return (
        <Card data-testid="workspace-empty-menus" className="rounded-lg border border-separator bg-surface p-10">
          <div className="mx-auto flex max-w-md flex-col items-center gap-3 text-center">
            <span
              aria-hidden="true"
              className="flex size-11 items-center justify-center rounded-md border border-separator bg-surface-secondary text-muted"
            >
              <Building2 className="size-5" />
            </span>
            <h1 className="text-base font-semibold text-foreground">当前工作区暂无可用功能菜单</h1>
            <p className="text-sm text-muted">
              您已进入单位工作区，但当前尚未获授可见业务菜单，请联系租户管理员分配角色权限或切换其他工作区。
            </p>
          </div>
        </Card>
      )
    }

    return (
      <div data-testid="workspace-overview-basic" className="flex min-w-0 flex-col gap-4">
        <Card className="flex flex-col gap-2 rounded-lg border border-separator bg-surface p-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h1 className="text-base font-semibold text-foreground">
                欢迎回到 {tenantName}，{employeeName}
              </h1>
              <p className="mt-0.5 text-xs text-muted">以下展示您当前已获授权的常用工作区入口。</p>
            </div>
            <ProChip tone="default">当前账号未开通数据分析画布权限</ProChip>
          </div>
        </Card>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
          {menus.map((menu) => (
            <Card
              key={menu.key}
              className="flex items-center justify-between gap-3 rounded-lg border border-separator bg-surface p-4"
            >
              <div className="min-w-0">
                <p className="truncate text-sm font-semibold text-foreground">{menu.title}</p>
                <p className="mt-0.5 truncate font-mono text-[11px] text-muted">{menu.path}</p>
              </div>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  void router.navigate({ href: menu.path })
                }}
              >
                <span>进入</span>
                <ArrowRight className="size-3.5" aria-hidden="true" />
              </Button>
            </Card>
          ))}
        </div>
      </div>
    )
  }

  const caps = overview?.capabilities
  const counts = overview?.summary_counts
  const recentCanvases = overview?.recent_canvases ?? []
  const projects = overview?.projects ?? []
  const recentDataUpdates = overview?.recent_data_updates ?? []
  const activeTasks = overview?.active_tasks ?? []
  const recentReports = overview?.recent_reports ?? []

  return (
    <div data-testid="tenant-workspace-overview-page" className="flex min-w-0 flex-col gap-4">
      {/* 欢迎头与自然语言快捷提问入口 */}
      <Card className="flex flex-col gap-3.5 rounded-lg border border-separator bg-surface p-4 sm:p-5">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="text-base font-semibold text-foreground">{tenantName} · 分析工作台概览</h1>
              <ProChip tone="accent">{employeeName}</ProChip>
            </div>
            <p className="mt-0.5 text-xs text-muted">
              按您当前实时权限聚合展示最近分析画布、所属项目、数据更新动态、个人进行中后台任务与最新报告。
            </p>
          </div>
          <div className="flex items-center gap-2">
            {overview?.generated_at ? (
              <span className="text-[11px] text-muted tabular-nums">
                更新于 {formatDateTimeMinute(overview.generated_at)}
              </span>
            ) : null}
            <Button
              type="button"
              size="sm"
              variant="outline"
              isPending={overviewQuery.isFetching}
              onPress={() => {
                void overviewQuery.refetch()
              }}
            >
              <RefreshCw className="size-3.5" aria-hidden="true" />
              <span>刷新概览</span>
            </Button>
          </div>
        </div>

        {/* 自然语言快速提问栏 */}
        {caps?.can_use_ai !== false ? (
          <form
            onSubmit={handleQuickPromptSubmit}
            data-testid="workspace-nl-ask-form"
            className="flex flex-col gap-2 sm:flex-row sm:items-center"
          >
            <div className="relative min-w-0 flex-1">
              <Input
                className="w-full"
                aria-label="自然语言快速分析提问"
                value={quickPrompt}
                maxLength={300}
                placeholder="用自然语言快速发起分析提问，例如：对比本季度各渠道毛利率并标出异常波动…"
                onChange={(e) => {
                  setQuickPrompt(e.target.value)
                }}
              />
            </div>
            <Button
              type="submit"
              size="sm"
              variant="primary"
              data-testid="workspace-nl-ask-submit"
              isDisabled={!quickPrompt.trim()}
            >
              <Sparkles className="size-3.5" aria-hidden="true" />
              <span>进入画布发起分析</span>
            </Button>
          </form>
        ) : null}

        {/* 高频快捷入口 */}
        <div className="flex flex-wrap items-center gap-2 border-t border-separator pt-3">
          <span className="text-xs font-medium text-muted">快捷操作：</span>
          {caps?.can_create_canvas !== false ? (
            <Button
              type="button"
              size="sm"
              variant="outline"
              data-testid="workspace-quick-new-canvas"
              onPress={() => {
                void router.navigate({ href: '/analysis/canvas' })
              }}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              <span>新建 / 打开画布</span>
            </Button>
          ) : null}
          {caps?.can_read_datasets ? (
            <Button
              type="button"
              size="sm"
              variant="outline"
              data-testid="workspace-quick-datasets"
              onPress={() => {
                void router.navigate({ href: '/analysis/datasets' })
              }}
            >
              <Upload className="size-3.5" aria-hidden="true" />
              <span>{caps.can_create_dataset ? '导入与管理数据' : '查看受权数据集'}</span>
            </Button>
          ) : null}
          {caps?.can_read_dashboards !== false ? (
            <Button
              type="button"
              size="sm"
              variant="outline"
              data-testid="workspace-quick-dashboards"
              onPress={() => {
                void router.navigate({ href: '/analysis/dashboards' })
              }}
            >
              <LayoutDashboard className="size-3.5" aria-hidden="true" />
              <span>多画布仪表盘</span>
            </Button>
          ) : null}
          {caps?.can_read_reports !== false ? (
            <Button
              type="button"
              size="sm"
              variant="outline"
              data-testid="workspace-quick-reports"
              onPress={() => {
                void router.navigate({ href: '/analysis/reports' })
              }}
            >
              <FileBarChart2 className="size-3.5" aria-hidden="true" />
              <span>协作分析报告</span>
            </Button>
          ) : null}
          <Button
            type="button"
            size="sm"
            variant="outline"
            data-testid="workspace-quick-schedules"
            onPress={() => {
              void router.navigate({ href: '/analysis/schedules' })
            }}
          >
            <CalendarClock className="size-3.5" aria-hidden="true" />
            <span>自动化调度</span>
          </Button>
        </div>
      </Card>

      {overviewQuery.isError ? (
        <Alert status="danger">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>{formatDeliverableError(overviewQuery.error, '加载工作台概览失败，请稍后重试')}</Alert.Title>
          </Alert.Content>
        </Alert>
      ) : null}

      {/* 权限内统计摘要卡 */}
      {overviewQuery.isPending ? (
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
          {Array.from({ length: 5 }).map((_, idx) => (
            <Skeleton key={idx} className="h-20 rounded-lg" />
          ))}
        </div>
      ) : counts ? (
        <section aria-label="工作台资产统计" className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
          <Card
            data-testid="workspace-stat-canvases"
            className="flex flex-col gap-1 rounded-lg border border-separator bg-surface p-3.5"
          >
            <span className="flex items-center gap-1.5 text-xs text-muted">
              <BarChart3 className="size-3.5 text-accent" aria-hidden="true" />
              可见分析画布
            </span>
            <span className="text-xl font-semibold text-foreground tabular-nums">
              {formatNumber(counts.canvas_count)}
            </span>
          </Card>

          <Card
            data-testid="workspace-stat-projects"
            className="flex flex-col gap-1 rounded-lg border border-separator bg-surface p-3.5"
          >
            <span className="flex items-center gap-1.5 text-xs text-muted">
              <FolderKanban className="size-3.5 text-accent" aria-hidden="true" />
              参与分析项目
            </span>
            <span className="text-xl font-semibold text-foreground tabular-nums">
              {formatNumber(counts.project_count)}
            </span>
          </Card>

          <Card
            data-testid="workspace-stat-datasets"
            className="flex flex-col gap-1 rounded-lg border border-separator bg-surface p-3.5"
          >
            <span className="flex items-center gap-1.5 text-xs text-muted">
              <Database className="size-3.5 text-accent" aria-hidden="true" />
              受权数据集
            </span>
            <span className="text-xl font-semibold text-foreground tabular-nums">
              {formatNumber(counts.dataset_count)}
            </span>
          </Card>

          <Card
            data-testid="workspace-stat-tasks"
            className="flex flex-col gap-1 rounded-lg border border-separator bg-surface p-3.5"
          >
            <span className="flex items-center gap-1.5 text-xs text-muted">
              <Activity className="size-3.5 text-warning" aria-hidden="true" />
              进行中任务
            </span>
            <span className="text-xl font-semibold text-foreground tabular-nums">
              {formatNumber(counts.active_task_count)}
            </span>
          </Card>

          <Card
            data-testid="workspace-stat-reports"
            className="flex flex-col gap-1 rounded-lg border border-separator bg-surface p-3.5"
          >
            <span className="flex items-center gap-1.5 text-xs text-muted">
              <FileBarChart2 className="size-3.5 text-accent" aria-hidden="true" />
              可见分析报告
            </span>
            <span className="text-xl font-semibold text-foreground tabular-nums">
              {formatNumber(counts.report_count)}
            </span>
          </Card>
        </section>
      ) : null}

      {/* 主体两列聚合面板 */}
      <div className="grid min-w-0 grid-cols-1 gap-4 lg:grid-cols-2">
        {/* 最近画布 */}
        <Card
          data-testid="workspace-recent-canvases"
          className="flex min-w-0 flex-col gap-2.5 rounded-lg border border-separator bg-surface p-4"
        >
          <div className="flex items-center justify-between border-b border-separator pb-2">
            <h2 className="text-sm font-semibold text-foreground">最近分析画布</h2>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              className="h-6 px-1.5 text-xs text-link"
              onPress={() => {
                void router.navigate({ href: '/analysis/canvas' })
              }}
            >
              全部画布
              <ArrowRight className="size-3" aria-hidden="true" />
            </Button>
          </div>

          {overviewQuery.isPending ? (
            <Skeleton className="h-28 rounded-md" />
          ) : recentCanvases.length === 0 ? (
            <p className="py-6 text-center text-xs text-muted">暂无可见画布，可前往画布中心新建您的首个分析流程。</p>
          ) : (
            <div className="flex flex-col gap-2">
              {recentCanvases.map((canvas) => (
                <button
                  key={canvas.id}
                  type="button"
                  onClick={() => {
                    void router.navigate({ href: `/analysis/canvas/${encodeURIComponent(canvas.id)}` })
                  }}
                  className="flex items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary/50 px-3 py-2 text-left transition-colors hover:bg-surface-secondary focus-visible:outline-2 focus-visible:outline-accent"
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="truncate text-xs font-semibold text-foreground">{canvas.name}</span>
                      <ProChip tone="default">v{formatNumber(canvas.version)}</ProChip>
                      {canvas.is_recipe ? <ProChip tone="accent">配方</ProChip> : null}
                      {canvas.project_name ? <ProChip tone="default">{canvas.project_name}</ProChip> : null}
                    </div>
                    <p className="mt-0.5 text-[11px] text-muted tabular-nums">
                      更新于 {formatDateTimeMinute(canvas.updated_at)}
                    </p>
                  </div>
                  <ArrowRight className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
                </button>
              ))}
            </div>
          )}
        </Card>

        {/* 最新协作报告 */}
        <Card
          data-testid="workspace-recent-reports"
          className="flex min-w-0 flex-col gap-2.5 rounded-lg border border-separator bg-surface p-4"
        >
          <div className="flex items-center justify-between border-b border-separator pb-2">
            <h2 className="text-sm font-semibold text-foreground">最新协作分析报告</h2>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              className="h-6 px-1.5 text-xs text-link"
              onPress={() => {
                void router.navigate({ href: '/analysis/reports' })
              }}
            >
              进入报告中心
              <ArrowRight className="size-3" aria-hidden="true" />
            </Button>
          </div>

          {overviewQuery.isPending ? (
            <Skeleton className="h-28 rounded-md" />
          ) : recentReports.length === 0 ? (
            <p className="py-6 text-center text-xs text-muted">暂无可见分析报告。</p>
          ) : (
            <div className="flex flex-col gap-2">
              {recentReports.map((report) => (
                <button
                  key={report.id}
                  type="button"
                  onClick={() => {
                    void router.navigate({ href: `/analysis/reports?reportId=${encodeURIComponent(report.id)}` })
                  }}
                  className="flex items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary/50 px-3 py-2 text-left transition-colors hover:bg-surface-secondary focus-visible:outline-2 focus-visible:outline-accent"
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="truncate text-xs font-semibold text-foreground">{report.title}</span>
                      <ProChip tone="default">{REPORT_MODE_LABELS[report.mode]}</ProChip>
                      {report.latest_published_version > 0 ? (
                        <ProChip tone="success">已封版 v{formatNumber(report.latest_published_version)}</ProChip>
                      ) : null}
                    </div>
                    <p className="mt-0.5 text-[11px] text-muted tabular-nums">
                      {report.project_name ? `${report.project_name} · ` : ''}
                      更新于 {formatDateTimeMinute(report.updated_at)}
                    </p>
                  </div>
                  <ArrowRight className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
                </button>
              ))}
            </div>
          )}
        </Card>

        {/* 近期数据更新动态 */}
        <Card
          data-testid="workspace-recent-data-updates"
          className="flex min-w-0 flex-col gap-2.5 rounded-lg border border-separator bg-surface p-4"
        >
          <div className="flex items-center justify-between border-b border-separator pb-2">
            <h2 className="text-sm font-semibold text-foreground">近期数据更新动态</h2>
            {caps?.can_read_datasets ? (
              <Button
                type="button"
                size="sm"
                variant="ghost"
                className="h-6 px-1.5 text-xs text-link"
                onPress={() => {
                  void router.navigate({ href: '/analysis/datasets' })
                }}
              >
                数据集管理
                <ArrowRight className="size-3" aria-hidden="true" />
              </Button>
            ) : null}
          </div>

          {overviewQuery.isPending ? (
            <Skeleton className="h-28 rounded-md" />
          ) : recentDataUpdates.length === 0 ? (
            <p className="py-6 text-center text-xs text-muted">暂无近期受权数据集更新记录。</p>
          ) : (
            <div className="flex flex-col gap-2">
              {recentDataUpdates.map((item) => (
                <div
                  key={item.dataset_id}
                  className="flex items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary/50 px-3 py-2"
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="truncate text-xs font-semibold text-foreground">{item.name}</span>
                      <ProChip tone="default">{DATASET_KIND_LABELS[item.kind] ?? item.kind}</ProChip>
                      <ProChip tone="accent">v{formatNumber(item.version)}</ProChip>
                    </div>
                    <p className="mt-0.5 text-[11px] text-muted tabular-nums">
                      {item.project_name ? `${item.project_name} · ` : ''}
                      更新于 {item.updated_at ? formatDateTimeMinute(item.updated_at) : EMPTY_DISPLAY}
                    </p>
                  </div>
                </div>
              ))}
            </div>
          )}
        </Card>

        {/* 进行中后台任务 + 参与分析项目 */}
        <div className="flex min-w-0 flex-col gap-4">
          <Card
            data-testid="workspace-active-tasks"
            className="flex min-w-0 flex-col gap-2.5 rounded-lg border border-separator bg-surface p-4"
          >
            <div className="flex items-center justify-between border-b border-separator pb-2">
              <h2 className="text-sm font-semibold text-foreground">我的进行中后台任务</h2>
              <ProChip tone="default">{formatNumber(activeTasks.length)} 项</ProChip>
            </div>

            {overviewQuery.isPending ? (
              <Skeleton className="h-20 rounded-md" />
            ) : activeTasks.length === 0 ? (
              <p className="py-4 text-center text-xs text-muted">当前无排队或执行中的个人后台任务。</p>
            ) : (
              <div className="flex flex-col gap-2">
                {activeTasks.map((task) => (
                  <div
                    key={task.id}
                    className="flex items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary/50 px-3 py-2 text-xs"
                  >
                    <div className="min-w-0 flex-1">
                      <p className="truncate font-medium text-foreground">{task.title}</p>
                      <p className="mt-0.5 text-[11px] text-muted tabular-nums">
                        创建于 {formatDateTimeMinute(task.created_at)}
                      </p>
                    </div>
                    <div className="flex shrink-0 items-center gap-1.5">
                      {task.progress_percent != null ? (
                        <span className="font-mono text-[11px] text-muted tabular-nums">
                          {formatNumber(task.progress_percent)}%
                        </span>
                      ) : null}
                      <ProChip tone={TASK_STATUS_TONES[task.status] ?? 'default'}>
                        {TASK_STATUS_LABELS[task.status] ?? task.status}
                      </ProChip>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </Card>

          <Card
            data-testid="workspace-projects"
            className="flex min-w-0 flex-col gap-2.5 rounded-lg border border-separator bg-surface p-4"
          >
            <div className="flex items-center justify-between border-b border-separator pb-2">
              <h2 className="text-sm font-semibold text-foreground">我参与的分析项目</h2>
              <ProChip tone="default">{formatNumber(projects.length)} 个</ProChip>
            </div>

            {overviewQuery.isPending ? (
              <Skeleton className="h-20 rounded-md" />
            ) : projects.length === 0 ? (
              <p className="py-4 text-center text-xs text-muted">暂未加入任何分析项目。</p>
            ) : (
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                {projects.map((proj) => (
                  <button
                    key={proj.id}
                    type="button"
                    onClick={() => {
                      void router.navigate({ href: '/analysis/canvas' })
                    }}
                    className="flex flex-col gap-1 rounded-md border border-separator bg-surface-secondary/50 p-2.5 text-left transition-colors hover:bg-surface-secondary focus-visible:outline-2 focus-visible:outline-accent"
                  >
                    <div className="flex items-center justify-between gap-1.5">
                      <span className="truncate text-xs font-semibold text-foreground">{proj.name}</span>
                      <ProChip tone="default">{formatNumber(proj.canvas_count)} 画布</ProChip>
                    </div>
                    {proj.description ? <p className="truncate text-[11px] text-muted">{proj.description}</p> : null}
                  </button>
                ))}
              </div>
            )}
          </Card>
        </div>
      </div>
    </div>
  )
}
