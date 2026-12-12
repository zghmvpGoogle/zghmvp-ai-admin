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

export function ProStatusDot({ tone, label }: { tone: ProStatusTone; label: ReactNode }) {
  return (
    <span className="inline-flex items-center gap-2 text-xs whitespace-nowrap text-foreground">
      <span aria-hidden="true" className={`size-1.5 shrink-0 rounded-full ${STATUS_DOT_CLASSES[tone]}`} />
      <span>{label}</span>
    </span>
  )
}

export function ProChip({
  tone = 'default',
  children,
  className = '',
}: {
  tone?: ProChipColor
  children: ReactNode
  className?: string
}) {
  return (
    <Chip color={tone} size="sm" variant="soft" className={`shrink-0 rounded-sm whitespace-nowrap ${className}`.trim()}>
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
