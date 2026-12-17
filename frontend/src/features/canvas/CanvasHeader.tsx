import { Button, Chip, Popover, Spinner, Switch } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle,
  ArrowLeft,
  ChevronDown,
  ClipboardCheck,
  Command,
  Compass,
  DatabaseZap,
  Eye,
  FolderOpen,
  GitCompareArrows,
  GitMerge,
  History,
  Keyboard,
  LayoutDashboard,
  Loader2,
  Lock,
  Maximize2,
  MessageSquare,
  Minimize2,
  PanelLeftClose,
  PanelLeftOpen,
  PanelRightClose,
  PanelRightOpen,
  Play,
  Plus,
  Redo2,
  RefreshCw,
  Save,
  ShieldCheck,
  Trash2,
  Undo2,
  Users,
  Workflow,
} from 'lucide-react'
import { useId, useMemo, useState } from 'react'
import type { CanvasItem } from '@/api/generated/model'
import {
  getListAnalysisCanvasCacheQueryKey,
  useListAnalysisCanvasCache,
  usePurgeAnalysisCanvasCache,
} from '@/api/generated/react-query/analysis/analysis'
import { formatDateTimeMinute, formatNumber, formatRemainingDuration } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { CANVAS_SHORTCUT_GROUPS, formatShortcut, type CanvasCommandMap } from './commands'
import { Dialog } from './Dialogs'
import {
  CANVAS_DENSITY_LABELS,
  CANVAS_DENSITY_PREFERENCE_LABELS,
  formatAnalysisActionError,
  type CanvasDensity,
  type CanvasDensityPreference,
} from './model'

interface CanvasHeaderProps {
  saved?: CanvasItem
  tenant?: string | null
  collapsed: boolean
  inspectorOpen: boolean
  canToggleLibrary: boolean
  catalogFailed: boolean
  manage: boolean
  editable: boolean
  execute: boolean
  busy: boolean
  dirty: boolean
  corruptedMessage: string
  draftError: string
  draftStatus: string
  draftReady: boolean
  draftUnavailable: boolean
  conflict: boolean
  pendingDraft: boolean
  problemCount: number
  commentCount?: number
  unresolvedCommentCount?: number
  running: boolean
  cancelling: boolean
  runProgress?: { completed: number; total: number }
  density?: CanvasDensityPreference
  effectiveDensity?: CanvasDensity
  onDensityChange?: (next: CanvasDensityPreference) => void
  fullscreen?: boolean
  onToggleFullscreen?: () => void
  compareReadyCount?: number
  onOpenBranchCompare?: () => void
  onOpenVersionHistory?: () => void
  onOpenConflictMerge?: () => void
  onOpenDeliverableReview?: () => void
  onOpenInternalShare?: () => void
  onOpenSubflows?: () => void
  useCache?: boolean
  onUseCacheChange?: (next: boolean) => void
  nodeNames?: ReadonlyMap<string, string>
  onCachePurged?: (purgedCount: number, releasedFileCount: number) => void
  onOpenAutonomousExplore?: () => void
  onOpenModelAccessRecords?: () => void
  commands: CanvasCommandMap
  onToggleLibrary: () => void
  onToggleInspector: () => void
  onOpenComments?: () => void
  onBackToHub?: () => void
  onNew: () => void
  onOpenLibrary: () => void
  onDiscardDraft: () => void
  onLocateFirstProblem: () => void
  onSaveAndRun?: () => void
  onCancelRun: () => void
}

