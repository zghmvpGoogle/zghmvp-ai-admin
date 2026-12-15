import { Button } from '@heroui/react'
import { useEffect, useRef, useState } from 'react'
import type { DatasetItem, DraftContent, NodeResult, Parameter } from '@/api/generated/model'
import { previewAnalysisDraft, validateAnalysisDraft } from '@/api/generated/react-query/analysis/analysis'
import { SaveAnalysisCanvasBody } from '@/api/generated/zod/analysis/analysis.zod'
import { Can } from '@/components/common/Can'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProSelect } from '@/components/common/ProSelect'
import { formatNumber } from '@/lib/format'
import { Dialog } from './Dialogs'
import { placeNode, structure, updateNode, type Draft, type Step } from './model'
import { ResultTable } from './ResultPanel'
import { formatDataType, initialValues, specFor, type Catalogue, type Values } from './schema'
import { SchemaForm } from './SchemaForm'

interface Props {
  specs: Catalogue
  draft: Draft
  initial: Step
  datasets: DatasetItem[]
  close: () => void
  apply: (next: Draft) => void
}

function source(id: string, datasetId: string): Step {
  return { id, type: 'dataset', config_version: 1, config: { dataset_id: datasetId } }
}

// 独立的单入口候选只发送已授权数据集的编号和版本，不带管理端映射、其他分支或参数值。
function candidate(id: string, version: number): DraftContent {
  const root = source('root', id)
  return {
    definition: { schema_version: 2, nodes: [{ ...root, config: { ...root.config } }], edges: [] },
    dataset_versions: { [id]: version },
  }
}

function Sample({ dataset }: { dataset: DatasetItem }) {
  const [result, setResult] = useState<NodeResult>()
  const [busy, setBusy] = useState(false)
  const [error, fail] = useState(false)
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])
  async function preview() {
    const controller = new AbortController()
    request.current = controller
    setBusy(true)
    setResult(undefined)
    fail(false)
    try {
      const response = await previewAnalysisDraft(
        { ...candidate(dataset.id, dataset.version), node_id: 'root', port: 'output', sample_size: 10 },
        { signal: controller.signal },
      )
      const sample =
        response.status === 200 && response.data.nodes.find((n) => n.node_id === 'root' && n.port === 'output')
      if (!sample || sample.schema_only || sample.suppressed) throw new Error('无法预览明细')
      if (!controller.signal.aborted) setResult(sample)
    } catch {
      if (!controller.signal.aborted) fail(true)
    } finally {
      if (!controller.signal.aborted) setBusy(false)
    }
  }
  return (
    <div className="grid min-w-0 gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="secondary" isPending={busy} onPress={() => void preview()}>
          预览原表样例
        </Button>
        <span className="text-xs text-muted">仅显示本人有权查看的前 10 行，尚未应用选列和筛选。</span>
      </div>
      {error && (
        <p role="alert" className="text-danger">
          样例加载失败，请检查数据集授权和版本后重试。
        </p>
      )}
      {result && (result.rows.length ? <ResultTable result={result} /> : <p role="status">授权范围内暂无数据。</p>)}
    </div>
  )
}

export function DatabaseFields({
  dataset,
  selected,
  change,
}: {
  dataset: DatasetItem
  selected?: string[]
  change?: (columns: string[]) => void
}) {
  const [types, setTypes] = useState<NodeResult['columns']>()
  const [failed, fail] = useState(false)
  const { id, version } = dataset
  useEffect(() => {
    const controller = new AbortController()
    const signal = controller.signal
    void validateAnalysisDraft(candidate(id, version), { signal })
      .then((response) => {
        if (signal.aborted) return
        const result =
          response.status === 200 &&
          !response.data.issues.length &&
          response.data.nodes.find((n) => n.node_id === 'root' && n.port === 'output')
        if (!result) throw new Error('无法获取字段类型')
        setTypes(result.columns)
      })
      .catch(() => {
        if (!signal.aborted) fail(true)
      })
    return () => {
      controller.abort()
    }
  }, [id, version])
  const fields = Object.keys(dataset.columns)
  return (
    <section className="grid min-w-0 gap-3" aria-label="外表字段">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="font-medium">授权字段 · {formatNumber(fields.length)} 列</h3>
        {selected && change && (
          <Button
            size="sm"
            variant="ghost"
            onPress={() => {
              change(selected.length === fields.length ? [] : fields)
            }}
          >
            {selected.length === fields.length ? '取消全选' : '全选'}
          </Button>
        )}
      </div>
      {dataset.person_related && (
        <p role="status" className="text-muted">
          涉人外表仅提供字段结构。请按主部门保护汇总，不能预览明细、选列或筛选。
        </p>
      )}
      {failed ? (
        <p role="alert" className="text-danger">
          无法获取字段类型，请核对授权和外表结构。
        </p>
      ) : (
        !types && <p role="status">正在读取字段类型…</p>
      )}
      <div className="grid max-h-56 min-w-0 gap-x-4 overflow-y-auto rounded-md border border-separator px-3 sm:grid-cols-2">
        {fields.map((column) => (
          <div
            key={column}
            className="flex min-w-0 flex-wrap items-center justify-between gap-1 border-b border-separator py-2 last:border-0"
          >
            {selected && change ? (
              <ProCheckbox
                label={column}
                checked={selected.includes(column)}
                className="break-all"
                onChange={(checked) => {
                  change(fields.filter((name) => (name === column ? checked : selected.includes(name))))
                }}
              />
            ) : (
              <span className="break-all">{column}</span>
            )}
            <span className="text-xs break-all text-muted">
              {dataset.columns[column] === 'measure' ? '度量' : '维度'} {formatDataType(types?.[column])}
            </span>
          </div>
        ))}
      </div>
      {!dataset.person_related && types && (
        <Can permission="analysis:canvas:execute">
          <Sample dataset={dataset} />
        </Can>
      )}
    </section>
  )
}

