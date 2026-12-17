import { Button, Chip, InputGroup, TextArea } from '@heroui/react'
import { BookOpen, ChevronDown, ChevronUp, Maximize2, Search, Sparkles } from 'lucide-react'
import { useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { FormulaFunctionSpec } from '@/api/generated/model'
import { formatNumber } from '@/lib/format'

export const DEFAULT_FORMULA_FUNCTIONS: readonly FormulaFunctionSpec[] = [
  {
    name: 'if',
    category: '逻辑判断',
    signature: 'if(条件, 成立返回值, 不成立返回值)',
    return_type: '数值 / 文本',
    summary: '按条件分支返回不同数值或表达式结果（与 case 等价）',
    params: [
      { name: '条件', type_label: '比较表达式', description: '例如 价格 > 100 或 is_null(折扣)' },
      { name: '成立返回值', type_label: '表达式', description: '条件为真时返回的列或算式' },
      { name: '不成立返回值', type_label: '表达式', description: '条件为假或空时返回的列或算式' },
    ],
    example: 'if(price > 100, price * 0.9, price)',
    example_result: '价格大于 100 时返回九折价，否则保留原价',
  },
  {
    name: 'case',
    category: '逻辑判断',
    signature: 'case(条件, 成立返回值, 不成立返回值)',
    return_type: '数值 / 文本',
    summary: '条件分支求值，适合在嵌套多条件判断时使用',
    params: [
      { name: '条件', type_label: '比较表达式', description: '支持 ==、!=、>、>=、<、<= 及 is_null' },
      { name: '成立返回值', type_label: '表达式', description: '条件满足时的返回值' },
      { name: '不成立返回值', type_label: '表达式', description: '条件不满足时的回退值，可继续嵌套 case' },
    ],
    example: 'case(score >= 90, 1, case(score >= 60, 0.5, 0))',
    example_result: '90 及以上记 1，60–89 记 0.5，其余记 0',
  },
  {
    name: 'coalesce',
    category: '空值处理',
    signature: 'coalesce(主值, 备选值)',
    return_type: '与输入一致',
    summary: '主值为空（NULL）时返回备选值，否则返回主值',
    params: [
      { name: '主值', type_label: '列或表达式', description: '优先采用的列或计算结果' },
      { name: '备选值', type_label: '列或常量', description: '主值缺失时使用的默认值或替代列' },
    ],
    example: 'coalesce(discount_price, list_price)',
    example_result: '折扣价为空时自动回退使用挂牌价',
  },
  {
    name: 'is_null',
    category: '空值处理',
    signature: 'is_null(列或表达式)',
    return_type: '布尔值',
    summary: '判断指定列或表达式是否为空值（NULL），常配合 if / case 使用',
    params: [{ name: '列或表达式', type_label: '任意类型', description: '待检查是否缺失的列或计算表达式' }],
    example: 'if(is_null(cost), 0, revenue - cost)',
    example_result: '成本为空时返回 0，否则计算毛利',
  },
  {
    name: 'upper',
    category: '文本处理',
    signature: 'upper(文本列)',
    return_type: '文本',
    summary: '将文本列中的英文字母全部转为大写（支持与文本拼接/比较）',
    params: [{ name: '文本列', type_label: '文本', description: '待转大写的文本列或文本表达式' }],
    example: 'upper(channel_code)',
    example_result: '"online" → "ONLINE"',
  },
  {
    name: 'lower',
    category: '文本处理',
    signature: 'lower(文本列)',
    return_type: '文本',
    summary: '将文本列中的英文字母全部转为小写',
    params: [{ name: '文本列', type_label: '文本', description: '待转小写的文本列或文本表达式' }],
    example: 'lower(brand_code)',
    example_result: '"SKU_A" → "sku_a"',
  },
  {
    name: 'length',
    category: '文本处理',
    signature: 'length(文本列)',
    return_type: '整数',
    summary: '计算文本列的字符数（按 Unicode 字符计数）',
    params: [{ name: '文本列', type_label: '文本', description: '待统计长度的文本列或文本表达式' }],
    example: 'length(store_name)',
    example_result: '"华东旗舰店" → 5',
  },
  {
    name: 'year',
    category: '日期提取',
    signature: 'year(日期列)',
    return_type: '整数',
    summary: '从日期或日期时间列中提取 4 位年份',
    params: [{ name: '日期列', type_label: '日期 / 日期时间', description: 'Date 或 Datetime 类型的列' }],
    example: 'year(order_date)',
    example_result: '2026-04-15 → 2026',
  },
  {
    name: 'month',
    category: '日期提取',
    signature: 'month(日期列)',
    return_type: '整数（1–12）',
    summary: '从日期或日期时间列中提取月份（1 至 12）',
    params: [{ name: '日期列', type_label: '日期 / 日期时间', description: 'Date 或 Datetime 类型的列' }],
    example: 'month(order_date)',
    example_result: '2026-04-15 → 4',
  },
]

const CATEGORIES = ['全部', '逻辑判断', '空值处理', '文本处理', '日期提取'] as const
const IDENT_CHAR_RE = /[A-Za-z0-9_\u4e00-\u9fff]/
const IDENT_START_RE = /[A-Za-z_\u4e00-\u9fff]/

export interface ActiveCallContext {
  fnName: string
  argIndex: number
}

export interface CompletionToken {
  prefix: string
  start: number
}

interface CompletionItem {
  key: string
  kind: 'function' | 'column'
  label: string
  detail: string
  summary?: string
  insertText: string
  cursorOffsetFromEnd: number
}

/**
 * 解析光标所在的最内层函数调用及当前参数序号（0-based），跳过字符串字面量内的括号与逗号。
 */
export function findActiveCallContext(formula: string, cursor: number): ActiveCallContext | null {
  const limit = Math.max(0, Math.min(cursor, formula.length))
  const stack: Array<{ fnName: string | null; argIndex: number }> = []
  let quote: string | null = null
  for (let i = 0; i < limit; i += 1) {
    const ch = formula.charAt(i)
    if (quote) {
      if (ch === '\\') {
        i += 1
        continue
      }
      if (ch === quote) quote = null
      continue
    }
    if (ch === '"' || ch === "'") {
      quote = ch
      continue
    }
    if (ch === '(') {
      let end = i
      while (end > 0 && /\s/.test(formula.charAt(end - 1))) end -= 1
      let start = end
      while (start > 0 && IDENT_CHAR_RE.test(formula.charAt(start - 1))) start -= 1
      const ident = formula.slice(start, end)
      stack.push({ fnName: ident && IDENT_START_RE.test(ident.charAt(0)) ? ident.toLowerCase() : null, argIndex: 0 })
      continue
    }
    if (ch === ')') {
      if (stack.length > 0) stack.pop()
      continue
    }
    if (ch === ',' && stack.length > 0) {
      const top = stack[stack.length - 1]
      if (top) top.argIndex += 1
    }
  }
  for (let i = stack.length - 1; i >= 0; i -= 1) {
    const frame = stack[i]
    if (frame?.fnName) {
      return { fnName: frame.fnName, argIndex: frame.argIndex }
    }
  }
  return null
}

/**
 * 提取光标前的标识符前缀用于函数与字段自动补全；若光标位于字符串字面量内部或数字开头则返回 null。
 */
export function findCompletionToken(formula: string, cursor: number): CompletionToken | null {
  const limit = Math.max(0, Math.min(cursor, formula.length))
  let quote: string | null = null
  for (let i = 0; i < limit; i += 1) {
    const ch = formula.charAt(i)
    if (quote) {
      if (ch === '\\') {
        i += 1
        continue
      }
      if (ch === quote) quote = null
      continue
    }
    if (ch === '"' || ch === "'") quote = ch
  }
  if (quote) return null
  let start = limit
  while (start > 0 && IDENT_CHAR_RE.test(formula.charAt(start - 1))) start -= 1
  if (start === limit) return null
  const prefix = formula.slice(start, limit)
  if (!IDENT_START_RE.test(prefix.charAt(0))) return null
  return { prefix, start }
}

export interface FormulaEditorProps {
  label: string
  value: string
  description?: string
  columns: string[]
  functions?: readonly FormulaFunctionSpec[]
  readOnly: boolean
  onChange: (next: string) => void
  onExpandCode?: () => void
}

export function FormulaEditor({
  label,
  value,
  description,
  columns,
  functions,
  readOnly,
  onChange,
  onExpandCode,
}: FormulaEditorProps) {
  const catalog = functions && functions.length > 0 ? functions : DEFAULT_FORMULA_FUNCTIONS
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const listboxId = useId()
  const [cursor, setCursor] = useState(value.length)
  const [focused, setFocused] = useState(false)
  const [composing, setComposing] = useState(false)
  const composingRef = useRef(false)
  const pendingCursorRef = useRef<number | null>(null)
  const [dismissedTokenKey, setDismissedTokenKey] = useState<string | null>(null)
  const [activeIndex, setActiveIndex] = useState(0)
  const [helpOpen, setHelpOpen] = useState(false)
  const [category, setCategory] = useState<(typeof CATEGORIES)[number]>('全部')
  const [helpQuery, setHelpQuery] = useState('')
  const [colQuery, setColQuery] = useState('')

  const token = useMemo(() => (readOnly ? null : findCompletionToken(value, cursor)), [readOnly, value, cursor])
  const tokenKey = token ? `${String(token.start)}:${token.prefix}` : null

  const suggestions = useMemo<CompletionItem[]>(() => {
    if (composing || !token || !focused || tokenKey === dismissedTokenKey) return []
    const needle = token.prefix.toLowerCase()
    const fnMatches: CompletionItem[] = catalog
      .filter((fn) => fn.name.toLowerCase().includes(needle) || fn.summary.toLowerCase().includes(needle))
      .sort((a, b) => {
        const aStarts = a.name.toLowerCase().startsWith(needle) ? 0 : 1
        const bStarts = b.name.toLowerCase().startsWith(needle) ? 0 : 1
        return aStarts - bStarts || a.name.localeCompare(b.name)
      })
      .map((fn) => ({
        key: `fn:${fn.name}`,
        kind: 'function',
        label: fn.name,
        detail: fn.signature,
        summary: fn.summary,
        insertText: `${fn.name}()`,
        cursorOffsetFromEnd: 1,
      }))
    const colMatches: CompletionItem[] = columns
      .filter((col) => col.toLowerCase().includes(needle) && col !== token.prefix)
      .sort((a, b) => {
        const aStarts = a.toLowerCase().startsWith(needle) ? 0 : 1
        const bStarts = b.toLowerCase().startsWith(needle) ? 0 : 1
        return aStarts - bStarts || a.localeCompare(b)
      })
      .slice(0, 8)
      .map((col) => ({
        key: `col:${col}`,
        kind: 'column',
        label: col,
        detail: '可用列',
        insertText: col,
        cursorOffsetFromEnd: 0,
      }))
    return [...fnMatches, ...colMatches].slice(0, 10)
  }, [composing, token, focused, tokenKey, dismissedTokenKey, catalog, columns])

  const boundedActiveIndex = suggestions.length > 0 ? Math.min(activeIndex, suggestions.length - 1) : 0

  const activeCall = useMemo(() => {
    const ctx = findActiveCallContext(value, cursor)
    if (!ctx) return null
    const spec = catalog.find((fn) => fn.name.toLowerCase() === ctx.fnName)
    if (!spec) return null
    return { spec, argIndex: Math.min(ctx.argIndex, spec.params.length - 1) }
  }, [value, cursor, catalog])

  const visibleHelp = useMemo(() => {
    const needle = helpQuery.trim().toLowerCase()
    return catalog.filter((fn) => {
      if (category !== '全部' && fn.category !== category) return false
      if (!needle) return true
      return (
        fn.name.toLowerCase().includes(needle) ||
        fn.summary.toLowerCase().includes(needle) ||
        fn.signature.toLowerCase().includes(needle) ||
        fn.example.toLowerCase().includes(needle)
      )
    })
  }, [catalog, category, helpQuery])

  const visibleCols = useMemo(() => {
    const needle = colQuery.trim().toLowerCase()
    return needle ? columns.filter((c) => c.toLowerCase().includes(needle)) : columns
  }, [columns, colQuery])

  useLayoutEffect(() => {
    const pos = pendingCursorRef.current
    if (pos === null) return
    const el = textareaRef.current
    if (el?.isConnected) {
      if (document.activeElement !== el) el.focus()
      el.setSelectionRange(pos, pos)
    }
    pendingCursorRef.current = null
  }, [value])

  function insertRange(start: number, end: number, insertText: string, cursorOffsetFromEnd = 0) {
    const next = value.slice(0, start) + insertText + value.slice(end)
    if (next.length > 1024) return
    const nextCursor = start + insertText.length - cursorOffsetFromEnd
    pendingCursorRef.current = nextCursor
    onChange(next)
    setCursor(nextCursor)
    setDismissedTokenKey(null)
    setActiveIndex(0)
  }

  function insertAtCursor(insertText: string, cursorOffsetFromEnd = 0) {
    const el = textareaRef.current
    const start = el ? el.selectionStart : cursor
    const end = el ? el.selectionEnd : cursor
    insertRange(start, end, insertText, cursorOffsetFromEnd)
  }

  function applySuggestion(item: CompletionItem) {
    if (!token) return
    insertRange(token.start, cursor, item.insertText, item.cursorOffsetFromEnd)
  }

  const showSuggestions = suggestions.length > 0

  return (
    <div className="grid min-w-0 gap-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs font-medium text-foreground">{label}</span>
        <div className="flex items-center gap-1">
          <Button
            size="sm"
            variant={helpOpen ? 'secondary' : 'ghost'}
            className="h-6 gap-1 px-1.5 text-xs"
            aria-expanded={helpOpen}
            onPress={() => {
              setHelpOpen((prev) => !prev)
            }}
          >
            <BookOpen size={12} aria-hidden />
            函数参考（{formatNumber(catalog.length)}）
            {helpOpen ? <ChevronUp size={12} aria-hidden /> : <ChevronDown size={12} aria-hidden />}
          </Button>
          {onExpandCode && (
            <Button size="sm" variant="ghost" className="h-6 gap-1 px-1.5 text-xs" onPress={onExpandCode}>
              <Maximize2 size={12} aria-hidden />
              展开代码工作室
            </Button>
          )}
        </div>
      </div>

      <div className="relative grid gap-1.5">
        <label className="grid gap-1">
          <span className="sr-only">{label}</span>
          <TextArea
            ref={textareaRef}
            aria-label={label}
            aria-autocomplete="list"
            aria-expanded={showSuggestions}
            aria-controls={showSuggestions ? listboxId : undefined}
            aria-activedescendant={
              showSuggestions && suggestions[boundedActiveIndex]
                ? `${listboxId}-${suggestions[boundedActiveIndex].key}`
                : undefined
            }
            value={value}
            maxLength={1024}
            rows={3}
            readOnly={readOnly}
            spellCheck={false}
            placeholder="输入公式，例如 if(price > 100, price * 0.9, price)，键入函数或列名前缀触发自动补全"
            className="w-full font-mono text-xs"
            onFocus={(event) => {
              setFocused(true)
              if (pendingCursorRef.current !== null) return
              setCursor(event.currentTarget.selectionStart)
            }}
            onBlur={() => {
              // 延迟关闭以允许鼠标点击下拉补全项
              window.setTimeout(() => {
                setFocused(false)
              }, 120)
            }}
            onSelect={(event) => {
              if (pendingCursorRef.current !== null) return
              setCursor(event.currentTarget.selectionStart)
            }}
            onCompositionStart={() => {
              composingRef.current = true
              setComposing(true)
            }}
            onCompositionEnd={(event) => {
              composingRef.current = false
              setComposing(false)
              setCursor(event.currentTarget.selectionStart)
            }}
            onChange={(event) => {
              const nextVal = event.target.value
              const nextPos = event.target.selectionStart
              onChange(nextVal)
              setCursor(nextPos)
              setDismissedTokenKey(null)
              setActiveIndex(0)
            }}
            onKeyDown={(event) => {
              const legacyKeyCode = Reflect.get(event.nativeEvent, 'keyCode')
              if (
                event.nativeEvent.isComposing ||
                composingRef.current ||
                event.key === 'Process' ||
                legacyKeyCode === 229
              ) {
                return
              }
              if (!showSuggestions) return
              if (event.key === 'ArrowDown') {
                event.preventDefault()
                setActiveIndex((prev) => (prev + 1) % suggestions.length)
              } else if (event.key === 'ArrowUp') {
                event.preventDefault()
                setActiveIndex((prev) => (prev - 1 + suggestions.length) % suggestions.length)
              } else if (event.key === 'Enter' || event.key === 'Tab') {
                const picked = suggestions[boundedActiveIndex]
                if (picked) {
                  event.preventDefault()
                  applySuggestion(picked)
                }
              } else if (event.key === 'Escape') {
                event.preventDefault()
                setDismissedTokenKey(tokenKey)
              }
            }}
          />
        </label>

        {showSuggestions && (
          <div
            id={listboxId}
            role="listbox"
            aria-label="公式补全建议"
            className="z-20 max-h-56 overflow-y-auto overscroll-contain rounded-md border border-separator bg-surface p-1 shadow-md"
          >
            {suggestions.map((item, idx) => {
              const selected = idx === boundedActiveIndex
              return (
                <button
                  key={item.key}
                  id={`${listboxId}-${item.key}`}
                  type="button"
                  role="option"
                  aria-selected={selected}
                  onMouseDown={(e) => {
                    e.preventDefault()
                    applySuggestion(item)
                  }}
                  onMouseEnter={() => {
                    setActiveIndex(idx)
                  }}
                  className={`flex w-full flex-col gap-0.5 rounded-sm px-2 py-1.5 text-left text-xs transition-colors motion-reduce:transition-none ${
                    selected
                      ? 'bg-accent-soft text-accent-soft-foreground'
                      : 'text-foreground hover:bg-surface-secondary'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono font-semibold">{item.label}</span>
                    <span className="shrink-0 text-[11px] text-muted">
                      {item.kind === 'function' ? '函数' : '可用列'}
                    </span>
                  </div>
                  <span className="truncate font-mono text-[11px] text-muted">{item.detail}</span>
                  {item.summary && <span className="truncate text-[11px] text-muted">{item.summary}</span>}
                </button>
              )
            })}
          </div>
        )}

        {activeCall && (
          <div
            role="status"
            aria-label="当前函数参数提示"
            data-testid="formula-signature-help"
            className="grid gap-1 rounded-md border border-accent/30 bg-accent-soft/30 px-2.5 py-2 text-xs"
          >
            <div className="flex flex-wrap items-center gap-1 font-mono">
              <span className="font-semibold text-foreground">{activeCall.spec.name}(</span>
              {activeCall.spec.params.map((p, idx) => {
                const isCurrent = idx === activeCall.argIndex
                return (
                  <span key={`${activeCall.spec.name}-${p.name}`} className="inline-flex items-center">
                    <span
                      data-active-param={isCurrent ? 'true' : 'false'}
                      className={
                        isCurrent
                          ? 'rounded-xs bg-accent px-1.5 py-0.5 font-semibold text-accent-foreground'
                          : 'text-muted'
                      }
                    >
                      {p.name}
                    </span>
                    {idx < activeCall.spec.params.length - 1 && <span className="px-0.5 text-muted">,</span>}
                  </span>
                )
              })}
              <span className="font-semibold text-foreground">)</span>
              <span className="ms-1 text-[11px] text-muted">→ {activeCall.spec.return_type}</span>
            </div>
            {activeCall.spec.params[activeCall.argIndex] && (
              <p className="text-[11px] text-foreground/90">
                <span className="font-medium text-accent">
                  当前参数：{activeCall.spec.params[activeCall.argIndex]?.name}（
                  {activeCall.spec.params[activeCall.argIndex]?.type_label}）
                </span>
                {' — '}
                {activeCall.spec.params[activeCall.argIndex]?.description}
              </p>
            )}
          </div>
        )}
      </div>

      {description && <p className="text-xs text-muted">{description}</p>}

      {helpOpen && (
        <section
          aria-label="公式函数参考与示例"
          data-testid="formula-help-panel"
          className="grid gap-2 rounded-md border border-separator bg-surface-secondary/40 p-2.5 text-xs"
        >
          <div className="flex flex-wrap items-center justify-between gap-1.5">
            <div className="flex flex-wrap items-center gap-1">
              {CATEGORIES.map((cat) => (
                <Button
                  key={cat}
                  size="sm"
                  variant={category === cat ? 'primary' : 'ghost'}
                  className="h-6 px-2 text-[11px]"
                  onPress={() => {
                    setCategory(cat)
                  }}
                >
                  {cat}
                </Button>
              ))}
            </div>
            <InputGroup className="h-7 min-w-[140px] flex-1 sm:max-w-[200px]">
              <InputGroup.Prefix className="border-e-0 pe-1 text-muted">
                <Search size={12} aria-hidden />
              </InputGroup.Prefix>
              <InputGroup.Input
                aria-label="搜索公式函数"
                placeholder="搜索函数名或用途…"
                className="min-w-0 flex-1 text-xs"
                value={helpQuery}
                onChange={(e) => {
                  setHelpQuery(e.target.value)
                }}
              />
            </InputGroup>
          </div>

          <div className="grid max-h-60 gap-2 overflow-y-auto overscroll-contain pe-0.5">
            {visibleHelp.map((fn) => (
              <article key={fn.name} className="grid gap-1 rounded-md border border-separator/80 bg-surface p-2">
                <div className="flex flex-wrap items-center justify-between gap-1.5">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-mono font-semibold text-foreground">{fn.signature}</span>
                    <Chip size="sm" variant="soft">
                      {fn.category}
                    </Chip>
                    <span className="text-[11px] text-muted">返回：{fn.return_type}</span>
                  </div>
                  {!readOnly && (
                    <div className="flex items-center gap-1">
                      <Button
                        size="sm"
                        variant="outline"
                        className="h-6 px-2 text-[11px]"
                        onPress={() => {
                          insertAtCursor(`${fn.name}()`, 1)
                        }}
                      >
                        插入函数
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        className="h-6 gap-1 px-2 text-[11px]"
                        onPress={() => {
                          if (!value.trim()) {
                            insertRange(0, value.length, fn.example, 0)
                          } else {
                            insertAtCursor(fn.example, 0)
                          }
                        }}
                      >
                        <Sparkles size={11} aria-hidden />
                        插入示例
                      </Button>
                    </div>
                  )}
                </div>
                <p className="text-[11px] text-muted">{fn.summary}</p>
                <div className="rounded-sm bg-surface-secondary/70 px-2 py-1 font-mono text-[11px] text-foreground">
                  <span>{fn.example}</span>
                  <span className="ms-2 font-sans text-muted">（{fn.example_result}）</span>
                </div>
              </article>
            ))}
            {visibleHelp.length === 0 && <p className="py-2 text-center text-muted">没有匹配的公式函数</p>}
          </div>
        </section>
      )}

      {!readOnly && columns.length > 0 && (
        <div className="grid gap-1.5">
          {columns.length >= 6 && (
            <InputGroup className="h-7">
              <InputGroup.Prefix className="border-e-0 pe-1 text-muted">
                <Search size={13} aria-hidden />
              </InputGroup.Prefix>
              <InputGroup.Input
                aria-label="搜索可用列"
                placeholder="搜索可用列…"
                className="min-w-0 flex-1 text-xs"
                value={colQuery}
                onChange={(e) => {
                  setColQuery(e.target.value)
                }}
              />
            </InputGroup>
          )}
          <div className="flex max-h-28 flex-wrap gap-1 overflow-y-auto overscroll-contain">
            {visibleCols.map((col) => (
              <Button
                key={col}
                size="sm"
                variant="outline"
                className="h-6 px-2 font-mono text-xs"
                onPress={() => {
                  insertAtCursor(col, 0)
                }}
              >
                {col}
              </Button>
            ))}
            {visibleCols.length === 0 && <span className="text-xs text-muted">无匹配列名</span>}
          </div>
        </div>
      )}
    </div>
  )
}
