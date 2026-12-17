import { Button, InputGroup } from '@heroui/react'
import { ChevronDown, ChevronRight, PlusCircle, Search, X } from 'lucide-react'
import { useState } from 'react'
import { formatNumber } from '@/lib/format'
import type { Structure } from './model'
import { oocCapabilityHint } from './oocBoundary'
import {
  allowed,
  iconFor,
  incompatibleInputReason,
  isPhase3MlNodeType,
  normalizeCategory,
  PHASE3_ML_NODE_LABELS,
  type Catalogue,
  type Spec,
} from './schema'

const LIBRARY_GROUPS = [
  '数据来源',
  '筛选与整理',
  '数据清洗',
  '组合与关联',
  '汇总与计算',
  '高级分析',
  '复用流程',
  '代码与展示',
] as const

type LibraryGroup = (typeof LIBRARY_GROUPS)[number]

const FILTER_ORGANIZE_TYPES = new Set(['filter', 'split', 'select', 'sort'])
const COMBINE_TYPES = new Set(['join', 'union', 'lookup', 'org_match'])
const CLEAN_STANDARDIZE_TYPES = new Set(['clean', 'standardize', 'drop_empty', 'split_merge_columns'])
const DEFAULT_COLLAPSED_GROUPS = new Set<string>(['数据清洗'])

function libraryGroupOf(spec: Spec): LibraryGroup {
  if (isPhase3MlNodeType(spec.type)) return '高级分析'
  if (spec.type === 'subflow') return '复用流程'
  if (spec.type === 'window_stats') return '汇总与计算'
  if (CLEAN_STANDARDIZE_TYPES.has(spec.type)) return '数据清洗'
  const base = normalizeCategory(spec.category, spec)
  if (base === '数据来源') return '数据来源'
  if (base === '汇总与计算') return '汇总与计算'
  if (base === '高级分析') return '高级分析'
  if (base === '复用流程') return '复用流程'
  if (base === '代码' || base === '输出与展示') return '代码与展示'
  if (FILTER_ORGANIZE_TYPES.has(spec.type)) return '筛选与整理'
  if (COMBINE_TYPES.has(spec.type)) return '组合与关联'
  return '数据清洗'
}

function groupIconColor(group: LibraryGroup, type: string): string {
  if (group === '数据来源') return 'text-[var(--chart-1)]'
  if (group === '筛选与整理' || group === '数据清洗') return 'text-[var(--chart-2)]'
  if (group === '组合与关联') return 'text-[var(--chart-5)]'
  if (group === '汇总与计算') return 'text-[var(--chart-3)]'
  if (group === '高级分析') return 'text-[var(--chart-8)]'
  if (group === '复用流程') return 'text-[var(--chart-7)]'
  if (type === 'sql' || type === 'python') return 'text-[var(--chart-4)]'
  return 'text-[var(--chart-6)]'
}

function libraryLabel(spec: Spec) {
  if (spec.type === 'dataset') return '空白数据源'
  if (isPhase3MlNodeType(spec.type)) return PHASE3_ML_NODE_LABELS[spec.type]
  return spec.label
}

function libraryDescription(spec: Spec) {
  return spec.type === 'dataset' ? '添加尚未绑定数据集的空白数据源节点，稍后双击选择数据集' : spec.description
}

