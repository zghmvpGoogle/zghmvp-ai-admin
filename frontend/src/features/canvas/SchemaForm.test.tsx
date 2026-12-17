import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import { describe, expect, it, vi } from 'vitest'
import type { DatasetItem, Parameter } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { draftOf, placeNode, structure } from './model'
import { NodeEditor } from './NodeEditor'
import { NodeLibrary } from './NodeLibrary'
import { allowed, catalogue, createNode, initialValues, specFor, type Values } from './schema'
import { SchemaForm } from './SchemaForm'

vi.mock('./CodeEditor', () => ({
  SqlEditor: ({ value }: { value: string }) => <code aria-label="SQL">{value}</code>,
  PythonEditor: ({ value }: { value: string }) => <code aria-label="Python">{value}</code>,
}))
const items = ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items
const specs = catalogue(items)
const dataset: DatasetItem = {
  id: '42d8d8c6-f8ae-4130-91f9-0e41799841d4',
  name: '部门概况',
  person_related: false,
  kind: 'external',
  group_by: ['department_name'],
  columns: { department_name: 'dimension', sales: 'measure', cost: 'measure' },
  version: 1,
  filterable: [],
  can_edit: true,
}
const main = structure(draftOf().plan, '', [dataset], {}, specs)
const person = structure(draftOf().plan, '', [{ ...dataset, person_related: true }], {}, specs)
function Form({
  type,
  personal = false,
  lookup = false,
  invalidFields,
}: {
  type: string
  personal?: boolean
  lookup?: boolean
  invalidFields?: string[]
}) {
  const spec = specFor(specs, type)
  const source = lookup
    ? {
        ...person,
        lookupPending: true,
        dimensions: ['department_name', 'level'],
        columns: [...person.columns, 'level'],
      }
    : personal
      ? type === 'formula'
        ? { ...person, grouped: true, personal: false }
        : person
      : main
  const [values, change] = useState<Values>(() => ({
    ...createNode(spec, 'node', dataset, { main: source, left: source, right: main }).config,
  }))
  const [kind, setKind] = useState<Parameter['kind']>('dimension')
  return (
    <SchemaForm
      spec={spec}
      fields={spec.form.properties}
      invalidFields={invalidFields}
      inputs={{ main: source, left: source, right: main }}
      dataset={dataset}
      kind={kind}
      setKind={setKind}
      values={values}
      change={change}
      readOnly={false}
    />
  )
}

