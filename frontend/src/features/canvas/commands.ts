export type CanvasCommandId =
  | 'undo'
  | 'redo'
  | 'autoLayout'
  | 'fitView'
  | 'save'
  | 'run'
  | 'previewNode'
  | 'configureNode'
  | 'duplicateNode'
  | 'cloneComparisonBranch'
  | 'deleteNode'
  | 'deleteBranch'
  | 'locateNode'
  | 'toggleLibrary'
  | 'toggleInspector'
  | 'toggleDock'
  | 'openCommandPalette'
  | 'openShortcuts'

export interface CanvasCommand {
  id: CanvasCommandId
  label: string
  shortcut?: string
  danger?: boolean
  enabled: boolean
  disabledReason?: string
  run: () => void
}

export type CanvasCommandMap = Record<CanvasCommandId, CanvasCommand>

/**
 * 判断键盘事件是否源自文本输入、代码编辑器或模态对话框内部，避免误触画布快捷键。
 */
export function isEditableShortcutTarget(target: EventTarget | null): boolean {
  if (!(target instanceof Element)) return false
  if (target instanceof HTMLElement && target.isContentEditable) return true
  return Boolean(
    target.closest(
      'input, textarea, select, [contenteditable=""], [contenteditable="true"], .nokey, .monaco-editor, [role="textbox"], [role="combobox"], [role="listbox"], [role="dialog"], [role="alertdialog"]',
    ),
  )
}

export function isMacPlatform(): boolean {
  if (typeof navigator === 'undefined') return false
  return /mac|iphone|ipad|ipod/i.test(navigator.platform || navigator.userAgent)
}

export function formatShortcut(shortcut: string, mac = isMacPlatform()): string {
  if (mac) return shortcut
  return shortcut
    .replaceAll('⌘', 'Ctrl+')
    .replaceAll('⇧', 'Shift+')
    .replaceAll('⌥', 'Alt+')
    .replaceAll('↵', 'Enter')
    .replace(/\+\+/g, '+')
}

export interface ShortcutGroup {
  title: string
  items: ReadonlyArray<{ keys: string; label: string }>
}

export const CANVAS_SHORTCUT_GROUPS: readonly ShortcutGroup[] = [
  {
    title: '画布编辑',
    items: [
      { keys: '⌘K', label: '打开命令面板（快速搜索操作与添加节点）' },
      { keys: '⌘C / ⌘V', label: '复制 / 粘贴选中节点' },
      { keys: 'Delete / Backspace', label: '删除选中节点或连线' },
      { keys: '⇧Delete', label: '删除选中节点及其分支' },
      { keys: '⌘Z', label: '撤销上一步操作' },
      { keys: '⇧⌘Z', label: '重做操作' },
      { keys: 'Esc', label: '取消连线 / 关闭菜单 / 退出全屏专注' },
    ],
  },
  {
    title: '保存与运行',
    items: [
      { keys: '⌘S', label: '保存画布' },
      { keys: '⌘↵', label: '运行画布（草稿态预览当前节点）' },
    ],
  },
  {
    title: '视图与面板',
    items: [
      { keys: '⇧1', label: '适应全部节点' },
      { keys: '⌘B', label: '展开 / 收起左侧节点库' },
      { keys: '⌘I', label: '展开 / 收起右侧属性面板' },
      { keys: '⌘J', label: '展开 / 收起底部结果区' },
      { keys: '?', label: '查看快捷键说明' },
    ],
  },
]
