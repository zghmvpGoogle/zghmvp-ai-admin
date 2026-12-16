import { Button, Chip } from '@heroui/react'
import type { ReactNode } from 'react'

import { EMPTY_DISPLAY } from '@/lib/format'

export type ProStatusTone = 'success' | 'warning' | 'danger' | 'accent' | 'muted'
export type ProChipColor = 'accent' | 'success' | 'warning' | 'danger' | 'default'

export interface ProRowActionItem {
  key: string
  label: string
  tone?: 'link' | 'danger'
  disabled?: boolean
  onPress: () => void
}

const STATUS_DOT_CLASSES: Readonly<Record<ProStatusTone, string>> = {
  success: 'bg-success',
  warning: 'bg-warning',
  danger: 'bg-danger',
  accent: 'bg-accent',
  muted: 'bg-muted',
}

const CHIP_DEFAULT_DOT_TONE: Readonly<Record<ProChipColor, ProStatusTone>> = {
  accent: 'accent',
  success: 'success',
  warning: 'warning',
  danger: 'danger',
  default: 'muted',
}

function hasVisibleLabel(label: ReactNode): boolean {
  if (label === null || label === undefined || typeof label === 'boolean') {
    return false
  }
  if (typeof label === 'string') {
    return label.trim().length > 0
  }
  return true
}

export function ProStatusDot({ tone, label }: { tone: ProStatusTone; label?: ReactNode }) {
  const showLabel = hasVisibleLabel(label)
  return (
    <span
      className={`inline-flex items-center text-xs whitespace-nowrap text-foreground ${showLabel ? 'gap-2' : ''}`.trim()}
    >
      <span aria-hidden="true" className={`size-1.5 shrink-0 rounded-full ${STATUS_DOT_CLASSES[tone]}`} />
      {showLabel ? <span>{label}</span> : null}
    </span>
  )
}

export function ProChip({
  tone = 'default',
  dot,
  children,
  className = '',
}: {
  tone?: ProChipColor
  dot?: boolean | ProStatusTone
  children: ReactNode
  className?: string
}) {
  const dotTone = dot === true ? CHIP_DEFAULT_DOT_TONE[tone] : dot || null
  return (
    <Chip
      color={tone}
      size="sm"
      variant="soft"
      className={`shrink-0 rounded-sm whitespace-nowrap ${dotTone ? 'gap-1.5' : ''} ${className}`.trim()}
    >
      {dotTone ? (
        <span aria-hidden="true" className={`size-1.5 shrink-0 rounded-full ${STATUS_DOT_CLASSES[dotTone]}`} />
      ) : null}
      <Chip.Label>{children}</Chip.Label>
    </Chip>
  )
}

export function ProRowActions({ items }: { items: readonly ProRowActionItem[] }) {
  if (items.length === 0) {
    return <span className="text-xs whitespace-nowrap text-muted">{EMPTY_DISPLAY}</span>
  }

  return (
    <div className="inline-flex flex-nowrap items-center gap-1 whitespace-nowrap @lg:gap-1.5">
      {items.map((item) => (
        <Button
          key={item.key}
          size="sm"
          variant="ghost"
          isDisabled={item.disabled}
          className={`shrink-0 px-1 whitespace-nowrap @lg:px-2 ${item.tone === 'danger' ? 'text-danger' : 'text-link'}`}
          onPress={item.onPress}
        >
          {item.label}
        </Button>
      ))}
    </div>
  )
}