describe('按节点目录生成表单', () => {
  it.each([
    ['dataset', '部门概况 · 3 列'],
    ['filter', '参数名'],
    ['split', '参数名'],
    ['sort', '降序'],
    ['trim', '清理位置'],
    ['convert_type', '原文本日期格式'],
    ['missing_values', '空值处理方式'],
    ['validate_unique', '判重列（可多选）'],
    ['deduplicate', '优先排序列'],
    ['output', '默认展示'],
    ['chart', '横轴或分类维度'],
    ['post_calc', '分母'],
    ['aggregate', '汇总方式'],
    ['select_rename', 'sales'],
    ['sql', /SELECT count/],
    ['python', /pl.col\("sales"\)/],
  ] as const)('渲染 %s 的配置控件', (type, text) => {
    render(<Form type={type} />)
    expect(screen.getAllByText(text).length).toBeGreaterThan(0)
  })
  it.each(['trim', 'convert_type', 'missing_values', 'validate_unique', 'deduplicate'])(
    '整理节点 %s 拒绝涉人输入和保护汇总',
    (type) => {
      const spec = specFor(specs, type)
      expect(allowed(spec, main)).toBe(true)
      expect(allowed(spec, person)).toBe(false)
      expect(allowed(spec, { ...person, personal: false, grouped: true })).toBe(false)
    },
  )
  it('在光标处替换公式字段，涉人输入只列出度量', async () => {
    const user = userEvent.setup()
    const formula = specFor(specs, 'formula')
    expect(allowed(formula, main)).toBe(true)
    expect(allowed(formula, person)).toBe(false)
    expect(allowed(formula, { ...person, grouped: true, personal: false })).toBe(true)
    expect(allowed(formula, { ...person, grouped: true, personal: false, measures: [] })).toBe(false)
    render(<Form type="formula" personal />)
    const field = screen.getByRole<HTMLTextAreaElement>('textbox', { name: '公式' })
    expect(field).toHaveValue('sales')
    await user.type(field, ' + sales')
    field.setSelectionRange(8, 13)
    await user.click(screen.getByRole('button', { name: 'cost' }))
    expect(field).toHaveValue('sales + cost')
    expect(screen.queryByRole('button', { name: 'department_name' })).toBeNull()
  })
  it('图表要求上游已汇总，分类和度量按列角色初始化', () => {
    const spec = specFor(specs, 'chart')
    expect(allowed(spec, main)).toBe(false)
    expect(allowed(spec, { ...main, grouped: true })).toBe(true)
    expect(createNode(spec, 'chart', dataset, { main }).config).toMatchObject({
      chart_type: 'bar',
      axis: 'department_name',
      measures: ['sales'],
    })
    render(<Form type="chart" />)
    expect(screen.getByRole('checkbox', { name: 'sales' })).toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'cost' })).not.toBeChecked()
  })
  it('保存校验问题高亮对应字段，示例保留空条件规则', () => {
    render(<Form type="split" invalidFields={['column']} />)
    expect(screen.getByRole('alert')).toHaveTextContent('请检查筛选列')
    expect(specFor(specs, 'filter').form.properties.value?.['x-visible-if']).toEqual({
      parameter: { empty: true },
      op: ['eq', 'ne', 'gt', 'ge', 'lt', 'le'],
    })
    expect(specFor(specs, 'filter').form.properties.values?.['x-visible-if']).toEqual({
      op: ['in', 'not_in'],
    })
  })
  it('根据端口选择度量，配置错误直接报错', () => {
    const spec = specFor(specs, 'post_calc')
    const fields = {
      pick: { title: '右表度量', 'x-widget': 'column', 'x-port': 'right', 'x-role': 'measures' },
    } as const
    expect(initialValues(spec, fields, dataset, { main, right: { ...main, measures: ['total'] } })).toEqual({
      pick: 'total',
    })
    expect(() => initialValues(spec, fields, dataset, { main })).toThrow('上游端口')
  })
  it('关联初始化分别使用实际连接的左右表，不能把左表列复制给右表', () => {
    const spec = specFor(specs, 'join')
    const right = { ...main, columns: ['region_key'], dimensions: ['region_key'], measures: [] }
    expect(createNode(spec, 'pair', dataset, { main, left: main, right }).config).toMatchObject({
      left_key: 'department_name',
      right_key: 'region_key',
    })
  })
  it('查维左键只提供主部门，查维列只能附加为分组标签', async () => {
    const user = userEvent.setup()
    const form = render(<Form type="lookup" personal />)
    const key = screen.getByRole('button', { name: /左表匹配列/ })
    expect(key).toHaveTextContent('department_name')
    await user.click(key)
    expect(await screen.findByRole('option', { name: /department_name/ })).toBeVisible()
    expect(screen.queryByRole('option', { name: /sales|cost/ })).toBeNull()
    form.unmount()
    render(<Form type="aggregate" lookup />)
    expect(screen.getByText('按主部门汇总，可附加部门标签')).toBeVisible()
    expect(screen.queryByRole('checkbox', { name: /department_name|sales/ })).toBeNull()
    const label = screen.getByRole('checkbox', { name: 'level' })
    await user.click(label)
    expect(label).toBeChecked()
    expect(screen.queryByText('度量列')).toBeNull()
  })
  it('涉人汇总固定部门和去重人数，嵌套配置行可增删', async () => {
    const user = userEvent.setup()
    render(<Form type="aggregate" personal />)
    expect(screen.getByText('仅按部门汇总')).toBeVisible()
    expect(screen.getByRole('button', { name: /汇总方式/ })).toHaveTextContent('去重人数')
    expect(screen.queryByText('度量列')).toBeNull()
    await user.click(screen.getByRole('button', { name: '添加度量' }))
    expect(screen.getByDisplayValue('total_2')).toBeVisible()
    const [remove] = screen.getAllByRole('button', { name: '移除度量' })
    if (!remove) throw new Error('缺少移除按钮')
    await user.click(remove)
    expect(screen.queryByDisplayValue('total')).toBeNull()
  })
  it('数值筛选可切换参数和字面量，文本条件只显示参数', async () => {
    const user = userEvent.setup()
    render(<Form type="filter" />)
    expect(screen.queryByText('运行时填写参数')).toBeNull()
    await user.click(screen.getByRole('button', { name: /筛选列/ }))
    await user.click(await screen.findByRole('option', { name: /sales/ }))
    await user.click(screen.getByText('运行时填写参数'))
    expect(screen.getByText('筛选值')).toBeVisible()
    expect(screen.queryByText('参数名')).toBeNull()
    await user.click(screen.getByText('运行时填写参数'))
    expect(screen.getByDisplayValue('condition')).toBeVisible()
    expect(screen.queryByText('筛选值')).toBeNull()
  })
  it('无部门域映射的外部业务数据集文本筛选支持切换并编辑字面量', async () => {
    const user = userEvent.setup()
    const businessDataset: DatasetItem = {
      ...dataset,
      name: '市场采价业务表',
      has_department_mapping: false,
      columns: { region: 'dimension', price: 'measure' },
      group_by: ['region'],
    }
    const businessSource = structure(draftOf().plan, '', [businessDataset], {}, specs)
    function BusinessFilterForm() {
      const spec = specFor(specs, 'filter')
      const [values, change] = useState<Values>(() => ({
        ...createNode(spec, 'node', businessDataset, { main: businessSource }).config,
      }))
      const [kind, setKind] = useState<Parameter['kind']>('dimension')
      return (
        <SchemaForm
          spec={spec}
          fields={spec.form.properties}
          inputs={{ main: businessSource }}
          dataset={businessDataset}
          kind={kind}
          setKind={setKind}
          values={values}
          change={change}
          readOnly={false}
        />
      )
    }
    render(<BusinessFilterForm />)
    await user.click(screen.getByText('运行时填写参数'))
    const literalInput = screen.getByRole('textbox', { name: '筛选值' })
    expect(literalInput).toBeVisible()
    await user.type(literalInput, '华东区')
    expect(literalInput).toHaveValue('华东区')
  })
  it('只读查看已连线的空配置时不显示默认筛选列与参数', async () => {
    const root = placeNode(draftOf(), specFor(specs, 'dataset'), undefined, dataset)
    const draft = placeNode({ ...root, port: 'output' }, specFor(specs, 'filter'))
    const initial = draft.plan.nodes.at(-1)
    if (!initial) throw new Error('未找到筛选节点')
    const props = {
      draft,
      initial,
      specs,
      dataset,
      datasets: [dataset],
      schema: {},
      results: {},
      close: vi.fn(),
      apply: vi.fn(),
      pending: false,
      issues: [],
    }
    const { rerender } = render(<NodeEditor {...props} readOnly />)
    expect(await screen.findByText('该节点尚未配置。')).toBeVisible()
    expect(screen.queryByRole('button', { name: /筛选列|应用/ })).toBeNull()
    expect(screen.queryByDisplayValue('condition')).toBeNull()
    rerender(<NodeEditor {...props} readOnly={false} />)
    expect(await screen.findByRole('button', { name: /筛选列/ })).toHaveTextContent('department_name')
    expect(screen.getByDisplayValue('condition')).toBeVisible()
  })
  it('目录按权限与弃用状态隐藏，拖入不受选中节点影响，支持搜索说明', async () => {
    const user = userEvent.setup()
    const visible = catalogue(
      items.map((item) => ({ ...item, deprecated: item.type === 'sort', can_add: !item.author_only })),
    )
    render(<NodeLibrary specs={visible} disabled={false} add={vi.fn()} />)
    expect(screen.queryByText('Python')).toBeNull()
    expect(screen.queryByText('排序')).toBeNull()
    expect(screen.getByRole('button', { name: '筛选' })).toBeEnabled()
    expect(allowed(specFor(specs, 'filter'), person)).toBe(false)
    expect(allowed(specFor(specs, 'filter'), { ...person, personal: false, grouped: true })).toBe(false)
    await user.type(screen.getByRole('textbox', { name: '搜索节点' }), '求和')
    expect(screen.getByRole('button', { name: '分组汇总' })).toBeEnabled()
    expect(screen.queryByText('筛选')).toBeNull()
  })

  it('上游删列或改名后，mapping、groups、column 显示失效列并支持清理', async () => {
    const user = userEvent.setup()
    // 1. select_rename mapping 含失效列
    function MappingForm() {
      const spec = specFor(specs, 'select_rename')
      const [values, change] = useState<Values>({
        columns: { removed_col: 'old_alias', sales: 'sales' },
      })
      return (
        <SchemaForm
          spec={spec}
          fields={spec.form.properties}
          inputs={{ main }}
          dataset={dataset}
          kind="dimension"
          setKind={vi.fn()}
          values={values}
          change={change}
          readOnly={false}
        />
      )
    }
    const { unmount } = render(<MappingForm />)
    expect(screen.getByText(/removed_col → old_alias（上游已移除）/)).toBeVisible()
    await user.click(screen.getByRole('button', { name: '清理全部失效列' }))
    expect(screen.queryByText(/removed_col/)).toBeNull()
    unmount()

    // 2. aggregate groups 含失效列 + 切换汇总操作保留仍合法的度量列 + 新增 alias 不重名
    function AggregateForm() {
      const spec = specFor(specs, 'aggregate')
      const [values, change] = useState<Values>({
        groups: ['department_name', 'deleted_group'],
        measures: [{ op: 'sum', column: 'cost', alias: 'total' }],
        display: 'table',
      })
      return (
        <SchemaForm
          spec={spec}
          fields={spec.form.properties}
          inputs={{ main }}
          dataset={dataset}
          kind="dimension"
          setKind={vi.fn()}
          values={values}
          change={change}
          readOnly={false}
        />
      )
    }
    const aggView = render(<AggregateForm />)
    expect(screen.getByText(/deleted_group/)).toBeVisible()
    await user.click(screen.getByRole('button', { name: '清理失效列' }))
    expect(screen.queryByText(/deleted_group/)).toBeNull()
    // 切换汇总方式 sum -> avg 时必须保留仍合法的度量列 cost（不重置为 sales）
    await user.click(screen.getByRole('button', { name: /汇总方式/ }))
    await user.click(await screen.findByRole('option', { name: '平均值' }))
    expect(screen.getByRole('button', { name: /度量列/ })).toHaveTextContent('cost')
    // 新增度量自动跳过已占用的 total
    await user.click(screen.getByRole('button', { name: '添加度量' }))
    expect(screen.getByDisplayValue('total_2')).toBeVisible()
    await user.click(screen.getByRole('button', { name: '添加度量' }))
    expect(screen.getByDisplayValue('total_3')).toBeVisible()
    aggView.unmount()

    // 3. column 控件含失效列
    function FilterForm() {
      const spec = specFor(specs, 'filter')
      const [values, change] = useState<Values>({
        column: 'renamed_col',
        op: 'eq',
        parameter: 'p1',
        value: null,
      })
      return (
        <SchemaForm
          spec={spec}
          fields={spec.form.properties}
          inputs={{ main }}
          dataset={dataset}
          kind="dimension"
          setKind={vi.fn()}
          values={values}
          change={change}
          readOnly={false}
        />
      )
    }
    render(<FilterForm />)
    expect(screen.getByText(/renamed_col.*在上游已删除或改名/)).toBeVisible()
    await user.click(screen.getByRole('button', { name: '清理失效列' }))
    expect(screen.queryByText(/renamed_col/)).toBeNull()
  })

  it('打开已配置节点无改动点击应用直接关闭，不写入位置也不产生假脏', async () => {
    const user = userEvent.setup()
    const root = placeNode(draftOf(), specFor(specs, 'dataset'), undefined, dataset)
    const draft = {
      ...root,
      plan: {
        ...root.plan,
        positions: undefined,
      },
    }
    const initial = draft.plan.nodes[0]
    if (!initial) throw new Error('缺少数据源节点')
    const apply = vi.fn()
    const close = vi.fn()
    render(
      <NodeEditor
        draft={draft}
        initial={initial}
        specs={specs}
        dataset={dataset}
        datasets={[dataset]}
        schema={{}}
        results={{}}
        close={close}
        apply={apply}
        readOnly={false}
        pending={false}
        issues={[]}
      />,
    )
    // 不展示水平位置、垂直位置字段
    expect(screen.queryByLabelText(/水平位置|垂直位置/)).toBeNull()
    await user.click(screen.getByRole('button', { name: '应用' }))
    expect(apply).not.toHaveBeenCalled()
    expect(close).toHaveBeenCalledTimes(1)
  })
})
