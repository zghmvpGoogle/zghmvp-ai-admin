import { Button, Input } from '@heroui/react'
import { ChevronDown, ChevronRight, GripVertical, PlusCircle } from 'lucide-react'
import { useState } from 'react'
import { formatNumber } from '@/lib/format'
import { iconFor, NODE_CATEGORY_ORDER, normalizeCategory, type Catalogue, type Spec } from './schema'

function libraryLabel(spec: Spec) {
  return spec.type === 'dataset' ? '添加空白数据源' : spec.label
}

function libraryDescription(spec: Spec) {
  return spec.type === 'dataset' ? '添加尚未绑定数据集的空白数据源节点，稍后双击选择数据集' : spec.description
}

export function NodeLibrary({
  specs,
  disabled,
  add,
}: {
  specs: Catalogue
  disabled: boolean
  add: (spec: Spec) => void
}) {
  const [query, search] = useState('')
  const [closed, toggle] = useState<Set<string>>(new Set())
  const groups = new Map<string, Spec[]>()
  const keyword = query.trim().toLowerCase()
  let count = 0
  const sourceOrder = new Map([
    ['dataset', 0],
    ['database_input', 1],
    ['excel', 2],
  ])
  const entries = Object.values(specs).sort((a, b) => {
    const aCat = normalizeCategory(a.category, a)
    const bCat = normalizeCategory(b.category, b)
    const aIdx = NODE_CATEGORY_ORDER.indexOf(aCat as (typeof NODE_CATEGORY_ORDER)[number])
    const bIdx = NODE_CATEGORY_ORDER.indexOf(bCat as (typeof NODE_CATEGORY_ORDER)[number])
    if (aIdx !== bIdx) return (aIdx === -1 ? 99 : aIdx) - (bIdx === -1 ? 99 : bIdx)
    if (aCat === '数据来源' && bCat === '数据来源') {
      return (sourceOrder.get(a.type) ?? 99) - (sourceOrder.get(b.type) ?? 99)
    }
    return 0
  })
  for (const spec of entries) {
    if (spec.deprecated || (spec.author_only && !spec.can_add)) continue
    const category = normalizeCategory(spec.category, spec)
    const label = libraryLabel(spec)
    const description = libraryDescription(spec)
    if (
      keyword &&
      ![category, spec.category, description, spec.description, label, spec.label, spec.type].some((s) =>
        s.toLowerCase().includes(keyword),
      )
    )
      continue
    count++
    const items = groups.get(category) ?? []
    items.push(spec)
    groups.set(category, items)
  }
  return (
    <>
      <div className="flex shrink-0 items-center justify-between border-t border-separator pt-2">
        <h2 className="font-semibold">节点库</h2>
        <span aria-live="polite" className="text-xs text-muted tabular-nums">
          共 {formatNumber(count)} 个
        </span>
      </div>
      <Input
        aria-label="搜索节点"
        placeholder="搜索节点"
        className="w-full min-w-0"
        value={query}
        onChange={(e) => {
          search(e.target.value)
        }}
      />
      <div className="grid min-w-0 shrink-0 content-start gap-2">
        {!groups.size && (
          <p role="status" className="text-xs text-muted">
            没有匹配的节点
          </p>
        )}
        {Array.from(groups, ([category, items]) => (
          <section key={category} className="grid min-w-0 gap-1">
            <h3>
              <Button
                variant="ghost"
                size="sm"
                className="w-full min-w-0 justify-start gap-1 px-1 text-xs text-muted"
                aria-expanded={!!keyword || !closed.has(category)}
                isDisabled={!!keyword}
                onPress={() => {
                  const next = new Set(closed)
                  if (next.has(category)) next.delete(category)
                  else next.add(category)
                  toggle(next)
                }}
              >
                {!keyword && closed.has(category) ? (
                  <ChevronRight size={14} aria-hidden />
                ) : (
                  <ChevronDown size={14} aria-hidden />
                )}
                <span className="min-w-0 truncate">{category}</span>
                <span className="ms-auto shrink-0 tabular-nums">{formatNumber(items.length)}</span>
              </Button>
            </h3>
            <div className={`${!keyword && closed.has(category) ? 'hidden' : 'grid'} min-w-0 grid-cols-1 gap-1`}>
              {items.map((spec) => {
                const Icon = spec.type === 'dataset' ? PlusCircle : iconFor(spec.icon, spec.type)
                const label = libraryLabel(spec)
                const description = libraryDescription(spec)
                const enabled = !disabled && spec.can_add
                return (
                  <div
                    className="w-full min-w-0"
                    key={spec.type}
                    draggable={enabled}
                    title={`${label}：${description}`}
                    onDragStart={(e) => {
                      e.dataTransfer.setData('application/x-canvas-node', spec.type)
                    }}
                  >
                    <Button
                      aria-label={label}
                      aria-describedby={`desc-${spec.type}`}
                      variant="ghost"
                      className="grid h-auto w-full min-w-0 cursor-grab grid-cols-[1.5rem_minmax(0,1fr)_1rem] items-center gap-2 px-1.5 py-1.5 text-start"
                      isDisabled={!enabled}
                      onPress={() => {
                        add(spec)
                      }}
                    >
                      <span className="grid size-6 shrink-0 place-items-center rounded-sm bg-accent-soft text-link">
                        <Icon size={15} aria-hidden />
                      </span>
                      <span className="min-w-0 truncate text-sm" title={label}>
                        {label}
                      </span>
                      <GripVertical size={14} className="shrink-0 text-muted" aria-hidden />
                      <span id={`desc-${spec.type}`} className="sr-only">
                        {description}
                      </span>
                    </Button>
                  </div>
                )
              })}
            </div>
          </section>
        ))}
      </div>
    </>
  )
}