export function NodeLibrary({
  specs,
  disabled,
  add,
  activeInfo,
  headerSlot,
}: {
  specs: Catalogue
  disabled: boolean
  add: (spec: Spec) => void
  activeInfo?: Structure
  headerSlot?: React.ReactNode
}) {
  const [query, setQuery] = useState('')
  const [composing, setComposing] = useState(false)
  const [closed, toggle] = useState<Set<string>>(() => new Set(DEFAULT_COLLAPSED_GROUPS))
  const groups = new Map<LibraryGroup, Spec[]>()
  const keyword = composing ? '' : query.trim().toLowerCase()
  let count = 0
  const sourceOrder = new Map([
    ['dataset', 0],
    ['database_input', 1],
    ['excel', 2],
  ])
  const entries = Object.values(specs).sort((a, b) => {
    const aGroup = libraryGroupOf(a)
    const bGroup = libraryGroupOf(b)
    const aIdx = LIBRARY_GROUPS.indexOf(aGroup)
    const bIdx = LIBRARY_GROUPS.indexOf(bGroup)
    if (aIdx !== bIdx) return aIdx - bIdx
    if (aGroup === '数据来源' && bGroup === '数据来源') {
      return (sourceOrder.get(a.type) ?? 99) - (sourceOrder.get(b.type) ?? 99)
    }
    return 0
  })

  for (const spec of entries) {
    if (spec.deprecated || (spec.author_only && !spec.can_add)) continue
    const group = libraryGroupOf(spec)
    const label = libraryLabel(spec)
    const description = libraryDescription(spec)
    if (
      keyword &&
      ![group, spec.category, description, spec.description, label, spec.label, spec.type].some((s) =>
        s.toLowerCase().includes(keyword),
      )
    )
      continue
    count++
    const items = groups.get(group) ?? []
    items.push(spec)
    groups.set(group, items)
  }

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col gap-2">
      <div className="flex shrink-0 items-center justify-between gap-2">
        <h2 className="text-xs font-semibold text-foreground">节点库</h2>
        <span aria-live="polite" className="text-[11px] text-muted tabular-nums">
          共 {formatNumber(count)} 个
        </span>
      </div>

      <InputGroup className="h-7 shrink-0">
        <InputGroup.Prefix className="border-e-0 pe-1 text-muted">
          <Search size={13} aria-hidden />
        </InputGroup.Prefix>
        <InputGroup.Input
          aria-label="搜索节点"
          placeholder="搜索节点…"
          className="min-w-0 flex-1 text-xs"
          value={query}
          onCompositionStart={() => {
            setComposing(true)
          }}
          onCompositionEnd={(e) => {
            setComposing(false)
            setQuery(e.currentTarget.value)
          }}
          onChange={(e) => {
            setQuery(e.target.value)
          }}
        />
        {query && (
          <InputGroup.Suffix className="border-s-0 ps-0">
            <Button
              size="sm"
              variant="ghost"
              isIconOnly
              className="size-5 min-w-5"
              aria-label="清空节点搜索"
              onPress={() => {
                setQuery('')
              }}
            >
              <X size={12} aria-hidden />
            </Button>
          </InputGroup.Suffix>
        )}
      </InputGroup>

      {headerSlot}

      <div className="grid min-h-0 min-w-0 flex-1 content-start gap-1.5 overflow-y-auto overscroll-contain pe-0.5">
        {!groups.size && (
          <p role="status" className="py-3 text-center text-xs text-muted">
            没有匹配的节点
          </p>
        )}
        {Array.from(groups, ([group, items]) => {
          const expanded = Boolean(keyword) || !closed.has(group)
          return (
            <section key={group} className="grid min-w-0 gap-1">
              <h3>
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-6 w-full min-w-0 justify-start gap-1 px-1 text-[11px] font-medium text-muted"
                  aria-expanded={expanded}
                  isDisabled={!!keyword}
                  onPress={() => {
                    const next = new Set(closed)
                    if (next.has(group)) next.delete(group)
                    else next.add(group)
                    toggle(next)
                  }}
                >
                  {expanded ? <ChevronDown size={12} aria-hidden /> : <ChevronRight size={12} aria-hidden />}
                  <span className="min-w-0 truncate">{group}</span>
                  <span className="ms-auto shrink-0 tabular-nums">{formatNumber(items.length)}</span>
                </Button>
              </h3>
              <div className={`${expanded ? 'grid' : 'hidden'} min-w-0 grid-cols-2 gap-1`}>
                {items.map((spec) => {
                  const Icon = spec.type === 'dataset' ? PlusCircle : iconFor(spec.icon, spec.type)
                  const label = libraryLabel(spec)
                  const description = libraryDescription(spec)
                  const enabled = !disabled && spec.can_add
                  const compatible = !activeInfo || spec.inputs.length === 0 || allowed(spec, activeInfo)
                  const incompatibleReason = !compatible ? incompatibleInputReason(spec, activeInfo) : null
                  const iconColor = groupIconColor(group, spec.type)
                  const oocHint = oocCapabilityHint(spec)
                  const fullDescription = oocHint ? `${description}（${oocHint}）` : description
                  const tooltip = compatible
                    ? `${label}：${fullDescription}`
                    : `${label}：${incompatibleReason ?? description}（可拖放至空白处连接其他分支${oocHint ? `；${oocHint}` : ''}）`
                  return (
                    <div
                      className="min-w-0"
                      key={spec.type}
                      draggable={enabled}
                      title={tooltip}
                      data-ooc-supported={
                        spec.out_of_core_supported === undefined ? undefined : String(spec.out_of_core_supported)
                      }
                      onDragStart={(e) => {
                        e.dataTransfer.setData('application/x-canvas-node', spec.type)
                      }}
                    >
                      <Button
                        aria-label={spec.type === 'dataset' ? '添加空白数据源' : label}
                        aria-describedby={`desc-${spec.type}`}
                        variant="ghost"
                        className={`flex h-[30px] w-full min-w-0 cursor-grab items-center justify-start gap-1.5 rounded-md border bg-surface px-1.5 text-start transition-colors hover:border-accent hover:bg-accent-soft/30 motion-reduce:transition-none ${
                          compatible ? 'border-separator/80' : 'border-dashed border-separator/70 opacity-65'
                        }`}
                        isDisabled={!enabled}
                        onPress={() => {
                          add(spec)
                        }}
                      >
                        <Icon size={13} className={`shrink-0 ${iconColor}`} aria-hidden />
                        <span className="min-w-0 truncate text-xs font-medium text-foreground">{label}</span>
                        <span id={`desc-${spec.type}`} className="sr-only">
                          {fullDescription}
                        </span>
                      </Button>
                    </div>
                  )
                })}
              </div>
            </section>
          )
        })}
      </div>
    </div>
  )
}