function CanvasCachePopoverBody({
  canvasId,
  tenant,
  canPurgeAll,
  busy,
  useCache,
  onUseCacheChange,
  nodeNames,
  onCachePurged,
}: {
  canvasId: string
  tenant?: string | null
  canPurgeAll: boolean
  busy: boolean
  useCache: boolean
  onUseCacheChange?: (next: boolean) => void
  nodeNames?: ReadonlyMap<string, string>
  onCachePurged?: (purgedCount: number, releasedFileCount: number) => void
}) {
  const queryClient = useQueryClient()
  const [statusMessage, setStatusMessage] = useState('')
  const [errorMessage, setErrorMessage] = useState('')

  const cacheQueryKey = useMemo(
    () => withTenantQueryKey(getListAnalysisCanvasCacheQueryKey(canvasId), tenant ?? null),
    [canvasId, tenant],
  )

  const cacheQuery = useListAnalysisCanvasCache(canvasId, undefined, {
    query: {
      queryKey: cacheQueryKey,
      enabled: Boolean(canvasId),
    },
  })

  const purgeMutation = usePurgeAnalysisCanvasCache()
  const entries = cacheQuery.data?.status === 200 ? (cacheQuery.data.data.items ?? []) : []
  const total = cacheQuery.data?.status === 200 ? cacheQuery.data.data.total : entries.length
  const totalHits = entries.reduce((sum, item) => sum + item.hit_count, 0)

  const handlePurge = async () => {
    setErrorMessage('')
    setStatusMessage('')
    try {
      const res = await purgeMutation.mutateAsync({
        canvasId,
        params: { owner_only: !canPurgeAll },
      })
      if (res.status !== 200) throw new Error('清除画布缓存失败')
      await queryClient.invalidateQueries({ queryKey: cacheQueryKey })
      const msg = `已清除 ${formatNumber(res.data.purged_count)} 条缓存（回收 ${formatNumber(res.data.released_file_count)} 个托管文件）`
      setStatusMessage(msg)
      onCachePurged?.(res.data.purged_count, res.data.released_file_count)
    } catch (error) {
      setErrorMessage(formatAnalysisActionError(error) ?? '清除画布缓存失败，请稍后重试。')
    }
  }

  return (
    <div className="grid gap-2.5 text-xs" data-testid="canvas-cache-popover">
      <div className="flex items-center justify-between gap-2">
        <Popover.Heading className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
          <DatabaseZap size={14} className="text-accent" aria-hidden />
          增量节点缓存
        </Popover.Heading>
        <Button
          size="sm"
          variant="ghost"
          isIconOnly
          className="size-6 min-w-6"
          aria-label="刷新缓存条目"
          isDisabled={cacheQuery.isFetching || purgeMutation.isPending}
          onPress={() => {
            void cacheQuery.refetch()
          }}
        >
          <RefreshCw size={12} className={cacheQuery.isFetching ? 'animate-spin' : ''} aria-hidden />
        </Button>
      </div>

      {onUseCacheChange && (
        <div className="grid gap-1 rounded-md border border-separator bg-surface-secondary/50 p-2">
          <div className="flex items-center justify-between gap-2">
            <span className="font-medium text-foreground">运行时启用增量缓存</span>
            <Switch
              aria-label="启用增量节点缓存"
              data-testid="use-cache-switch"
              isSelected={useCache}
              isDisabled={busy}
              onChange={onUseCacheChange}
            >
              <Switch.Content className="inline-flex items-center gap-1.5 text-[11px] text-foreground">
                <Switch.Control>
                  <Switch.Thumb />
                </Switch.Control>
                <span>{useCache ? '开启' : '关闭'}</span>
              </Switch.Content>
            </Switch>
          </div>
          <p className="text-[11px] leading-relaxed text-muted">
            {useCache
              ? '默认开启：自动复用权限与版本一致的上游节点缓存（含临时表格或涉人明细时自动跳过）。'
              : '已临时关闭：下次运行将携带 use_cache=false 强制全量重算。'}
          </p>
        </div>
      )}

      <div className="flex items-center justify-between gap-2 text-[11px] text-muted tabular-nums">
        <span data-testid="canvas-cache-total">当前有效条目：{formatNumber(total)} 条</span>
        <span>累计命中：{formatNumber(totalHits)} 次</span>
      </div>

      {cacheQuery.isLoading ? (
        <div className="flex items-center justify-center gap-1.5 py-4 text-muted">
          <Spinner size="sm" />
          <span>正在加载缓存条目…</span>
        </div>
      ) : cacheQuery.isError ? (
        <p role="alert" className="rounded-md bg-danger-soft/40 p-2 text-[11px] text-danger-soft-foreground">
          {formatAnalysisActionError(cacheQuery.error) ?? '加载缓存条目失败。'}
        </p>
      ) : entries.length === 0 ? (
        <p className="rounded-md border border-separator/70 bg-surface-secondary/30 p-3 text-center text-[11px] text-muted">
          当前画布暂无有效节点缓存条目。
        </p>
      ) : (
        <ul className="grid max-h-48 gap-1.5 overflow-y-auto overscroll-contain pe-0.5" data-testid="canvas-cache-list">
          {entries.map((entry) => {
            const label = nodeNames?.get(entry.node_id) ?? entry.node_id
            return (
              <li
                key={entry.id}
                className="grid gap-0.5 rounded-md border border-separator/80 bg-surface p-2 text-[11px]"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="truncate font-medium text-foreground" title={`${label} · ${entry.port}`}>
                    {label} · <span className="font-mono text-muted">{entry.port}</span>
                  </span>
                  <Chip size="sm" variant="soft" color="success" className="h-4 shrink-0 px-1 text-[10px] tabular-nums">
                    命中 {formatNumber(entry.hit_count)} 次
                  </Chip>
                </div>
                <div className="flex flex-wrap items-center justify-between gap-1 text-muted tabular-nums">
                  <span>{formatNumber(entry.row_count)} 行</span>
                  <span title={entry.expires_at}>
                    过期：{formatDateTimeMinute(entry.expires_at)}（{formatRemainingDuration(entry.expires_at)}）
                  </span>
                </div>
              </li>
            )
          })}
        </ul>
      )}

      {statusMessage && (
        <p role="status" data-testid="canvas-cache-status" className="text-[11px] text-success-soft-foreground">
          {statusMessage}
        </p>
      )}
      {errorMessage && (
        <p role="alert" className="text-[11px] text-danger">
          {errorMessage}
        </p>
      )}

      <div className="flex items-center justify-between gap-2 border-t border-separator pt-2">
        <span className="text-[11px] text-muted">{canPurgeAll ? '清理范围：整张画布' : '清理范围：本人缓存'}</span>
        <Button
          size="sm"
          variant="danger-soft"
          data-testid="purge-canvas-cache-btn"
          isDisabled={busy || purgeMutation.isPending}
          isPending={purgeMutation.isPending}
          onPress={() => {
            void handlePurge()
          }}
        >
          <Trash2 size={12} aria-hidden />
          清除画布缓存
        </Button>
      </div>
    </div>
  )
}

