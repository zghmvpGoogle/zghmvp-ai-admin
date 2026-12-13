import { Button, TextArea } from '@heroui/react'
import { useRef } from 'react'
import { z } from 'zod'
import type { DatasetItem, Parameter } from '@/api/generated/model'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect } from '@/components/common/ProSelect'
import { formatNumber } from '@/lib/format'
import { PythonEditor, SqlEditor } from './CodeEditor'
import { Choice, Text } from './Dialogs'
import { parameterLabels } from './model'
import { initialValues, input, matches, rowFields, type Fields, type Inputs, type Spec, type Values } from './schema'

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
}
const tableRows = z.array(z.record(z.string(), z.unknown()))
const mapping = z.record(z.string(), z.string())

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
          updated[name] =
            !source.personal && matches(dependent['x-all-rows-if'], updated)
              ? null
              : source[dependent['x-role'] ?? 'columns'][0]
        }
      }
      change(updated)
    }
    const render = () => {
      switch (f['x-widget']) {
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
          const columns = s[f['x-role'] ?? 'columns']
          if (!columns.length && f['x-role'] === 'dimensions') return <p key={key}>{label} · 全部汇总</p>
          const all = !s.personal && matches(f['x-all-rows-if'], values)
          return (
            <ProSelect
              key={key}
              label={label}
              searchable
              value={text}
              options={[
                ...(all ? [{ value: '', label: '全部行' }] : []),
                ...columns.map((c) => ({ value: c, label: c, description: s.types?.[c] })),
              ]}
              onChange={(v) => {
                set(v || null)
              }}
            />
          )
        }
        case 'columns': {
          const choices = s.personal ? s.dimensions.filter((c) => c !== 'department_name') : s[f['x-role'] ?? 'columns']
          if (s.personal && !choices.length) return <p key={key}>仅按部门汇总</p>
          const selected = z.array(z.string()).parse(value ?? [])
          return (
            <div key={key} className="grid gap-2">
              <span>{s.personal ? '按主部门汇总，可附加部门标签' : label}</span>
              <div className="flex flex-wrap gap-3">
                {choices.map((c) => (
                  <ProCheckbox
                    key={c}
                    label={c}
                    checked={selected.includes(c)}
                    className="break-all"
                    onChange={(checked) => {
                      const next = checked ? [...selected, c] : selected.filter((v) => v !== c)
                      set(s.personal ? ['department_name', ...next.filter((v) => choices.includes(v))] : next)
                    }}
                  />
                ))}
              </div>
            </div>
          )
        }
        case 'mapping': {
          const columns = mapping.parse(value)
          return (
            <div key={key} className="grid min-w-0 gap-2">
              {s.columns.map((c) => (
                <div key={c} className="grid min-w-0 items-center gap-2 sm:grid-cols-2">
                  <ProCheckbox
                    label={c}
                    className="break-all"
                    checked={Object.hasOwn(columns, c)}
                    onChange={(checked) => {
                      set(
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
                      change={(v) => {
                        set({ ...columns, [c]: v })
                      }}
                    />
                  )}
                </div>
              ))}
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
                isDisabled={f.maxItems !== undefined && rows.length >= f.maxItems}
                onPress={() => {
                  set([...rows, initialValues(spec, children, dataset, inputs, rows.length)])
                }}
              >
                添加{label}
              </Button>
            </div>
          )
        }
        case 'param': {
          const literal = f['x-literal']
          const numeric = s.measures.includes(String(values[f['x-column'] ?? '']))
          return (
            <div key={key} className="grid gap-3">
              {numeric && literal && (
                <ProCheckbox
                  label="运行时填写参数"
                  checked={value != null}
                  onChange={(checked) => {
                    change({ ...values, [key]: checked ? f['x-initial'] : null, [literal]: checked ? null : 0 })
                  }}
                />
              )}
              {value != null && (
                <>
                  <Text label={label} value={text} change={set} />
                  <Choice label="参数类型" value={kind} options={parameterLabels} change={setKind} />
                  <p className="text-xs text-muted">含参数的画布会保存为配方。文本条件只在运行时填写。</p>
                </>
              )}
            </div>
          )
        }
        case 'number':
          return (
            <ProNumberInput key={key} label={label} value={typeof value === 'number' ? value : null} onChange={set} />
          )
        case 'formula':
          return (
            <div key={key} className="grid min-w-0 gap-2">
              <label className="grid gap-1">
                {label}
                <TextArea
                  ref={expression}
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
                <div className="flex flex-wrap gap-1" role="group" aria-label="插入字段">
                  {(s.personRelated ? s.measures : s.columns).map((name) => (
                    <Button
                      size="sm"
                      variant="secondary"
                      key={name}
                      onPress={() => {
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
                    >
                      {name}
                    </Button>
                  ))}
                </div>
              )}
            </div>
          )
        case 'code': {
          if (!f['x-language']) throw new Error('代码字段缺少语言')
          const Editor = f['x-language'] === 'python' ? PythonEditor : SqlEditor
          return (
            <div key={key} className="grid min-w-0 gap-3">
              <p>{s.personal ? (f['x-person-description'] ?? f.description) : f.description}</p>
              <Editor value={text} readOnly={readOnly} onChange={set} />
            </div>
          )
        }
      }
      if (f.enum) {
        const options = Object.fromEntries(
          f.enum
            .filter((k) => s.personal || !f['x-person-options']?.includes(k))
            .map((k) => [k, f['x-labels']?.[k] ?? k]),
        )
        return (
          <Choice
            key={key}
            label={label}
            value={text}
            options={options}
            change={set}
            disabledOption={f['x-widget'] === 'display' && pivotWarning ? 'pivot' : undefined}
          />
        )
      }
      if (f.type === 'boolean') return <ProCheckbox key={key} label={label} checked={value === true} onChange={set} />
      if (f.type === 'string') return <Text key={key} label={label} value={text} change={set} />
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