export function DatabaseInput(props: Props) {
  const [id, select] = useState('')
  const person = props.draft.plan.nodes.some(
    (n) => n.type === 'dataset' && props.datasets.some((d) => d.id === n.config.dataset_id && d.person_related),
  )
  const tables = props.datasets.filter(
    (d) => (d.kind === 'external' || d.kind === 'file') && !(person && d.person_related),
  )
  const dataset = tables.find((d) => d.id === id)
  const picker = tables.length ? (
    <ProSelect
      label="只读外表与文件集"
      searchable
      placeholder="选择已授权的外部表或持久文件集"
      value={id}
      options={tables.map((d) => ({
        value: d.id,
        label: d.name,
        description:
          d.kind === 'file'
            ? `持久文件集 · v${String(d.input_version ?? 1)} · ${String(d.batch_count ?? 1)} 批`
            : d.person_related
              ? '涉人 · 仅按部门汇总'
              : '非涉人 · 可预览',
      }))}
      onChange={select}
    />
  ) : (
    <p role="status">暂无可添加的只读外表。请联系管理员授权外部数据集，一张画布只能有一个涉人入口。</p>
  )
  return <DatabaseForm {...props} key={`${id}-${String(dataset?.version)}`} dataset={dataset} picker={picker} />
}

function DatabaseForm({
  specs,
  draft,
  initial,
  close,
  apply,
  dataset,
  picker,
}: Props & { dataset?: DatasetItem; picker: React.ReactNode }) {
  const [columns, choose] = useState(() => Object.keys(dataset?.columns ?? {}))
  const [filter, enable] = useState(false)
  const [error, fail] = useState('')
  const main = structure(draft.plan, '', dataset ? [dataset] : [], {}, specs)
  const condition = specFor(specs, 'filter')
  const inputs = { main: { ...main, columns: main.columns.filter((key) => dataset?.filterable.includes(key)) } }
  const [values, change] = useState<Values>(() =>
    inputs.main.columns.length > 0 ? initialValues(condition, condition.form.properties, dataset, inputs) : {},
  )
  const [kind, setKind] = useState<Parameter['kind']>(() =>
    main.measures.includes(String(values.column)) ? 'number' : 'dimension',
  )
  const select = specFor(specs, 'select_rename')
  const project = !dataset?.person_related && columns.length < main.columns.length
  const extra = Number(filter) + Number(project)
  function submit() {
    if (!dataset) return
    if (draft.plan.nodes.length + extra > 64 || draft.plan.edges.length + extra > 128) {
      fail('添加后将超过画布节点或连线数量限制。')
      return
    }
    const datasetPrimary = specFor(specs, 'dataset').primary
    let next = updateNode(draft, source(initial.id, dataset.id))
    if (!dataset.person_related && filter) {
      const placed = placeNode({ ...next, port: datasetPrimary }, condition)
      const parsed = SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.safeParse({
        id: placed.selected,
        type: condition.type,
        config_version: condition.config_version,
        config: values,
      })
      if (
        !parsed.success ||
        parsed.data.type !== 'filter' ||
        (!parsed.data.config.parameter && parsed.data.config.value == null)
      ) {
        fail('请填写有效的筛选值或参数名。')
        return
      }
      const name = parsed.data.config.parameter
      if (name && draft.parameters.some((p) => p.name === name && p.kind !== kind)) {
        fail('同名参数的类型必须相同。')
        return
      }
      next = updateNode(placed, parsed.data, name ? { name, kind } : undefined)
    }
    if (project) {
      const upstreamPrimary = filter ? condition.primary : datasetPrimary
      const placed = placeNode({ ...next, port: upstreamPrimary }, select)
      next = updateNode(placed, {
        id: placed.selected,
        type: 'select_rename',
        config_version: select.config_version,
        config: { columns: Object.fromEntries(columns.map((k) => [k, k])) },
      })
    }
    apply(next)
  }
  return (
    <Dialog
      large
      title="配置数据库外表"
      close={close}
      submit={submit}
      action="应用"
      disabled={!dataset || !columns.length}
      error={error}
    >
      {picker}
      {dataset && (
        <DatabaseFields
          dataset={dataset}
          selected={dataset.person_related || !select.can_add ? undefined : columns}
          change={choose}
        />
      )}
      {dataset && !dataset.person_related && (
        <>
          {!columns.length && (
            <p role="alert" className="text-danger">
              请至少保留一列。
            </p>
          )}
          {!!inputs.main.columns.length && condition.can_add && (
            <ProCheckbox label="添加筛选条件" checked={filter} onChange={enable} />
          )}
          {filter && (
            <div className="grid min-w-0 gap-3 sm:grid-cols-2">
              <SchemaForm
                spec={condition}
                fields={condition.form.properties}
                inputs={inputs}
                values={values}
                change={change}
                kind={kind}
                setKind={setKind}
                readOnly={false}
              />
            </div>
          )}
          <p className="text-xs text-muted">应用时先筛选，再选列。画布会为这些操作添加独立节点，可双击继续编辑。</p>
        </>
      )}
    </Dialog>
  )
}
