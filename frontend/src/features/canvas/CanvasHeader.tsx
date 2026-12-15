import { Button, Chip, Popover } from '@heroui/react'
import {
  AlertTriangle,
  ArrowLeft,
  ChevronDown,
  Command,
  Eye,
  FolderOpen,
  GitCompareArrows,
  History,
  Keyboard,
  LayoutDashboard,
  Loader2,
  Lock,
  MessageSquare,
  PanelLeftClose,
  PanelLeftOpen,
  PanelRightClose,
  PanelRightOpen,
  Play,
  Plus,
  Redo2,
  Save,
  Undo2,
  Workflow,
} from 'lucide-react'
import { useId } from 'react'
import type { CanvasItem } from '@/api/generated/model'
import { formatNumber } from '@/lib/format'
import { CANVAS_SHORTCUT_GROUPS, formatShortcut, type CanvasCommandMap } from './commands'
import { Dialog } from './Dialogs'
import { CANVAS_DENSITY_LABELS, type CanvasDensity } from './model'

interface CanvasHeaderProps {
  saved?: CanvasItem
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
  density?: CanvasDensity
  onDensityChange?: (next: CanvasDensity) => void
  compareReadyCount?: number
  onOpenBranchCompare?: () => void
  onOpenVersionHistory?: () => void
  onOpenSubflows?: () => void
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
  onDensityChange,
  compareReadyCount = 0,
  onOpenBranchCompare,
  onOpenVersionHistory,
  onOpenSubflows,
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
            {(['compact', 'standard', 'detailed'] as const).map((mode) => (
              <Button
                key={mode}
                size="sm"
                variant={density === mode ? 'secondary' : 'ghost'}
                className="h-6 px-1.5 text-xs whitespace-nowrap"
                aria-pressed={density === mode}
                data-testid={`density-${mode}`}
                onPress={() => {
                  onDensityChange(mode)
                }}
              >
                {CANVAS_DENSITY_LABELS[mode]}
              </Button>
            ))}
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
