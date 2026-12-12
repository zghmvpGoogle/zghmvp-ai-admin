import { Button } from '@heroui/react'
import { useState } from 'react'
import { useController, useForm } from 'react-hook-form'
import type { DatasetItem, Measure, Parameter } from '@/api/generated/model'
import { ProSelect } from '@/components/common/ProSelect'
import { pivotIssue, pivotNeedsGrouping } from '@/components/charts/PivotTable'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProMonthPicker, getCurrentShanghaiMonthString } from '@/components/common/ProDateTimePicker'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { useAssessmentResultOptionsQuery } from '@/features/assessments/hooks'
import { formatNumber } from '@/lib/format'
import { PythonEditor, SqlEditor } from './CodeEditor'
import { Choice, Dialog, Text } from './Dialogs'
import {
  labels,
  canConnect,
  locate,
  reconnect,
  parameterLabels,
  modes,
  structure,
  updateNode,
  validateDraft,
  type Kind,
  type Draft,
  type Step,
  type Structure,
  type Results,
} from './model'

export function createNode(kind: Kind, id: string, dataset: DatasetItem, s: Structure): Step {
  const column = s.columns[0] ?? '',
    measure = s.measures[0] ?? ''
  const groups = dataset.kind === 'metrics' ? ['metric_code'] : []
  switch (kind) {
    case 'dataset':
      return { type: kind, id, dataset_id: dataset.id }
    case 'filter':
      return {
        type: kind,
        id,
        column: s.personal ? 'assessment_month' : column,
        op: 'eq',
        parameter: s.personal ? 'month' : 'condition',
      }
    case 'aggregate':
      return { type: kind, id, groups, measures: [{ op: s.personal ? 'distinct_person' : 'count', alias: 'total' }] }
    case 'sort':
      return { type: kind, id, column, descending: false }
    case 'select_rename':
      return { type: kind, id, columns: Object.fromEntries(s.columns.map((c) => [c, c])) }
    case 'post_calc':
      return { type: kind, id, numerator: measure, denominator: s.measures[1] ?? '', alias: 'ratio' }
    case 'output':
      return { type: kind, id, display: 'table' }
    case 'sql':
      return {
        type: kind,
        id,
        sql: groups.length
          ? 'SELECT metric_code, count(*) FROM dataset GROUP BY metric_code'
          : 'SELECT count(*) FROM dataset',
      }
    case 'python':
      return {
        type: kind,
        id,
        groups,
        code_source: 'user',
        code: !measure
          ? ''
          : s.personal
            ? `def compute(df):\n    return {"average": df["${measure}"].mean()}`
            : `def compute(df):\n    return df.with_columns((pl.col("${measure}") * 2).alias("twice"))`,
      }
  }
}
function Scheme({ value, change }: { value: string; change: (v: string) => void }) {
  const query = useAssessmentResultOptionsQuery({})
  return (
    <ProSelect
      searchable
      label="考核方案"
      value={value}
      onChange={change}
      emptyText={query.isError ? '考核方案加载失败' : '暂无可用方案'}
      options={
        query.data?.status === 200
          ? (query.data.data.schemes ?? []).map((s) => ({ value: s.id, label: s.name, description: s.code }))
          : []
      }
    />
  )
}
function Groups({ s, groups, change }: { s: Structure; groups: string[]; change: (groups: string[]) => void }) {
  return (
    <div className="grid gap-2">
      <span>分组维度（留空汇总全部）</span>
      <div className="flex flex-wrap gap-3">
        {s.dimensions.map((k) => (
          <ProCheckbox
            key={k}
            label={k}
            checked={groups.includes(k)}
            disabled={s.assessment && k === 'metric_code'}
            onChange={(checked) => {
              change(checked ? [...groups, k] : groups.filter((v) => v !== k))
            }}
          />
        ))}
      </div>
    </div>
  )
}
function Metrics({ s, list, change }: { s: Structure; list: Measure[]; change: (list: Measure[]) => void }) {
  return (
    <>
      {list.map((m, i) => {
        const patch = (p: Partial<Measure>) => {
          change(list.map((v, j) => (i === j ? { ...v, ...p } : v)))
        }
        return (
          <div key={i} className="grid gap-2 rounded-md border border-separator p-2 sm:grid-cols-2">
            <Choice<Measure['op']>
              label="汇总方式"
              value={m.op}
              options={{
                ...(s.personal ? { distinct_person: '去重人数' } : {}),
                count: '计数',
                sum: '求和',
                avg: '平均值',
              }}
              change={(op) => {
                patch({
                  op,
                  column: op === 'distinct_person' || (op === 'count' && !s.personal) ? null : s.measures[0],
                })
              }}
            />
            {m.op !== 'distinct_person' && (
              <ProSelect
                label="度量列"
                value={m.column ?? ''}
                options={[
                  ...(m.op === 'count' && !s.personal ? [{ value: '', label: '全部行' }] : []),
                  ...s.measures.map((value) => ({ value, label: value })),
                ]}
                onChange={(v) => {
                  patch({ column: v || null })
                }}
              />
            )}
            <Text
              label="输出列名"
              value={m.alias}
              change={(alias) => {
                patch({ alias })
              }}
            />
            {list.length > 1 && (
              <Button
                className="self-end"
                variant="ghost"
                onPress={() => {
                  change(list.filter((_, j) => i !== j))
                }}
              >
                移除度量
              </Button>
            )}
          </div>
        )
      })}
      <Button
        variant="outline"
        isDisabled={list.length >= 32}
        onPress={() => {
          change([...list, { op: s.personal ? 'distinct_person' : 'count', alias: `total_${String(list.length + 1)}` }])
        }}
      >
        添加度量
      </Button>
    </>
  )
}
interface Props {
  draft: Draft
  initial: Step
  dataset: DatasetItem
  schema: Results
  results: Results
  close: () => void
  apply: (next: Draft) => void
  readOnly: boolean
  pending: boolean
}
export function NodeEditor({ draft, initial, dataset, schema, results, apply, close, readOnly, pending }: Props) {
  const existing = draft.plan.nodes.some((n) => n.id === initial.id)
  const original = existing ? (draft.plan.edges.find((e) => e.target === initial.id)?.source ?? '') : draft.selected
  const [parent, setParent] = useState(original)
  const [point, move] = useState(() => (existing ? locate(draft.plan, initial.id) : null))
  const s = structure(draft.plan, parent, dataset, schema)
  const { control } = useForm<{ node: Step }>({ defaultValues: { node: initial } })
  const { field } = useController({ control, name: 'node' })
  const n = field.value
  const output = results[parent] ?? (parent === original ? results[n.id] : undefined)
  const pivotWarning =
    n.type !== 'output'
      ? undefined
      : !s.grouped
        ? pivotNeedsGrouping
        : output?.rows.length && !output.suppressed && !output.schema_only
          ? pivotIssue(output, s.grouped)
          : undefined
  const set = (node: Step) => {
    field.onChange(node)
  }
  const [kind, setKind] = useState<Parameter['kind']>(
    () =>
      draft.parameters.find((p) => initial.type === 'filter' && initial.parameter === p.name)?.kind ??
      (s.personal
        ? 'month'
        : initial.type === 'filter' && s.measures.includes(initial.column)
          ? 'number'
          : 'dimension'),
  )
  const [error, fail] = useState('')
  const column = (label: string, value: string, change: (v: string) => void, columns = s.columns) => (
    <ProSelect
      label={label}
      value={value}
      options={columns.map((c) => ({ value: c, label: c, description: s.types?.[c] }))}
      onChange={change}
      searchable
    />
  )
  const submit = () => {
    if (n.type === 'dataset' && s.assessment && !n.scheme_id) {
      fail('请选择考核方案')
      return
    }
    if (n.type === 'output' && n.display === 'pivot' && pivotWarning) {
      fail('请更改默认展示或调整上游分组。')
      return
    }
    const parameter = n.type === 'filter' && n.parameter ? { name: n.parameter, kind } : undefined
    if (
      parameter &&
      draft.parameters.some((p) => p.name === parameter.name && p.kind !== kind) &&
      draft.plan.nodes.some((x) => x.id !== n.id && x.type === 'filter' && x.parameter === parameter.name)
    ) {
      fail('同名参数的类型必须相同')
      return
    }
    const next = updateNode(draft, n, parameter)
    if (parent !== original) next.plan = reconnect(next.plan, parent, n.id)
    if (point) next.plan.positions = { ...next.plan.positions, [n.id]: point }
    const issue = validateDraft(next)
    if (issue) {
      fail(issue)
      return
    }
    apply(next)
  }
  return (
    <Dialog
      title={(readOnly ? '查看' : existing ? '配置' : '添加') + labels[n.type]}
      close={close}
      submit={submit}
      error={error}
      action={readOnly ? undefined : '应用'}
      large={n.type === 'sql' || n.type === 'python'}
    >
      {existing && parent && !readOnly && (
        <ProSelect
          label="上游节点"
          searchable
          value={parent}
          options={draft.plan.nodes
            .filter((step) => step.id === original || canConnect(draft.plan, step.id, n.id))
            .map((step) => ({ value: step.id, label: `${labels[step.type]} · ${step.id}` }))}
          onChange={setParent}
        />
      )}
      <div className="grid min-w-0 grid-cols-1 gap-4" inert={readOnly && n.type !== 'sql' && n.type !== 'python'}>
        {n.type === 'dataset' ? (
          <>
            <p className="break-all">
              {dataset.name} · {formatNumber(Object.keys(dataset.columns).length)} 列
            </p>
            {s.assessment && (
              <Scheme
                value={n.scheme_id ?? ''}
                change={(scheme_id) => {
                  set({ ...n, scheme_id })
                }}
              />
            )}
          </>
        ) : (
          <p className="text-xs wrap-anywhere text-muted">
            上游字段 ·{' '}
            {s.columns.map((k) => (s.types?.[k] ? `${k} (${s.types[k]})` : k)).join('、') ||
              '保存画布后可推导代码输出列'}
          </p>
        )}
        {n.type === 'filter' && (
          <>
            {s.personal ? (
              <p>涉人数据仅支持考核月份等值筛选。</p>
            ) : (
              <>
                {column('筛选列', n.column, (v) => {
                  set({ ...n, column: v, parameter: 'condition', value: null })
                  setKind(s.measures.includes(v) ? 'number' : 'dimension')
                })}
                <Choice
                  label="比较方式"
                  value={n.op ?? 'eq'}
                  options={{ eq: '等于', ne: '不等于', gt: '大于', ge: '大于等于', lt: '小于', le: '小于等于' }}
                  change={(op) => {
                    set({ ...n, op })
                  }}
                />
              </>
            )}
            {(s.personal || s.measures.includes(n.column)) && (
              <ProCheckbox
                label="运行时填写参数"
                checked={n.parameter != null}
                onChange={(checked) => {
                  set({
                    ...n,
                    parameter: checked ? (s.personal ? 'month' : 'condition') : null,
                    value: checked ? null : s.personal ? getCurrentShanghaiMonthString() : 0,
                  })
                }}
              />
            )}
            {n.parameter != null ? (
              <>
                <Text
                  label="参数名"
                  value={n.parameter}
                  change={(parameter) => {
                    set({ ...n, parameter })
                  }}
                />
                {!s.personal && <Choice label="参数类型" value={kind} options={parameterLabels} change={setKind} />}
                <p className="text-xs text-muted">含参数的画布会保存为配方。文本条件只在运行时填写。</p>
              </>
            ) : s.personal ? (
              <ProMonthPicker
                aria-label="考核月份"
                value={String(n.value ?? '')}
                onChange={(value) => {
                  set({ ...n, value })
                }}
              />
            ) : (
              <ProNumberInput
                label="筛选值"
                value={typeof n.value === 'number' ? n.value : null}
                onChange={(value) => {
                  set({ ...n, value })
                }}
              />
            )}
          </>
        )}
        {(n.type === 'aggregate' || (n.type === 'python' && s.personal && !readOnly)) && (
          <Groups
            s={s}
            groups={n.groups ?? []}
            change={(groups) => {
              set({ ...n, groups })
            }}
          />
        )}
        {n.type === 'aggregate' && (
          <Metrics
            s={s}
            list={n.measures}
            change={(measures) => {
              set({ ...n, measures })
            }}
          />
        )}
        {n.type === 'post_calc' && (
          <>
            {column(
              '分子',
              n.numerator,
              (numerator) => {
                set({ ...n, numerator })
              },
              s.measures,
            )}
            {column(
              '分母',
              n.denominator,
              (denominator) => {
                set({ ...n, denominator })
              },
              s.measures,
            )}
            <Text
              label="比值列名"
              value={n.alias}
              change={(alias) => {
                set({ ...n, alias })
              }}
            />
          </>
        )}
        {n.type === 'select_rename' &&
          s.columns.map((c) => (
            <div key={c} className="grid min-w-0 items-center gap-2 sm:grid-cols-2">
              <ProCheckbox
                label={c}
                className="break-all"
                checked={Object.hasOwn(n.columns, c)}
                onChange={(checked) => {
                  const columns = checked
                    ? { ...n.columns, [c]: c }
                    : Object.fromEntries(Object.entries(n.columns).filter(([key]) => key !== c))
                  set({ ...n, columns })
                }}
              />
              {Object.hasOwn(n.columns, c) && (
                <Text
                  label="改为"
                  value={String(n.columns[c])}
                  change={(v) => {
                    set({ ...n, columns: { ...n.columns, [c]: v } })
                  }}
                />
              )}
            </div>
          ))}
        {n.type === 'sort' && (
          <>
            {column('排序列', n.column, (v) => {
              set({ ...n, column: v })
            })}
            <ProCheckbox
              label="降序"
              checked={n.descending ?? false}
              onChange={(descending) => {
                set({ ...n, descending })
              }}
            />
          </>
        )}
        {(n.type === 'output' || n.type === 'aggregate') && (
          <Choice
            label="默认展示"
            value={n.display ?? 'table'}
            options={modes}
            disabledOption={pivotWarning ? 'pivot' : undefined}
            change={(display) => {
              set({ ...n, display })
            }}
          />
        )}
        {pivotWarning && <p className="text-sm text-muted">{pivotWarning}</p>}
        {n.type === 'sql' && (
          <>
            <p>从 dataset 查询分组列和聚合值，支持 count、sum、avg。筛选请在上游配置。</p>
            <SqlEditor
              value={n.sql}
              onChange={(sql) => {
                set({ ...n, sql })
              }}
              readOnly={readOnly}
            />
          </>
        )}
        {n.type === 'python' && (
          <>
            {pending && (
              <p className="rounded-md bg-warning-soft p-3 text-warning-soft-foreground">
                AI 起草的 Python 代码待确认。请核对已保存的代码，再由分析开发人员确认。
              </p>
            )}
            <p>
              {s.personal ? '每组只返回一个数值字典，不能输出人员明细。' : '使用 compute(df) 返回逐行变换后的数据。'}
            </p>
            <PythonEditor
              value={n.code}
              readOnly={readOnly}
              onChange={(code) => {
                set({ ...n, code })
              }}
            />
          </>
        )}
      </div>
      {point && !readOnly && (
        <div className="grid grid-cols-2 gap-2">
          {(['x', 'y'] as const).map((axis) => (
            <ProNumberInput
              key={axis}
              label={axis === 'x' ? '水平位置' : '垂直位置'}
              min={-100000}
              max={100000}
              step={1}
              value={point[axis]}
              onChange={(value) => {
                if (value !== null) move({ ...point, [axis]: value })
              }}
            />
          ))}
        </div>
      )}
    </Dialog>
  )
}
