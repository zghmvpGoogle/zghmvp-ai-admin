import { Button, Card } from '@heroui/react'
import { ChevronDown, ChevronUp, RotateCcw, Search } from 'lucide-react'
import { type ReactNode, type SyntheticEvent, useRef, useState } from 'react'

export interface QueryFilterItem {
  key: string
  label: ReactNode
  htmlFor?: string
  content: ReactNode
  className?: string
}

export interface QueryFilterProps {
  items: readonly QueryFilterItem[]
  defaultVisibleCount?: number
  isSubmitting?: boolean
  onSearch: () => void
  onReset: () => void
  /** 右侧预留自然语言筛选入口（未接入 AI 时不渲染，默认为空） */
  aiEntrySlot?: ReactNode
  ariaLabel?: string
}

export function QueryFilter({
  items,
  defaultVisibleCount = 4,
  isSubmitting = false,
  onSearch,
  onReset,
  aiEntrySlot = null,
  ariaLabel = '列表条件筛选',
}: QueryFilterProps) {
  const [expanded, setExpanded] = useState(false)
  const isComposingRef = useRef(false)

  const hasOverflow = items.length > defaultVisibleCount
  const visibleItems = hasOverflow && !expanded ? items.slice(0, defaultVisibleCount) : items

  const handleSubmit = (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (isComposingRef.current) {
      return
    }
    onSearch()
  }

  return (
    <Card className="rounded-lg border border-separator bg-surface p-0">
      <Card.Content className="px-4 py-3">
        <form
          aria-label={ariaLabel}
          onSubmit={handleSubmit}
          onCompositionStart={() => {
            isComposingRef.current = true
          }}
          onCompositionEnd={() => {
            isComposingRef.current = false
          }}
          className="flex flex-wrap items-end justify-between gap-3"
        >
          <div className="flex min-w-0 flex-1 basis-60 flex-wrap items-end gap-3">
            {visibleItems.map((item) => (
              <div
                key={item.key}
                className={`flex w-full max-w-full min-w-0 flex-col gap-1 sm:w-auto sm:min-w-[160px] ${item.className ?? ''}`.trim()}
              >
                <label htmlFor={item.htmlFor} className="text-xs font-medium text-muted">
                  {item.label}
                </label>
                <div className="min-h-8 [&>input]:w-full">{item.content}</div>
              </div>
            ))}
          </div>

          <div className="flex max-w-full flex-wrap items-center gap-2">
            {hasOverflow ? (
              <Button
                type="button"
                size="sm"
                variant="ghost"
                className="text-link"
                aria-expanded={expanded}
                onPress={() => {
                  setExpanded((prev) => !prev)
                }}
              >
                {expanded ? (
                  <>
                    收起
                    <ChevronUp className="size-3.5" aria-hidden="true" />
                  </>
                ) : (
                  <>
                    展开
                    <ChevronDown className="size-3.5" aria-hidden="true" />
                  </>
                )}
              </Button>
            ) : null}

            <Button type="submit" size="sm" variant="primary" isDisabled={isSubmitting}>
              <Search className="size-3.5" aria-hidden="true" />
              查询
            </Button>

            <Button
              type="button"
              size="sm"
              variant="outline"
              isDisabled={isSubmitting}
              onPress={() => {
                onReset()
              }}
            >
              <RotateCcw className="size-3.5" aria-hidden="true" />
              重置
            </Button>

            {aiEntrySlot}
          </div>
        </form>
      </Card.Content>
    </Card>
  )
}
