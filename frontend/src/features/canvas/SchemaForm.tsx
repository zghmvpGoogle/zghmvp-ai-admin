import { Button, InputGroup, TextArea } from '@heroui/react'
import { Maximize2, Search, X } from 'lucide-react'
import { useRef, useState } from 'react'
import { z } from 'zod'
import type { DatasetItem, Parameter } from '@/api/generated/model'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect } from '@/components/common/ProSelect'
import { formatNumber } from '@/lib/format'
import { PythonEditor, SqlEditor } from './CodeEditor'
import { Choice, Text } from './Dialogs'
import { parameterLabels } from './model'
import {
  formatDataType,
  initialValues,
  input,
  matches,
  resolveFieldSchema,
  rowFields,
  type Fields,
  type Inputs,
  type Spec,
  type Values,
} from './schema'

interface Props {
  spec: Spec
  fields: Fields
  values: Values
  inputs: Inputs
  dataset?: DatasetItem
  datasetOptions?: DatasetItem[]
  kind: Parameter['kind']
  setKind: (kind: Parameter['kind']) => void
  change: (values: Values) => void
  readOnly: boolean
  pivotWarning?: string
  invalidFields?: string[]
  onExpandCode?: () => void
}
const tableRows = z.array(z.record(z.string(), z.unknown()))
const mapping = z.record(z.string(), z.string())

function ColumnsPicker({
  label,
  choices,
  selected,
  personal,
  readOnly,
  onChange,
}: {
  label: string
  choices: string[]
  selected: string[]
  personal: boolean
  readOnly: boolean
  onChange: (next: string[]) => void
}) {
  const [query, setQuery] = useState('')
  const showTools = choices.length >= 6
  const needle = query.trim().toLowerCase()
  const visible = needle ? choices.filter((c) => c.toLowerCase().includes(needle)) : choices

  const applySelection = (next: string[]) => {
    onChange(personal ? ['department_name', ...next.filter((v) => choices.includes(v))] : next)
  }

  return (
    <div className="grid gap-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs font-medium text-foreground">{label}</span>
        {showTools && !readOnly && (
          <div className="flex items-center gap-1">
            <Button
              size="sm"
              variant="ghost"
              className="h-6 px-1.5 text-xs"
              onPress={() => {
                applySelection([...new Set([...selected, ...visible])])
              }}
            >
              全选
            </Button>
            <Button
              size="sm"
              variant="ghost"
              className="h-6 px-1.5 text-xs"
              onPress={() => {
                const toggled = visible.filter((c) => !selected.includes(c))
                const rest = selected.filter((c) => !visible.includes(c))
                applySelection([...rest, ...toggled])
              }}
            >
              反选
            </Button>
            <Button
              size="sm"
              variant="ghost"
              className="h-6 px-1.5 text-xs"
              onPress={() => {
                applySelection(selected.filter((c) => !visible.includes(c)))
              }}
            >
              清空
            </Button>
          </div>
        )}
      </div>
      {showTools && (
        <InputGroup className="h-7">
          <InputGroup.Prefix className="border-e-0 pe-1 text-muted">
            <Search size={13} aria-hidden />
          </InputGroup.Prefix>
          <InputGroup.Input
            aria-label={`搜索${label}`}
            placeholder="搜索列名…"
            className="min-w-0 flex-1 text-xs"
            value={query}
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
                className="size-6 min-w-6"
                aria-label="清空列搜索"
                onPress={() => {
                  setQuery('')
                }}
              >
                <X size={12} aria-hidden />
              </Button>
            </InputGroup.Suffix>
          )}
        </InputGroup>
      )}
      <div className="flex max-h-48 flex-wrap gap-x-3 gap-y-2 overflow-y-auto overscroll-contain">
        {visible.map((c) => (
          <ProCheckbox
            key={c}
            label={c}
            disabled={readOnly}
            checked={selected.includes(c)}
            className="break-all"
            onChange={(checked) => {
              const next = checked ? [...selected, c] : selected.filter((v) => v !== c)
              applySelection(next)
            }}
          />
        ))}
        {visible.length === 0 && <p className="text-xs text-muted">无匹配列</p>}
      </div>
    </div>
  )
}

