import { useState } from 'react'
import { useController, useForm } from 'react-hook-form'
import type { DatasetItem, Parameter } from '@/api/generated/model'
import { pivotIssue, pivotNeedsGrouping } from '@/components/charts/PivotTable'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect } from '@/components/common/ProSelect'
import { Dialog } from './Dialogs'
import { SchemaForm } from './SchemaForm'
import { specFor, type Catalogue } from './schema'
import {
  canConnect,
  locate,
  reconnect,
  structure,
  updateNode,
  validateDraft,
  type Draft,
  type Step,
  type Results,
} from './model'

interface Props {
  specs: Catalogue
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
export function NodeEditor({
  specs,
  draft,
  initial,
  dataset,
  schema,
  results,
  apply,
  close,
  readOnly,
  pending,
}: Props) {
  const existing = draft.plan.nodes.some((n) => n.id === initial.id)
  const original = existing ? (draft.plan.edges.find((e) => e.target === initial.id)?.source ?? '') : draft.selected
  const [parent, setParent] = useState(original)
  const [point, move] = useState(() => (existing ? locate(draft.plan, initial.id) : null))
  const s = structure(draft.plan, parent, dataset, schema)
  const { control } = useForm<{ node: Step }>({ defaultValues: { node: initial } })
  const { field } = useController({ control, name: 'node' })
  const n = field.value
  const spec = specFor(specs, n.type)
  const fields = spec.form.properties
  const code = Object.values(fields).some((f) => f['x-widget'] === 'code')
  const output = results[parent] ?? (parent === original ? results[n.id] : undefined)
  const pivotWarning =
    spec.privacy !== 'display'
      ? undefined
      : !s.grouped
        ? pivotNeedsGrouping
        : output?.rows.length && !output.suppressed && !output.schema_only
          ? pivotIssue(output, s.grouped)
          : undefined
  const [kind, setKind] = useState<Parameter['kind']>(
    () =>
      draft.parameters.find((p) => 'parameter' in initial && initial.parameter === p.name)?.kind ??
      ('column' in initial && s.measures.includes(initial.column) ? 'number' : 'dimension'),
  )
  const [error, fail] = useState('')
  const submit = () => {
    if ('display' in n && n.display === 'pivot' && pivotWarning) {
      fail('请更改默认展示或调整上游分组。')
      return
    }
    const parameter = 'parameter' in n && n.parameter ? { name: n.parameter, kind } : undefined
    if (
      parameter &&
      draft.parameters.some((p) => p.name === parameter.name && p.kind !== kind) &&
      draft.plan.nodes.some((x) => x.id !== n.id && 'parameter' in x && x.parameter === parameter.name)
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
      title={(readOnly ? '查看' : existing ? '配置' : '添加') + spec.label}
      close={close}
      submit={submit}
      error={error}
      action={readOnly ? undefined : '应用'}
      large={code}
    >
      {spec.deprecated && <p>{spec.deprecated_message}</p>}
      {existing && parent && !readOnly && (
        <ProSelect
          label="上游节点"
          searchable
          value={parent}
          options={draft.plan.nodes
            .filter((step) => step.id === original || canConnect(draft.plan, step.id, n.id))
            .map((step) => ({ value: step.id, label: `${specFor(specs, step.type).label} · ${step.id}` }))}
          onChange={setParent}
        />
      )}
      {parent && (
        <p className="text-xs wrap-anywhere text-muted">
          上游字段 ·{' '}
          {s.columns.map((k) => (s.types?.[k] ? `${k} (${s.types[k]})` : k)).join('、') || '保存画布后可推导代码输出列'}
        </p>
      )}
      {pending && (
        <p className="rounded-md bg-warning-soft p-3 text-warning-soft-foreground">
          AI 起草的 Python 代码待确认。请核对已保存的代码，再由分析开发人员确认。
        </p>
      )}
      <div className="grid min-w-0 grid-cols-1 gap-4" inert={readOnly && !code}>
        <SchemaForm
          spec={spec}
          fields={fields}
          values={{ ...n }}
          inputs={{ main: s }}
          dataset={dataset}
          kind={kind}
          setKind={setKind}
          change={field.onChange}
          readOnly={readOnly}
          pivotWarning={pivotWarning}
        />
      </div>
      {pivotWarning && <p className="text-sm text-muted">{pivotWarning}</p>}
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
