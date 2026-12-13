import { lazy, Suspense, useState } from 'react'
import type { AssistantProps } from '@/features/ai/components/AnalysisChatPanel'
import { Button } from '@heroui/react'
import { useController, useForm } from 'react-hook-form'
import { formatNumber } from '@/lib/format'
import type { DatasetItem, Parameter } from '@/api/generated/model'
import { pivotIssue, pivotNeedsGrouping } from '@/components/charts/PivotTable'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect } from '@/components/common/ProSelect'
import { DatabaseInput, DatabaseFields } from './DatabaseInput'
import { Dialog } from './Dialogs'
import { SchemaForm } from './SchemaForm'
import { allowed, createNode, databaseInput, specFor, type Catalogue } from './schema'
import {
  canConnect,
  isSource,
  connect,
  issueMessage,
  locate,
  address,
  disconnect,
  incoming,
  missingPorts,
  unconfigured,
  type Issue,
  structure,
  updateNode,
  type Draft,
  type Step,
  type Results,
} from './model'

const NodeAssistant = lazy(async () => ({
  default: (await import('@/features/ai/components/AnalysisChatPanel')).NodeAssistant,
}))

interface Props {
  assistant?: AssistantProps
  specs: Catalogue
  draft: Draft
  initial: Step
  dataset?: DatasetItem
  datasets: DatasetItem[]
  schema: Results
  results: Results
  close: () => void
  apply: (next: Draft, proposal?: string) => void
  readOnly: boolean
  pending: boolean
  issues: Issue[]
}
export function NodeEditor(props: Props) {
  if (props.readOnly && unconfigured(props.initial)) {
    return (
      <Dialog title={`查看${specFor(props.specs, props.initial.type).label}`} close={props.close}>
        <p role="status">该节点尚未配置。</p>
      </Dialog>
    )
  }
  if (specFor(props.specs, props.initial.type).type === databaseInput) return <DatabaseInput {...props} />
  return <NodeForm {...props} />
}