function MappingPicker({
  allColumns,
  columns,
  readOnly,
  onChange,
}: {
  allColumns: string[]
  columns: Record<string, string>
  readOnly: boolean
  onChange: (next: Record<string, string>) => void
}) {
  const [query, setQuery] = useState('')
  const showTools = allColumns.length >= 6
  const needle = query.trim().toLowerCase()
  const visible = needle ? allColumns.filter((c) => c.toLowerCase().includes(needle)) : allColumns

  return (
    <div className="grid min-w-0 gap-2">
      {showTools && (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <InputGroup className="h-7 min-w-36 flex-1">
            <InputGroup.Prefix className="border-e-0 pe-1 text-muted">
              <Search size={13} aria-hidden />
            </InputGroup.Prefix>
            <InputGroup.Input
              aria-label="搜索可选列"
              placeholder="搜索列名…"
              className="min-w-0 flex-1 text-xs"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value)
              }}
            />
          </InputGroup>
          {!readOnly && (
            <div className="flex items-center gap-1">
              <Button
                size="sm"
                variant="ghost"
                className="h-6 px-1.5 text-xs"
                onPress={() => {
                  const next = { ...columns }
                  for (const c of visible) if (!Object.hasOwn(next, c)) next[c] = c
                  onChange(next)
                }}
              >
                全选
              </Button>
              <Button
                size="sm"
                variant="ghost"
                className="h-6 px-1.5 text-xs"
                onPress={() => {
                  const visibleSet = new Set(visible)
                  const kept = Object.entries(columns).filter(([name]) => !visibleSet.has(name))
                  const added = visible.filter((c) => !Object.hasOwn(columns, c)).map((c) => [c, c] as const)
                  onChange(Object.fromEntries([...kept, ...added]))
                }}
              >
                反选
              </Button>
            </div>
          )}
        </div>
      )}
      <div className="grid max-h-60 min-w-0 gap-2 overflow-y-auto overscroll-contain">
        {visible.map((c) => (
          <div key={c} className="grid min-w-0 items-center gap-2 sm:grid-cols-2">
            <ProCheckbox
              label={c}
              disabled={readOnly}
              className="break-all"
              checked={Object.hasOwn(columns, c)}
              onChange={(checked) => {
                onChange(
                  checked
                    ? { ...columns, [c]: c }
                    : Object.fromEntries(Object.entries(columns).filter(([name]) => name !== c)),
                )
              }}
            />
            {typeof columns[c] === 'string' && (
              <Text
                label="改为"
                value={columns[c]}
                disabled={readOnly}
                change={(v) => {
                  onChange({ ...columns, [c]: v })
                }}
              />
            )}
          </div>
        ))}
        {visible.length === 0 && <p className="text-xs text-muted">无匹配列</p>}
      </div>
    </div>
  )
}

function FormulaFieldPills({ names, onInsert }: { names: string[]; onInsert: (name: string) => void }) {
  const [query, setQuery] = useState('')
  const showSearch = names.length >= 6
  const needle = query.trim().toLowerCase()
  const visible = needle ? names.filter((n) => n.toLowerCase().includes(needle)) : names
  return (
    <div className="grid gap-1.5">
      {showSearch && (
        <InputGroup className="h-7">
          <InputGroup.Prefix className="border-e-0 pe-1 text-muted">
            <Search size={13} aria-hidden />
          </InputGroup.Prefix>
          <InputGroup.Input
            aria-label="搜索可插入字段"
            placeholder="搜索可插入字段…"
            className="min-w-0 flex-1 text-xs"
            value={query}
            onChange={(e) => {
              setQuery(e.target.value)
            }}
          />
        </InputGroup>
      )}
      <div className="flex flex-wrap gap-1" role="group" aria-label="插入字段">
        {visible.map((name) => (
          <Button
            size="sm"
            variant="secondary"
            key={name}
            onPress={() => {
              onInsert(name)
            }}
          >
            {name}
          </Button>
        ))}
        {visible.length === 0 && <span className="text-xs text-muted">无匹配字段</span>}
      </div>
    </div>
  )
}

