import { Button, InputGroup, Modal } from '@heroui/react'
import { Command, Plus, Search, X } from 'lucide-react'
import { createElement, useMemo, useState } from 'react'
import { formatShortcut, type CanvasCommandMap } from './commands'
import { iconFor, type Catalogue, type Spec } from './schema'

interface CommandPaletteProps {
  commands: CanvasCommandMap
  specs: Catalogue
  canAddNodes: boolean
  onAddNode: (spec: Spec) => void
  onClose: () => void
}

interface PaletteEntry {
  id: string
  group: '画布命令' | '添加节点'
  label: string
  description?: string
  shortcut?: string
  keywords: string
  icon?: string | null
  nodeType?: string
  run: () => void
}

export function CommandPalette({ commands, specs, canAddNodes, onAddNode, onClose }: CommandPaletteProps) {
  const [query, setQuery] = useState('')
  const [activeIndex, setActiveIndex] = useState(0)

  const entries = useMemo<PaletteEntry[]>(() => {
    const commandEntries: PaletteEntry[] = Object.values(commands)
      .filter((cmd) => cmd.id !== 'openCommandPalette' && cmd.enabled)
      .map((cmd) => ({
        id: `cmd:${cmd.id}`,
        group: '画布命令',
        label: cmd.label,
        shortcut: cmd.shortcut,
        keywords: `${cmd.label} ${cmd.id}`.toLowerCase(),
        run: cmd.run,
      }))

    const nodeEntries: PaletteEntry[] = canAddNodes
      ? Object.values(specs)
          .filter((spec) => spec.can_add && spec.privacy !== 'source')
          .map((spec) => ({
            id: `node:${spec.type}`,
            group: '添加节点',
            label: `添加：${spec.label}`,
            description: spec.description,
            keywords: `${spec.label} ${spec.type} ${spec.category} ${spec.description}`.toLowerCase(),
            icon: spec.icon,
            nodeType: spec.type,
            run: () => {
              onAddNode(spec)
            },
          }))
      : []

    const all = [...commandEntries, ...nodeEntries]
    const needle = query.trim().toLowerCase()
    if (!needle) return all
    return all.filter((entry) => entry.keywords.includes(needle))
  }, [commands, specs, canAddNodes, onAddNode, query])

  const boundedIndex = entries.length > 0 ? Math.min(activeIndex, entries.length - 1) : 0

  const executeEntry = (entry: PaletteEntry | undefined) => {
    if (!entry) return
    onClose()
    entry.run()
  }

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <Modal.Container placement="top" className="p-4 pt-16 sm:p-6 sm:pt-20">
        <Modal.Dialog
          aria-label="画布命令面板"
          className="flex max-h-[min(70dvh,520px)] w-full max-w-[540px] flex-col overflow-hidden rounded-lg border border-separator bg-overlay shadow-overlay"
        >
          <div className="flex items-center gap-2 border-b border-separator px-3 py-2.5">
            <InputGroup className="h-9 flex-1 border-0 bg-transparent shadow-none">
              <InputGroup.Prefix className="border-e-0 pe-1.5 text-muted">
                <Search size={15} aria-hidden />
              </InputGroup.Prefix>
              <InputGroup.Input
                autoFocus
                aria-label="搜索命令或节点"
                placeholder="输入命令或节点名称，例如：自动布局、汇总、SQL…"
                className="min-w-0 flex-1 text-sm"
                value={query}
                onChange={(e) => {
                  setQuery(e.target.value)
                  setActiveIndex(0)
                }}
                onKeyDown={(e) => {
                  if (e.nativeEvent.isComposing) return
                  if (e.key === 'ArrowDown') {
                    e.preventDefault()
                    if (entries.length > 0) setActiveIndex((i) => (i + 1) % entries.length)
                  } else if (e.key === 'ArrowUp') {
                    e.preventDefault()
                    if (entries.length > 0) setActiveIndex((i) => (i - 1 + entries.length) % entries.length)
                  } else if (e.key === 'Enter') {
                    e.preventDefault()
                    executeEntry(entries[boundedIndex])
                  }
                }}
              />
              {query && (
                <InputGroup.Suffix className="border-s-0 ps-0">
                  <Button
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    className="size-6 min-w-6"
                    aria-label="清空搜索"
                    onPress={() => {
                      setQuery('')
                      setActiveIndex(0)
                    }}
                  >
                    <X size={13} aria-hidden />
                  </Button>
                </InputGroup.Suffix>
              )}
            </InputGroup>
            <kbd className="rounded-sm border border-separator bg-surface-secondary px-1.5 py-0.5 font-mono text-[11px] text-muted">
              Esc
            </kbd>
          </div>

          <div
            role="listbox"
            aria-label="匹配命令列表"
            className="min-h-0 flex-1 overflow-y-auto overscroll-contain p-1.5"
          >
            {entries.length === 0 ? (
              <p className="py-8 text-center text-xs text-muted">未找到匹配的命令或节点</p>
            ) : (
              entries.map((entry, idx) => {
                const selected = idx === boundedIndex
                return (
                  <button
                    key={entry.id}
                    type="button"
                    role="option"
                    aria-selected={selected}
                    onMouseEnter={() => {
                      setActiveIndex(idx)
                    }}
                    onClick={() => {
                      executeEntry(entry)
                    }}
                    className={`flex w-full items-center justify-between gap-2 rounded-md px-2.5 py-2 text-start text-xs transition-colors motion-reduce:transition-none ${
                      selected
                        ? 'bg-accent-soft text-accent-soft-foreground'
                        : 'text-foreground hover:bg-surface-secondary'
                    }`}
                  >
                    <div className="flex min-w-0 flex-1 items-center gap-2">
                      {entry.group === '添加节点' ? (
                        createElement(iconFor(entry.icon, entry.nodeType), {
                          size: 14,
                          className: 'shrink-0 text-link',
                          'aria-hidden': true,
                        })
                      ) : (
                        <Command size={13} className="shrink-0 text-muted" aria-hidden />
                      )}
                      <div className="min-w-0 flex-1">
                        <div className="truncate font-medium">{entry.label}</div>
                        {entry.description && (
                          <div className="truncate text-[11px] text-muted">{entry.description}</div>
                        )}
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-1.5">
                      {entry.group === '添加节点' ? (
                        <Plus size={12} className="text-muted" aria-hidden />
                      ) : (
                        entry.shortcut && (
                          <kbd className="rounded-sm border border-separator bg-surface px-1.5 py-0.5 font-mono text-[11px] text-muted">
                            {formatShortcut(entry.shortcut)}
                          </kbd>
                        )
                      )}
                    </div>
                  </button>
                )
              })
            )}
          </div>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
