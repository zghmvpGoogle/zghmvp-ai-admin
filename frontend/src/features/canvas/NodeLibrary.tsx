import { Button, Input } from '@heroui/react'
import { useState } from 'react'
import { formatNumber } from '@/lib/format'
import { icons } from './CanvasGraph'
import type { Structure } from './model'
import { allowed, type Catalogue, type Spec } from './schema'

export function NodeLibrary({
  specs,
  info,
  disabled,
  add,
}: {
  specs: Catalogue
  info?: Structure
  disabled: boolean
  add: (spec: Spec) => void
}) {
  const [query, search] = useState('')
  const groups = new Map<string, Spec[]>()
  const keyword = query.trim().toLowerCase()
  let count = 0
  for (const spec of Object.values(specs)) {
    if (spec.privacy === 'source' || spec.deprecated || (spec.author_only && !spec.can_add)) continue
    if (![spec.category, spec.description, spec.label, spec.type].some((s) => s.toLowerCase().includes(keyword)))
      continue
    count++
    const items = groups.get(spec.category) ?? []
    items.push(spec)
    groups.set(spec.category, items)
  }
  return (
    <>
      <div className="mt-2 flex items-center justify-between border-t border-separator pt-3">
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
      <div className="grid max-h-64 min-w-0 content-start gap-3 overflow-y-auto overscroll-contain @min-[620px]:max-h-[min(60dvh,600px)]">
        {!groups.size && (
          <p role="status" className="text-xs text-muted">
            没有匹配的节点
          </p>
        )}
        {Array.from(groups, ([category, items]) => (
          <section key={category} className="grid min-w-0 gap-1">
            <h3 className="text-xs font-medium text-muted">{category}</h3>
            <div className="grid grid-cols-[repeat(auto-fit,minmax(min(160px,100%),1fr))] gap-1">
              {items.map((spec) => {
                const Icon = icons[spec.icon]
                return (
                  <div
                    className="grid min-w-0"
                    key={spec.type}
                    draggable={!disabled && spec.can_add && !!info && allowed(spec, info)}
                    onDragStart={(e) => {
                      e.dataTransfer.setData('application/x-canvas-node', spec.type)
                    }}
                  >
                    <Button
                      aria-label={spec.label}
                      aria-describedby={`desc-${spec.type}`}
                      variant="ghost"
                      className="grid h-auto min-w-0 justify-items-start gap-0.5 px-2 py-1 text-start whitespace-normal"
                      isDisabled={disabled || !spec.can_add || !info || !allowed(spec, info)}
                      onPress={() => {
                        add(spec)
                      }}
                    >
                      <span className="flex items-center gap-2">
                        <Icon size={15} className="text-link" />
                        {spec.label}
                      </span>
                      <span id={`desc-${spec.type}`} className="text-xs font-normal text-muted">
                        {spec.description}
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
