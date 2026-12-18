import { Button } from '@heroui/react'
import { LocateFixed } from 'lucide-react'
import type { Sentence } from '@/api/generated/model'

export function InsightButton({
  insight,
  warning,
  jump,
}: {
  insight: Sentence
  warning: boolean
  jump: (id: string) => void
}) {
  const id = insight.node_ids[0]
  if (!id) return null
  return (
    <Button
      variant="ghost"
      size="sm"
      data-insight
      className={`h-auto min-h-(--ui-control) w-full justify-start gap-1 px-1 py-1 text-start text-xs whitespace-normal tabular-nums ${warning ? 'bg-warning-soft text-warning-soft-foreground' : 'bg-accent-soft text-link'}`}
      aria-label={`定位来源节点，${insight.text}`}
      onPress={() => {
        jump(id)
      }}
    >
      <LocateFixed size={14} className="shrink-0" aria-hidden />
      <span className="line-clamp-2 wrap-anywhere" title={insight.text}>
        {insight.text}
      </span>
    </Button>
  )
}