export function SchemaForm(props: Props) {
  const { spec, fields, values, inputs, dataset, kind, setKind, change, readOnly, pivotWarning } = props
  const expression = useRef<HTMLTextAreaElement>(null)
  return Object.entries(fields).map(([key, f]) => {
    const s = f['x-port'] ? input(f, inputs) : inputs.main
    if (
      f['x-hidden'] ||
      (f['x-requires-person'] && !s.personal) ||
      (f['x-visible-if'] && !matches(f['x-visible-if'], values))
    )
      return null
    const label = f.title
    const value = values[key] ?? f.default
    const text = typeof value === 'string' ? value : ''
    function set(next: unknown) {
      const updated = { ...values, [key]: next }
      // 条件控件切换时一并清除失效的列引用和字面量。
      for (const [name, dependent] of Object.entries(fields)) {
        if (dependent['x-column'] === key && dependent['x-literal']) {
          updated[name] = dependent['x-initial']
          updated[dependent['x-literal']] = null
          setKind(s.measures.includes(String(next)) ? 'number' : 'dimension')
        }
        if (!dependent['x-visible-if'] || !(key in dependent['x-visible-if'])) continue
        if (!matches(dependent['x-visible-if'], updated)) updated[name] = dependent.default
        else if (dependent['x-widget'] === 'column') {
          const source = input(dependent, inputs)
          const available = source[dependent['x-role'] ?? 'columns']
          const existing = updated[name]
          const stillValid = typeof existing === 'string' && available.includes(existing)
          if (!stillValid) {
            updated[name] = !source.personal && matches(dependent['x-all-rows-if'], updated) ? null : available[0]
          }
        }
      }
      change(updated)
    }
    const render = () => {
      switch (f['x-widget']) {
        case 'excel_columns': {
          const cols =
            value && typeof value === 'object' && !Array.isArray(value)
              ? Object.entries(value as Record<string, unknown>).filter(
                  (entry): entry is [string, 'dimension' | 'measure'] =>
                    entry[1] === 'dimension' || entry[1] === 'measure',
                )
              : []
          return (
            <div key={key} className="grid min-w-0 gap-1.5">
              <span className="text-xs font-medium text-foreground">
                {label}（{formatNumber(cols.length)} 列）
              </span>
              {cols.length > 0 ? (
                <div className="flex max-h-36 flex-wrap gap-1 overflow-y-auto rounded-md border border-separator/80 bg-surface-secondary/30 p-2">
                  {cols.map(([colName, kind]) => (
                    <span
                      key={colName}
                      className="inline-flex items-center gap-1 rounded-sm border border-separator bg-surface px-1.5 py-0.5 text-[11px] text-foreground"
                    >
                      <span
                        aria-hidden="true"
                        className="size-1.5 shrink-0 rounded-full"
                        style={{ background: kind === 'measure' ? 'var(--chart-3)' : 'var(--chart-1)' }}
                      />
                      <span className="max-w-36 truncate">{colName}</span>
                      <span className="text-[10px] text-muted">{kind === 'measure' ? '度量' : '维度'}</span>
                    </span>
                  ))}
                </div>
              ) : (
                <p className="text-xs text-muted">尚未挂载本地表格，请在下方选择 .xlsx / .csv 文件自动识别列结构。</p>
              )}
            </div>
          )
        }
        case 'dataset':
          return (
            <div key={key} className="grid min-w-0 gap-2">
              {props.datasetOptions && !readOnly && (
                <ProSelect
                  label={label}
                  searchable
                  placeholder="选择数据集"
                  value={text}
                  options={props.datasetOptions.map((d) => ({ value: d.id, label: d.name }))}
                  onChange={set}
                />
              )}
              {dataset && (
                <p className="break-all">
                  {dataset.name} · {formatNumber(Object.keys(dataset.columns).length)} 列
                </p>
              )}
            </div>
          )
        case 'column': {
          const resolvedCol = resolveFieldSchema(spec, f)
          const columns = s[f['x-role'] ?? 'columns']
          const all = !s.personal && matches(f['x-all-rows-if'], values)
          const stale = !!text && !columns.includes(text)
          if (!columns.length && !stale && f['x-role'] === 'dimensions') return <p key={key}>{label} · 全部汇总</p>
          return (
            <div key={key} className="grid min-w-0 gap-1.5">
              <ProSelect
                label={label}
                searchable
                disabled={readOnly}
                value={text}
                options={[
                  ...(stale ? [{ value: text, label: `${text}（上游已移除）` }] : []),
                  ...(all
                    ? [{ value: '', label: '全部行' }]
                    : resolvedCol.nullable
                      ? [{ value: '', label: '不指定' }]
                      : []),
                  ...columns.map((c) => ({
                    value: c,
                    label: c,
                    description: formatDataType(s.types?.[c]) || undefined,
                  })),
                ]}
                onChange={(v) => {
                  set(v || null)
                }}
              />
              {stale && (
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-danger/40 bg-danger-soft/30 px-2.5 py-1.5 text-xs text-danger">
                  <span role="alert">列「{text}」在上游已删除或改名，请重新选择。</span>
                  {!readOnly && (
                    <Button
                      size="sm"
                      variant="ghost"
                      className="h-auto px-2 py-0.5 text-xs text-danger"
                      onPress={() => {
                        set(all ? null : (columns[0] ?? null))
                      }}
                    >
                      清理失效列
                    </Button>
                  )}
                </div>
              )}
            </div>
          )
        }
        case 'columns': {
          const choices = s.personal ? s.dimensions.filter((c) => c !== 'department_name') : s[f['x-role'] ?? 'columns']
          const selected = z.array(z.string()).parse(value ?? [])
          const validSet = new Set(s.personal ? ['department_name', ...choices] : choices)
          const staleColumns = selected.filter((c) => !validSet.has(c))
          if (s.personal && !choices.length && !staleColumns.length) return <p key={key}>仅按部门汇总</p>
          return (
            <div key={key} className="grid gap-2">
              <ColumnsPicker
                label={s.personal ? '按主部门汇总，可附加部门标签' : label}
                choices={choices}
                selected={selected}
                personal={s.personal}
                readOnly={readOnly}
                onChange={set}
              />
              {staleColumns.length > 0 && (
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-danger/40 bg-danger-soft/30 px-2.5 py-1.5 text-xs text-danger">
                  <span role="alert">已选列「{staleColumns.join('、')}」在上游已移除或改名。</span>
                  {!readOnly && (
                    <Button
                      size="sm"
                      variant="ghost"
                      className="h-auto px-2 py-0.5 text-xs text-danger"
                      onPress={() => {
                        const cleaned = selected.filter((c) => validSet.has(c))
                        set(s.personal ? ['department_name', ...cleaned.filter((v) => choices.includes(v))] : cleaned)
                      }}
                    >
                      清理失效列
                    </Button>
                  )}
                </div>
              )}
            </div>
          )
        }
        case 'mapping': {
          const columns = mapping.parse(value ?? {})
          const staleKeys = Object.keys(columns).filter((c) => !s.columns.includes(c))
          return (
            <div key={key} className="grid min-w-0 gap-2">
              {staleKeys.length > 0 && (
                <div className="grid gap-2 rounded-md border border-danger/40 bg-danger-soft/30 p-2.5 text-xs text-danger">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span role="alert">以下映射源列在上游已删除或改名（{formatNumber(staleKeys.length)} 项）：</span>
                    {!readOnly && (
                      <Button
                        size="sm"
                        variant="ghost"
                        className="h-auto px-2 py-0.5 text-xs text-danger"
                        onPress={() => {
                          set(Object.fromEntries(Object.entries(columns).filter(([name]) => s.columns.includes(name))))
                        }}
                      >
                        清理全部失效列
                      </Button>
                    )}
                  </div>
                  <div className="grid gap-1">
                    {staleKeys.map((staleKey) => (
                      <div key={staleKey} className="flex items-center justify-between gap-2">
                        <span className="truncate">
                          {staleKey} → {columns[staleKey]}（上游已移除）
                        </span>
                        {!readOnly && (
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-auto shrink-0 px-2 py-0.5 text-xs text-danger"
                            onPress={() => {
                              set(Object.fromEntries(Object.entries(columns).filter(([name]) => name !== staleKey)))
                            }}
                          >
                            移除
                          </Button>
                        )}
                      </div>
                    ))}
                  </div>
                </div>
              )}
              <MappingPicker allColumns={s.columns} columns={columns} readOnly={readOnly} onChange={set} />
            </div>
          )
        }
        case 'table': {
          const rows = tableRows.parse(value)
          const children = rowFields(spec, f)
          return (
            <div key={key} className="grid min-w-0 gap-2">
              {rows.map((row, i) => (
                <div key={i} className="grid min-w-0 gap-2 rounded-md border border-separator p-2 sm:grid-cols-2">
                  <SchemaForm
                    {...props}
                    fields={children}
                    values={row}
                    change={(next) => {
                      set(rows.map((r, j) => (i === j ? next : r)))
                    }}
                  />
                  {rows.length > (f.minItems ?? 0) && (
                    <Button
                      className="self-end"
                      variant="ghost"
                      isDisabled={readOnly}
                      onPress={() => {
                        set(rows.filter((_, j) => i !== j))
                      }}
                    >
                      移除{label}
                    </Button>
                  )}
                </div>
              ))}
              <Button
                variant="outline"
                isDisabled={readOnly || (f.maxItems !== undefined && rows.length >= f.maxItems)}
                onPress={() => {
                  const usedNames = new Set<string>()
                  if (Array.isArray(values.groups)) {
                    for (const g of values.groups) if (typeof g === 'string') usedNames.add(g)
                  }
                  for (const existing of rows) {
                    if (typeof existing.alias === 'string' && existing.alias) usedNames.add(existing.alias)
                  }
                  const nextRow = initialValues(spec, children, dataset, inputs, rows.length)
                  if (typeof nextRow.alias === 'string') {
                    const aliasField = children.alias
                    const baseAlias =
                      typeof aliasField?.['x-initial'] === 'string'
                        ? aliasField['x-initial']
                        : typeof aliasField?.default === 'string'
                          ? aliasField.default
                          : nextRow.alias.replace(/_\d+$/, '')
                    let candidate = baseAlias
                    let seq = 2
                    while (usedNames.has(candidate)) {
                      candidate = `${baseAlias}_${String(seq)}`
                      seq += 1
                    }
                    nextRow.alias = candidate
                  }
                  set([...rows, nextRow])
                }}
              >
                添加{label}
              </Button>
            </div>
          )
        }
        case 'param': {
          const literal = f['x-literal']
          const rawCol = values[f['x-column'] ?? '']
          const colName = typeof rawCol === 'string' ? rawCol : ''
          const numeric = s.measures.includes(colName)
          const allowTextLiteral =
            !numeric &&
            (!props.dataset ||
              (!props.dataset.person_related &&
                props.dataset.kind !== 'departments' &&
                props.dataset.has_department_mapping === false))
          const canToggleLiteral = Boolean(
            literal && (numeric || allowTextLiteral || typeof values[literal] === 'string'),
          )
          return (
            <div key={key} className="grid gap-3">
              {canToggleLiteral && literal && (
                <ProCheckbox
                  label="运行时填写参数"
                  disabled={readOnly}
                  checked={value != null}
                  onChange={(checked) => {
                    change({
                      ...values,
                      [key]: checked ? f['x-initial'] : null,
                      [literal]: checked ? null : numeric ? 0 : '',
                    })
                  }}
                />
              )}
              {value != null && (
                <>
                  <Text label={label} value={text} disabled={readOnly} change={set} />
                  <Choice
                    label="参数类型"
                    value={kind}
                    disabled={readOnly}
                    options={parameterLabels}
                    change={setKind}
                  />
                  <p className="text-xs text-muted">
                    {allowTextLiteral
                      ? '含参数的画布会保存为配方；也可取消勾选改为业务筛选字面值。'
                      : '含参数的画布会保存为配方。文本条件只在运行时填写。'}
                  </p>
                </>
              )}
            </div>
          )
        }
        case 'number': {
          const colName = typeof values.column === 'string' ? values.column : ''
          const isTextCondition =
            (props.spec.type === 'filter' || props.spec.type === 'split') &&
            (typeof value === 'string' || (Boolean(colName) && !s.measures.includes(colName)))
          if (isTextCondition) {
            return (
              <Text
                key={key}
                label={label}
                value={typeof value === 'string' ? value : ''}
                disabled={readOnly}
                change={set}
              />
            )
          }
          return (
            <ProNumberInput
              key={key}
              label={label}
              disabled={readOnly}
              value={typeof value === 'number' ? value : null}
              onChange={set}
            />
          )
        }
        case 'formula':
          return (
            <div key={key} className="grid min-w-0 gap-2">
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-medium text-foreground">{label}</span>
                {props.onExpandCode && (
                  <Button size="sm" variant="ghost" className="h-6 gap-1 px-1.5 text-xs" onPress={props.onExpandCode}>
                    <Maximize2 size={12} aria-hidden />
                    展开代码工作室
                  </Button>
                )}
              </div>
              <label className="grid gap-1">
                <span className="sr-only">{label}</span>
                <TextArea
                  ref={expression}
                  aria-label={label}
                  value={text}
                  maxLength={1024}
                  rows={3}
                  readOnly={readOnly}
                  spellCheck={false}
                  className="w-full font-mono"
                  onChange={(event) => {
                    set(event.target.value)
                  }}
                />
              </label>
              <p className="text-xs text-muted">{f.description}</p>
              {!readOnly && (
                <FormulaFieldPills
                  names={s.personRelated ? s.measures : s.columns}
                  onInsert={(name) => {
                    const field = expression.current
                    if (!field) return
                    const start = field.selectionStart
                    const next = text.slice(0, start) + name + text.slice(field.selectionEnd)
                    if (next.length > 1024) return
                    set(next)
                    requestAnimationFrame(() => {
                      if (field.isConnected) {
                        field.focus()
                        field.setSelectionRange(start + name.length, start + name.length)
                      }
                    })
                  }}
                />
              )}
            </div>
          )
        case 'code': {
          if (!f['x-language']) throw new Error('代码字段缺少语言')
          const Editor = f['x-language'] === 'python' ? PythonEditor : SqlEditor
          return (
            <div key={key} className="grid min-w-0 gap-2">
              <div className="flex items-center justify-between gap-2">
                <p className="text-xs text-muted">
                  {s.personal ? (f['x-person-description'] ?? f.description) : f.description}
                </p>
                {props.onExpandCode && (
                  <Button
                    size="sm"
                    variant="outline"
                    className="h-7 shrink-0 gap-1 px-2 text-xs"
                    onPress={props.onExpandCode}
                  >
                    <Maximize2 size={12} aria-hidden />
                    展开代码工作室
                  </Button>
                )}
              </div>
              <Editor value={text} readOnly={readOnly} onChange={set} />
            </div>
          )
        }
      }
      const resolved = resolveFieldSchema(spec, f)
      if (resolved.enum) {
        const options = Object.fromEntries(
          resolved.enum
            .filter((k) => s.personal || !f['x-person-options']?.includes(k))
            .map((k) => [k, f['x-labels']?.[k] ?? k]),
        )
        return (
          <Choice
            key={key}
            label={label}
            value={text}
            disabled={readOnly}
            options={options}
            change={set}
            disabledOption={f['x-widget'] === 'display' && pivotWarning ? 'pivot' : undefined}
          />
        )
      }
      if (resolved.type === 'integer' || resolved.type === 'number') {
        return (
          <ProNumberInput
            key={key}
            label={label}
            disabled={readOnly}
            value={typeof value === 'number' ? value : null}
            onChange={(next) => {
              if (next == null) {
                set(resolved.nullable ? null : (f.default ?? null))
                return
              }
              set(resolved.type === 'integer' ? Math.trunc(next) : next)
            }}
          />
        )
      }
      if (resolved.type === 'boolean')
        return <ProCheckbox key={key} label={label} disabled={readOnly} checked={value === true} onChange={set} />
      if (resolved.type === 'string')
        return (
          <Text
            key={key}
            label={label}
            value={text}
            maxLength={256}
            disabled={readOnly}
            change={(v) => {
              set(resolved.nullable && !v.trim() ? null : v)
            }}
          />
        )
      throw new Error(`不支持的配置控件：${label}`)
    }
    return props.invalidFields?.includes(key) ? (
      <div key={key} className="grid gap-2 rounded-md border border-danger p-2">
        {render()}
        <p role="alert" className="text-sm text-danger">
          请检查{label}与上游列及保护规则是否一致
        </p>
      </div>
    ) : (
      render()
    )
  })
}