function HeaderTooltipButton({
  tooltip,
  children,
}: {
  tooltip?: string
  disabled?: boolean
  children: React.ReactElement
}) {
  return (
    <span className="inline-flex" title={tooltip}>
      {children}
    </span>
  )
}

export function CanvasHeader({
  saved,
  tenant,
  collapsed,
  inspectorOpen,
  canToggleLibrary,
  catalogFailed,
  manage,
  editable,
  execute,
  busy,
  dirty,
  corruptedMessage,
  draftError,
  draftStatus,
  draftReady,
  draftUnavailable,
  conflict,
  pendingDraft,
  problemCount,
  commentCount = 0,
  unresolvedCommentCount = 0,
  running,
  cancelling,
  runProgress,
  density = 'standard',
  effectiveDensity,
  onDensityChange,
  fullscreen = false,
  onToggleFullscreen,
  compareReadyCount = 0,
  onOpenBranchCompare,
  onOpenVersionHistory,
  onOpenConflictMerge,
  onOpenDeliverableReview,
  onOpenInternalShare,
  onOpenSubflows,
  useCache = true,
  onUseCacheChange,
  nodeNames,
  onCachePurged,
  onOpenAutonomousExplore,
  onOpenModelAccessRecords,
  commands,
  onToggleLibrary,
  onToggleInspector,
  onOpenComments,
  onBackToHub,
  onNew,
  onOpenLibrary,
  onDiscardDraft,
  onLocateFirstProblem,
  onSaveAndRun,
  onCancelRun,
}: CanvasHeaderProps) {
  const saveReasonId = useId()
  const runReasonId = useId()
  const [cachePopoverOpen, setCachePopoverOpen] = useState(false)

  const statusLabel = corruptedMessage
    ? '定义异常'
    : dirty
      ? draftError
        ? '未同步'
        : draftStatus || '未保存'
      : pendingDraft
        ? '正式版（含未恢复草稿）'
        : saved
          ? `版本 ${formatNumber(saved.version)}`
          : '新建'

  const statusColor: 'danger' | 'warning' | 'accent' | 'default' = corruptedMessage
    ? 'danger'
    : draftError || conflict || draftUnavailable
      ? 'warning'
      : dirty
        ? 'accent'
        : 'default'

  const showDraftPopover = (dirty || conflict || draftUnavailable || pendingDraft) && draftReady && !corruptedMessage
  const showReadOnlyBadge = !editable && !catalogFailed && !corruptedMessage && Boolean(saved)

  return (
    <header className="flex h-11 min-w-0 shrink-0 items-center justify-between gap-2 overflow-x-auto border-b border-separator bg-surface px-3">
      <div className="flex min-w-0 shrink-0 items-center gap-2">
        {onBackToHub && (
          <HeaderTooltipButton tooltip="返回画布列表">
            <Button
              size="sm"
              variant="ghost"
              isIconOnly
              aria-label="返回画布列表"
              isDisabled={busy}
              onPress={onBackToHub}
            >
              <ArrowLeft size={15} aria-hidden />
            </Button>
          </HeaderTooltipButton>
        )}

        {canToggleLibrary && (
          <HeaderTooltipButton
            disabled={catalogFailed}
            tooltip={`${collapsed ? '展开节点库' : '收起节点库'} (${formatShortcut('⌘B')})`}
          >
            <Button
              size="sm"
              variant="ghost"
              isIconOnly
              aria-controls="canvas-library"
              aria-expanded={!collapsed}
              aria-label={collapsed ? '展开节点库' : '收起节点库'}
              isDisabled={catalogFailed}
              onPress={onToggleLibrary}
            >
              {collapsed ? <PanelLeftOpen size={15} aria-hidden /> : <PanelLeftClose size={15} aria-hidden />}
            </Button>
          </HeaderTooltipButton>
        )}

        <h1 className="min-w-0 truncate text-sm font-semibold text-foreground" title={saved?.name ?? '分析画布'}>
          {saved?.name ?? '分析画布'}
        </h1>

        {showDraftPopover ? (
          <Popover>
            <Button size="sm" variant="ghost" className="h-6 shrink-0 px-1.5" aria-label={`画布状态：${statusLabel}`}>
              <Chip size="sm" variant="soft" color={statusColor}>
                {statusLabel}
              </Chip>
            </Button>
            <Popover.Content placement="bottom start" className="w-72">
              <Popover.Dialog className="grid gap-2 p-3 text-xs">
                <Popover.Heading className="text-xs font-semibold text-foreground">
                  {draftUnavailable ? '个人草稿已不可用' : '个人草稿状态'}
                </Popover.Heading>
                <p className="text-muted">
                  {draftUnavailable
                    ? saved
                      ? '个人草稿依赖的数据集或权限已不可用。当前显示正式版本，丢弃草稿不会修改正式版本。'
                      : '个人草稿依赖的数据集或权限已不可用，丢弃草稿后可重新创建画布。'
                    : '个人草稿仅本人可见，正式保存后协作者才能查看更新。'}
                </p>
                <div className="flex justify-end gap-1.5 pt-1">
                  <Button size="sm" variant="danger-soft" isDisabled={busy} onPress={onDiscardDraft}>
                    {draftUnavailable && !saved ? '丢弃草稿并重新开始' : '丢弃个人草稿'}
                  </Button>
                </div>
              </Popover.Dialog>
            </Popover.Content>
          </Popover>
        ) : (
          <Chip size="sm" variant="soft" color={statusColor} className="shrink-0 whitespace-nowrap">
            {statusLabel}
          </Chip>
        )}

        {showReadOnlyBadge && (
          <Chip size="sm" variant="soft" color="default" className="shrink-0 whitespace-nowrap">
            <Lock size={11} className="me-1 inline" aria-hidden />
            只读
          </Chip>
        )}

        {problemCount > 0 && !corruptedMessage && (
          <Button
            size="sm"
            variant="ghost"
            className="h-6 shrink-0 gap-1 px-1.5 text-xs text-warning-soft-foreground"
            onPress={onLocateFirstProblem}
          >
            <AlertTriangle size={13} aria-hidden />
            <span className="tabular-nums">{formatNumber(problemCount)} 个问题</span>
          </Button>
        )}
      </div>

      <div className="flex shrink-0 items-center gap-1">
        {manage && (
          <Button size="sm" variant="ghost" isDisabled={busy} onPress={onNew}>
            <Plus size={14} aria-hidden />
            <span className="hidden sm:inline">新建</span>
          </Button>
        )}
        <Button size="sm" variant="outline" isDisabled={busy} onPress={onOpenLibrary}>
          <FolderOpen size={14} aria-hidden />
          画布与配方
        </Button>

        {onDensityChange && !catalogFailed && !corruptedMessage && (
          <div
            role="group"
            aria-label="节点信息密度"
            data-testid="canvas-density-switcher"
            className="flex shrink-0 items-center gap-0.5 rounded-md border border-separator bg-surface-secondary/50 p-0.5"
          >
            {(['auto', 'compact', 'standard', 'detailed'] as const).map((mode) => {
              const activeAutoTier = effectiveDensity ?? 'standard'
              const autoLabel =
                mode === 'auto'
                  ? `自动（当前：${CANVAS_DENSITY_LABELS[activeAutoTier]}）`
                  : CANVAS_DENSITY_PREFERENCE_LABELS[mode]
              return (
                <HeaderTooltipButton
                  key={mode}
                  tooltip={
                    mode === 'auto'
                      ? `按缩放自动切换密度（当前：${CANVAS_DENSITY_LABELS[activeAutoTier]}），点选其他档位将保持手动优先`
                      : `固定节点信息密度为${CANVAS_DENSITY_PREFERENCE_LABELS[mode]}`
                  }
                >
                  <Button
                    size="sm"
                    variant={density === mode ? 'secondary' : 'ghost'}
                    className="h-6 px-1.5 text-xs whitespace-nowrap"
                    aria-pressed={density === mode}
                    aria-label={mode === 'auto' ? autoLabel : undefined}
                    data-testid={`density-${mode}`}
                    onPress={() => {
                      onDensityChange(mode)
                    }}
                  >
                    {CANVAS_DENSITY_PREFERENCE_LABELS[mode]}
                  </Button>
                </HeaderTooltipButton>
              )
            })}
          </div>
        )}

        {onOpenSubflows && !catalogFailed && !corruptedMessage && (
          <HeaderTooltipButton tooltip="浏览、创建或插入可复用参数化子流程">
            <Button
              size="sm"
              variant="ghost"
              className="h-7 gap-1 px-2 text-xs"
              isDisabled={busy}
              aria-label="管理子流程"
              onPress={onOpenSubflows}
            >
              <Workflow size={14} aria-hidden />
              <span className="hidden xl:inline">子流程</span>
            </Button>
          </HeaderTooltipButton>
        )}

        {onOpenBranchCompare && !catalogFailed && !corruptedMessage && (
          <HeaderTooltipButton tooltip="并排对比两个已计算节点端口的列结构、行数与数值差值">
            <Button
              size="sm"
              variant="ghost"
              className="h-7 gap-1 px-2 text-xs"
              isDisabled={busy}
              aria-label="分支对比"
              onPress={onOpenBranchCompare}
            >
              <GitCompareArrows size={14} aria-hidden />
              <span className="hidden xl:inline">分支对比</span>
              {compareReadyCount >= 2 && (
                <Chip size="sm" variant="soft" color="accent" className="h-4 px-1 text-[10px] tabular-nums">
                  {formatNumber(compareReadyCount)}
                </Chip>
              )}
            </Button>
          </HeaderTooltipButton>
        )}

        {saved && onOpenVersionHistory && !catalogFailed && !corruptedMessage && (
          <HeaderTooltipButton tooltip="查看不可变历史版本、双版本差异与安全回滚">
            <Button
              size="sm"
              variant="ghost"
              className="h-7 gap-1 px-2 text-xs"
              isDisabled={busy}
              aria-label="版本历史"
              onPress={onOpenVersionHistory}
            >
              <History size={14} aria-hidden />
              <span className="hidden xl:inline">版本历史</span>
            </Button>
          </HeaderTooltipButton>
        )}

        {saved && editable && manage && onOpenConflictMerge && !catalogFailed && !corruptedMessage && (
          <HeaderTooltipButton tooltip="基于历史基线版本预览并解决多端协作三方冲突">
            <Button
              size="sm"
              variant={conflict ? 'secondary' : 'ghost'}
              className="h-7 gap-1 px-2 text-xs"
              isDisabled={busy}
              aria-label="冲突合并"
              data-testid="open-conflict-merge-btn"
              onPress={onOpenConflictMerge}
            >
              <GitMerge size={14} aria-hidden />
              <span className="hidden xl:inline">冲突合并</span>
            </Button>
          </HeaderTooltipButton>
        )}

        {saved && onOpenDeliverableReview && !catalogFailed && !corruptedMessage && (
          <HeaderTooltipButton tooltip="提交或处理当前分析画布的双人成果审核">
            <Button
              size="sm"
              variant="ghost"
              className="h-7 gap-1 px-2 text-xs"
              isDisabled={busy}
              aria-label="成果审核"
              data-testid="open-canvas-review-btn"
              onPress={onOpenDeliverableReview}
            >
              <ClipboardCheck size={14} aria-hidden />
              <span className="hidden xl:inline">成果审核</span>
            </Button>
          </HeaderTooltipButton>
        )}

        {saved && onOpenInternalShare && !catalogFailed && !corruptedMessage && (
          <HeaderTooltipButton tooltip="按员工、部门、角色或项目细粒度配置该画布的内部分享边界">
            <Button
              size="sm"
              variant="ghost"
              className="h-7 gap-1 px-2 text-xs"
              isDisabled={busy}
              aria-label="内部分享"
              data-testid="open-canvas-internal-share-btn"
              onPress={onOpenInternalShare}
            >
              <Users size={14} aria-hidden />
              <span className="hidden xl:inline">内部分享</span>
            </Button>
          </HeaderTooltipButton>
        )}

        {saved && execute && !catalogFailed && !corruptedMessage && (
          <Popover isOpen={cachePopoverOpen} onOpenChange={setCachePopoverOpen}>
            <Button
              size="sm"
              variant={useCache ? 'ghost' : 'secondary'}
              className="h-7 gap-1 px-2 text-xs"
              isDisabled={busy}
              aria-label="节点缓存"
              data-testid="canvas-cache-trigger"
            >
              <DatabaseZap size={14} aria-hidden />
              <span className="hidden xl:inline">节点缓存</span>
              {!useCache && (
                <Chip size="sm" variant="soft" color="warning" className="h-4 px-1 text-[10px]">
                  重算
                </Chip>
              )}
            </Button>
            <Popover.Content placement="bottom end" className="w-[340px] max-w-[calc(100vw-24px)]">
              <Popover.Dialog className="p-3">
                {cachePopoverOpen && (
                  <CanvasCachePopoverBody
                    canvasId={saved.id}
                    tenant={tenant}
                    canPurgeAll={manage && saved.can_edit}
                    busy={busy || running}
                    useCache={useCache}
                    onUseCacheChange={onUseCacheChange}
                    nodeNames={nodeNames}
                    onCachePurged={onCachePurged}
                  />
                )}
              </Popover.Dialog>
            </Popover.Content>
          </Popover>
        )}

        {saved && onOpenAutonomousExplore && !catalogFailed && !corruptedMessage && (
          <HeaderTooltipButton tooltip="在隔离工作副本中发起有界自主 AI 探索或查看主动洞察">
            <Button
              size="sm"
              variant="ghost"
              className="h-7 gap-1 px-2 text-xs"
              isDisabled={busy}
              aria-label="自主探索"
              data-testid="open-autonomous-explore-btn"
              onPress={onOpenAutonomousExplore}
            >
              <Compass size={14} className="text-accent" aria-hidden />
              <span className="hidden lg:inline">自主探索</span>
            </Button>
          </HeaderTooltipButton>
        )}

        {saved && onOpenModelAccessRecords && !catalogFailed && !corruptedMessage && (
          <HeaderTooltipButton tooltip="受权查看当前画布与任务的模型访问记录、主备切换与拦截重验依据">
            <Button
              size="sm"
              variant="ghost"
              className="h-7 gap-1 px-2 text-xs"
              isDisabled={busy}
              aria-label="模型访问记录"
              data-testid="open-model-access-records-btn"
              onPress={onOpenModelAccessRecords}
            >
              <ShieldCheck size={14} aria-hidden />
              <span className="hidden xl:inline">访问记录</span>
            </Button>
          </HeaderTooltipButton>
        )}

        {editable && !catalogFailed && (
          <>
            <span className="mx-0.5 h-4 w-px bg-separator" aria-hidden />
            <HeaderTooltipButton disabled={!commands.undo.enabled} tooltip={`撤销 (${formatShortcut('⌘Z')})`}>
              <Button
                size="sm"
                variant="ghost"
                isIconOnly
                aria-label="撤销"
                isDisabled={!commands.undo.enabled}
                onPress={commands.undo.run}
              >
                <Undo2 size={15} aria-hidden />
              </Button>
            </HeaderTooltipButton>
            <HeaderTooltipButton disabled={!commands.redo.enabled} tooltip={`重做 (${formatShortcut('⇧⌘Z')})`}>
              <Button
                size="sm"
                variant="ghost"
                isIconOnly
                aria-label="重做"
                isDisabled={!commands.redo.enabled}
                onPress={commands.redo.run}
              >
                <Redo2 size={15} aria-hidden />
              </Button>
            </HeaderTooltipButton>
            <HeaderTooltipButton disabled={!commands.autoLayout.enabled} tooltip="一键自动整理节点布局">
              <Button
                size="sm"
                variant="ghost"
                isDisabled={!commands.autoLayout.enabled}
                onPress={commands.autoLayout.run}
              >
                <LayoutDashboard size={14} aria-hidden />
                <span className="hidden md:inline">自动布局</span>
              </Button>
            </HeaderTooltipButton>
            <HeaderTooltipButton
              disabled={!commands.save.enabled}
              tooltip={
                commands.save.disabledReason
                  ? `保存不可用：${commands.save.disabledReason}`
                  : `保存画布 (${formatShortcut('⌘S')})`
              }
            >
              <Button
                size="sm"
                variant={dirty ? 'secondary' : 'outline'}
                isDisabled={!commands.save.enabled}
                aria-describedby={commands.save.disabledReason ? saveReasonId : undefined}
                onPress={commands.save.run}
              >
                <Save size={14} aria-hidden />
                保存画布
              </Button>
            </HeaderTooltipButton>
          </>
        )}

        {running && runProgress && runProgress.total > 0 && (
          <Chip size="sm" variant="soft" color="accent" className="gap-1 whitespace-nowrap tabular-nums">
            <Loader2 size={12} className="animate-spin motion-reduce:animate-none" aria-hidden />
            运行中 {formatNumber(runProgress.completed)}/{formatNumber(runProgress.total)}
          </Chip>
        )}

        {running ? (
          <HeaderTooltipButton tooltip="取消本次运行">
            <Button size="sm" variant="outline" onPress={onCancelRun}>
              取消运行
            </Button>
          </HeaderTooltipButton>
        ) : cancelling ? (
          <HeaderTooltipButton tooltip="正在取消上一次运行，请稍候">
            <Button size="sm" variant="outline" isDisabled isPending aria-describedby={runReasonId}>
              正在取消…
            </Button>
          </HeaderTooltipButton>
        ) : (
          execute &&
          !catalogFailed &&
          (dirty && commands.previewNode.enabled ? (
            <HeaderTooltipButton tooltip={`按当前草稿预览选中节点 (${formatShortcut('⌘↵')})`}>
              <Button size="sm" variant="primary" aria-label="预览当前节点" onPress={commands.previewNode.run}>
                <Eye size={14} aria-hidden />
                <span>预览当前节点</span>
              </Button>
            </HeaderTooltipButton>
          ) : (
            <HeaderTooltipButton
              tooltip={
                commands.run.disabledReason
                  ? `运行不可用：${commands.run.disabledReason}`
                  : `运行已保存正式画布 (${formatShortcut('⌘↵')})`
              }
            >
              <Button
                size="sm"
                variant="primary"
                isDisabled={!commands.run.enabled}
                aria-describedby={commands.run.disabledReason ? runReasonId : undefined}
                onPress={commands.run.run}
              >
                <Play size={14} aria-hidden />
                运行画布
              </Button>
            </HeaderTooltipButton>
          ))
        )}

        {!running &&
          !cancelling &&
          execute &&
          !catalogFailed &&
          dirty &&
          editable &&
          onSaveAndRun &&
          commands.save.enabled && (
            <Popover>
              <Button size="sm" variant="secondary" isIconOnly aria-label="更多运行选项">
                <ChevronDown size={14} aria-hidden />
              </Button>
              <Popover.Content placement="bottom end" className="w-56">
                <Popover.Dialog className="grid gap-1.5 p-2 text-xs">
                  <Button size="sm" variant="ghost" className="justify-start" onPress={onSaveAndRun}>
                    <Play size={13} aria-hidden />
                    保存并运行正式版
                  </Button>
                  <p className="px-2 text-[11px] text-muted">草稿变更仅本人可见，正式运行前需先保存为正式版本。</p>
                </Popover.Dialog>
              </Popover.Content>
            </Popover>
          )}

        {saved && onOpenComments && !catalogFailed && !corruptedMessage && (
          <HeaderTooltipButton
            tooltip={
              unresolvedCommentCount > 0
                ? `节点评论（${formatNumber(unresolvedCommentCount)} 条待处理）`
                : `节点评论（共 ${formatNumber(commentCount)} 条）`
            }
          >
            <Button
              size="sm"
              variant="ghost"
              className="h-7 gap-1 px-2 text-xs"
              aria-label="打开节点评论"
              onPress={onOpenComments}
            >
              <MessageSquare size={14} aria-hidden />
              <span className="hidden lg:inline">评论</span>
              {(unresolvedCommentCount > 0 || commentCount > 0) && (
                <Chip
                  size="sm"
                  variant="soft"
                  color={unresolvedCommentCount > 0 ? 'warning' : 'default'}
                  className="h-4 px-1 text-[10px] tabular-nums"
                >
                  {formatNumber(unresolvedCommentCount > 0 ? unresolvedCommentCount : commentCount)}
                </Chip>
              )}
            </Button>
          </HeaderTooltipButton>
        )}

        <HeaderTooltipButton tooltip={`命令面板 (${formatShortcut('⌘K')})`}>
          <Button
            size="sm"
            variant="ghost"
            isIconOnly
            aria-label="打开命令面板"
            isDisabled={!commands.openCommandPalette.enabled}
            onPress={commands.openCommandPalette.run}
          >
            <Command size={15} aria-hidden />
          </Button>
        </HeaderTooltipButton>

        <HeaderTooltipButton tooltip={`${inspectorOpen ? '收起属性面板' : '展开属性面板'} (${formatShortcut('⌘I')})`}>
          <Button
            size="sm"
            variant={inspectorOpen ? 'secondary' : 'ghost'}
            isIconOnly
            aria-controls="canvas-inspector"
            aria-expanded={inspectorOpen}
            aria-label={inspectorOpen ? '收起属性面板' : '展开属性面板'}
            isDisabled={!commands.toggleInspector.enabled}
            onPress={onToggleInspector}
          >
            {inspectorOpen ? <PanelRightClose size={15} aria-hidden /> : <PanelRightOpen size={15} aria-hidden />}
          </Button>
        </HeaderTooltipButton>

        {onToggleFullscreen && (
          <HeaderTooltipButton tooltip={fullscreen ? '退出全屏专注 (Esc)' : '进入全屏专注 (Esc 退出)'}>
            <Button
              size="sm"
              variant={fullscreen ? 'secondary' : 'ghost'}
              isIconOnly
              aria-pressed={fullscreen}
              aria-label={fullscreen ? '退出全屏专注' : '进入全屏专注'}
              data-testid="canvas-fullscreen-toggle"
              onPress={onToggleFullscreen}
            >
              {fullscreen ? <Minimize2 size={15} aria-hidden /> : <Maximize2 size={15} aria-hidden />}
            </Button>
          </HeaderTooltipButton>
        )}

        <HeaderTooltipButton tooltip="快捷键说明 (?)">
          <Button size="sm" variant="ghost" isIconOnly aria-label="快捷键说明" onPress={commands.openShortcuts.run}>
            <Keyboard size={15} aria-hidden />
          </Button>
        </HeaderTooltipButton>
      </div>

      {!catalogFailed && commands.save.disabledReason && (
        <span id={saveReasonId} className="sr-only">
          保存不可用：{commands.save.disabledReason}
        </span>
      )}
      {!catalogFailed && commands.run.disabledReason && (
        <span id={runReasonId} className="sr-only">
          运行不可用：{commands.run.disabledReason}
        </span>
      )}
    </header>
  )
}

export function ShortcutsDialog({ close }: { close: () => void }) {
  return (
    <Dialog title="画布快捷键" close={close}>
      <div className="grid gap-4 text-sm">
        {CANVAS_SHORTCUT_GROUPS.map((group) => (
          <section key={group.title} className="grid gap-1.5">
            <h3 className="text-xs font-semibold text-muted">{group.title}</h3>
            <div className="grid gap-1 rounded-md border border-separator bg-surface-secondary/40 p-2">
              {group.items.map((item) => (
                <div key={item.keys} className="flex items-center justify-between gap-3 py-1">
                  <span className="text-foreground">{item.label}</span>
                  <kbd className="rounded-sm border border-separator bg-surface px-1.5 py-0.5 font-mono text-xs text-muted">
                    {formatShortcut(item.keys)}
                  </kbd>
                </div>
              ))}
            </div>
          </section>
        ))}
      </div>
    </Dialog>
  )
}