function NodeForm({
  assistant,
  specs,
  draft,
  initial,
  dataset,
  datasets,
  schema,
  results,
  apply,
  close,
  readOnly,
  pending,
  issues,
}: Props) {
  const original = incoming(draft.plan, initial.id)[0]
  const spec = specFor(specs, initial.type)
  const [plan, setPlan] = useState(draft.plan)
  const missing = missingPorts(plan, initial.id, spec)
  const edges = incoming(plan, initial.id)
  const first = edges[0]
  const parent = first ? address(first.source, first.source_port) : ''
  const [point, move] = useState(() => locate(draft.plan, initial.id))
  const upstream = (edge?: typeof first) =>
    edge ? structure(plan, edge.source, datasets, schema, specs, edge.source_port) : structure(plan, '', [], {}, specs)
  const s = upstream(first)
  const inputs = {
    main: s,
    ...Object.fromEntries(spec.inputs.map((p) => [p.name, upstream(edges.find((e) => e.target_port === p.name))])),
  }
  const { control } = useForm<{ node: Step }>({ defaultValues: { node: initial } })
  const { field } = useController({ control, name: 'node' })
  const waiting =
    !missing.length &&
    edges.some((edge) => {
      const source = upstream(edge)
      return !source.columns.length || !allowed(spec, source, edge.target_port)
    })
  const ready = !missing.length && !waiting
  // 首次配置按当前端口推导默认值。手动编辑后保留输入，不让异步结构更新覆盖它。
  const n =
    ready && !isSource(initial) && unconfigured(field.value)
      ? createNode(spec, initial.id, dataset, inputs)
      : field.value
  const selectedDataset = isSource(n)
    ? datasets.find((d) => d.id === n.config.dataset_id && (n.type !== 'excel' || !d.person_related))
    : dataset
  const hasOtherPerson = plan.nodes.some(
    (step) =>
      step.id !== n.id &&
      step.type === 'dataset' &&
      datasets.some((d) => d.id === step.config.dataset_id && d.person_related),
  )
  const fields = spec.form.properties
  const code = Object.values(fields).some((f) => f['x-widget'] === 'code')
  const output =
    results[parent] ??
    (original && parent === address(original.source, original.source_port)
      ? results[address(n.id, spec.primary)]
      : undefined)
  const pivotWarning =
    spec.privacy !== 'display'
      ? undefined
      : !s.grouped
        ? pivotNeedsGrouping
        : output?.rows.length && !output.suppressed && !output.schema_only
          ? pivotIssue(output, s.grouped)
          : undefined
  const [editedKind, setKind] = useState<Parameter['kind']>()
  const kind =
    editedKind ??
    draft.parameters.find((p) => 'parameter' in initial.config && initial.config.parameter === p.name)?.kind ??
    ('column' in n.config && s.measures.includes(n.config.column) ? 'number' : 'dimension')
  const [error, fail] = useState('')
  const [assisting, assist] = useState(false)
  const [proposalId, setProposalId] = useState<string>()
  const snapshot = (parameter?: Parameter) => {
    const next = updateNode(draft, n, parameter)
    next.plan.edges = plan.edges
    next.plan.positions = { ...next.plan.positions, [n.id]: point }
    return next
  }
  const submit = () => {
    if ('display' in n.config && n.config.display === 'pivot' && pivotWarning) {
      fail('请更改默认展示或调整上游分组。')
      return
    }
    const parameter = 'parameter' in n.config && n.config.parameter ? { name: n.config.parameter, kind } : undefined
    if (
      parameter &&
      draft.parameters.some((p) => p.name === parameter.name && p.kind !== kind) &&
      draft.plan.nodes.some((x) => x.id !== n.id && 'parameter' in x.config && x.config.parameter === parameter.name)
    ) {
      fail('同名参数的类型必须相同')
      return
    }
    const next = snapshot(parameter)
    if (
      isSource(n) &&
      plan.edges.some(
        (edge) =>
          edge.source === n.id &&
          !canConnect(
            next.plan,
            {
              source: n.id,
              sourceHandle: edge.source_port,
              target: edge.target,
              targetHandle: edge.target_port,
            },
            { specs, datasets, schema: {} },
            edge.id,
          ),
      )
    ) {
      fail('该数据集不符合下游节点的输入要求，请先断开相关连线。')
      return
    }
    apply(next, proposalId)
  }
  return (
    <Dialog
      title={(readOnly ? '查看' : '配置') + spec.label}
      disabled={isSource(n) ? !selectedDataset : !ready && unconfigured(initial)}
      close={close}
      submit={submit}
      error={error}
      action={readOnly ? undefined : '应用'}
      large={code || (n.type === 'dataset' && selectedDataset?.kind === 'external')}
    >
      {spec.deprecated && <p>{spec.deprecated_message}</p>}
      {n.type === 'excel' && (
        <p>
          选择非涉人数据集作为字段模板。每次运行时选择不超过 2 MiB 的 .xlsx 文件，按部门编号、唯一名称或完整路径匹配。
        </p>
      )}
      {missing.length > 0 && (
        <p role="status" className="text-sm text-muted">
          {missing.some((p) => p.multiple)
            ? '请先连接至少两张追加表。'
            : `请先连接${missing.map((p) => `「${p.label}」`).join('、')}端口。`}
          可在下方选择上游节点，或返回画布连线。
        </p>
      )}
      {waiting && <p role="status">上游结构待确定，请先检查上游节点配置。</p>}
      {issues
        .filter((i) => !['pending_config', 'required_input', 'union_inputs'].includes(i.code))
        .map((i) => (
          <p key={`${i.code}-${i.port ?? ''}-${i.field ?? ''}`} className="text-sm text-danger">
            {issueMessage(i)}
          </p>
        ))}
      {spec.inputs.flatMap((port) => {
        const linked = edges.filter((e) => e.target_port === port.name)
        const slots = port.multiple ? [...linked, ...(readOnly ? [] : [undefined])] : [linked[0]]
        return slots.map((edge, index) => {
          const label = port.multiple
            ? `追加表 ${formatNumber(index + 1)}`
            : spec.inputs.length > 1
              ? port.label
              : '上游节点'
          const options = draft.plan.nodes.flatMap((step) => {
            const from = specFor(specs, step.type)
            const title = isSource(step) ? datasets.find((d) => d.id === step.config.dataset_id)?.name : from.label
            return from.outputs
              .filter(
                (p) =>
                  (edge?.source === step.id && edge.source_port === p.name) ||
                  canConnect(
                    plan,
                    { source: step.id, sourceHandle: p.name, target: n.id, targetHandle: port.name },
                    { datasets, schema, specs },
                    edge?.id,
                  ),
              )
              .map((p) => ({
                value: address(step.id, p.name),
                label: `${title ?? '数据集不可用'} · ${step.id} · ${p.label}`,
              }))
          })
          if (port.multiple && !edge && linked.length >= 2 && !options.length) return null
          return (
            <ProSelect
              key={edge?.id ?? port.name}
              label={label}
              searchable
              disabled={readOnly}
              placeholder="选择上游节点"
              value={edge ? address(edge.source, edge.source_port) : ''}
              options={edge ? [{ value: '', label: '断开连线' }, ...options] : options}
              onChange={(value) => {
                assist(false)
                setProposalId(undefined)
                if (!value) {
                  if (edge) setPlan(disconnect(plan, edge.id))
                  return
                }
                const [source, sourceHandle] = value.split(':')
                if (!source || !sourceHandle) return
                setPlan(connect(plan, { source, sourceHandle, target: n.id, targetHandle: port.name }, edge?.id))
                if (!unconfigured(field.value) && (n.type === 'join' || n.type === 'lookup')) {
                  const sourceInfo = structure(plan, source, datasets, schema, specs, sourceHandle)
                  const key = port.name === 'right' ? 'right_key' : 'left_key'
                  const columns = sourceInfo[fields[key]?.['x-role'] ?? 'columns']
                  field.onChange({
                    ...n,
                    config: { ...n.config, [key]: columns.includes(n.config[key]) ? n.config[key] : columns[0] },
                  })
                }
              }}
            />
          )
        })
      })}
      {(spec.privacy === 'combine' || spec.privacy === 'lookup') && (
        <p className="text-xs text-muted">{spec.description}</p>
      )}
      {ready && parent && spec.inputs.length === 1 && (
        <p className="text-xs wrap-anywhere text-muted">
          上游字段 ·{' '}
          {s.columns.map((k) => (s.types?.[k] ? `${k} (${s.types[k]})` : k)).join('、') || '结构待确定，请检查上游配置'}
        </p>
      )}
      {ready &&
        assistant &&
        !readOnly &&
        parent &&
        spec.can_add &&
        (n.type === 'python' || (n.type === 'formula' && !s.personal) || n.type === 'sql') &&
        (assisting ? (
          <Suspense fallback={<p role="status">正在加载节点助手…</p>}>
            <NodeAssistant
              {...assistant}
              target={{
                kind: n.type,
                snapshot,
                apply: (node, id) => {
                  field.onChange(node)
                  setProposalId(id)
                },
                acknowledged: () => {
                  assist(false)
                },
              }}
            />
          </Suspense>
        ) : (
          <Button
            size="sm"
            className="justify-self-start"
            variant="secondary"
            onPress={() => {
              assist(true)
            }}
          >
            AI 起草
          </Button>
        ))}
      {(pending || proposalId) && (
        <p className="rounded-md bg-warning-soft p-3 text-warning-soft-foreground">
          {proposalId && 'AI 起草·待确认。'}
          {n.type === 'python'
            ? '请在保存后由分析开发人员核对并确认代码。'
            : n.type === 'sql'
              ? '请在保存画布时确认 SQL。'
              : '核对后应用到草稿。'}
        </p>
      )}
      {ready && (
        <div className="grid min-w-0 grid-cols-1 gap-4" inert={readOnly && !code}>
          <SchemaForm
            spec={spec}
            fields={fields}
            values={{ ...n.config }}
            invalidFields={issues.flatMap((i) => (i.field ? [i.field] : []))}
            inputs={inputs}
            dataset={selectedDataset}
            datasetOptions={datasets.filter((d) => !d.person_related || (n.type !== 'excel' && !hasOtherPerson))}
            kind={kind}
            setKind={setKind}
            change={(config) => {
              assist(false)
              setProposalId(undefined)
              field.onChange({ ...n, config })
            }}
            readOnly={readOnly}
            pivotWarning={pivotWarning}
          />
        </div>
      )}
      {n.type === 'dataset' && selectedDataset?.kind === 'external' && !readOnly && (
        <DatabaseFields key={`${selectedDataset.id}-${String(selectedDataset.version)}`} dataset={selectedDataset} />
      )}
      {ready && pivotWarning && <p className="text-sm text-muted">{pivotWarning}</p>}
      {!readOnly && (
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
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
