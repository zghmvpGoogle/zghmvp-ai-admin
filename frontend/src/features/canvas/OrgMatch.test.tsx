import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import { describe, expect, it, vi } from 'vitest'
import type { DatasetItem, NodeSpec, Parameter } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { NodeEditor } from './NodeEditor'
import { NodeInspector } from './NodeInspector'
import { NodeLibrary } from './NodeLibrary'
import { SchemaForm } from './SchemaForm'
import { canConnectReason, draftOf, issueMessage, structure, validateDraft, type Draft, type Step } from './model'
import { allowed, catalogue, createNode, orgMatchOutputColumns, specFor, type Values } from './schema'

// 镜像后端 OrgMatchNode 注册目录规格（主协调者集成后将由 pnpm api:generate 同步入样例）
const ORG_MATCH_SPEC: NodeSpec = {
  type: 'org_match',
  label: '经办与部门匹配',
  category: '组合数据',
  description: '按经办工号或授权部门标识/名称左关联组织资料，保留业务原行，禁止姓名猜测与覆盖历史归属',
  icon: 'lookup',
  privacy: 'row_filter',
  transform: 'identity',
  inputs: [{ name: 'main', label: '输入', kind: 'table', required: true, multiple: false }],
  outputs: [{ name: 'output', label: '输出', kind: 'table', required: false, multiple: true }],
  min_measures: 0,
  requires_grouped: false,
  author_only: false,
  config_version: 1,
  deprecated: false,
  deprecated_message: null,
  replaced_by: null,
  can_add: true,
  config_schema: {
    additionalProperties: false,
    properties: {
      mode: {
        default: 'employee_no',
        description: '按唯一经办工号精确匹配员工，或直接按授权部门标识/名称匹配部门，禁止按姓名猜测。',
        enum: ['employee_no', 'department'],
        title: '匹配模式',
        type: 'string',
        'x-labels': {
          employee_no: '按经办工号匹配员工',
          department: '按部门标识/名称匹配部门',
        },
      },
      left_key: {
        description: '选择业务表中的文本列（工号保留前导零，绝不转整型）。',
        title: '左表匹配列',
        type: 'string',
        'x-port': 'main',
        'x-role': 'dimensions',
        'x-widget': 'column',
      },
      department_match_by: {
        default: 'id',
        description: '推荐按部门 ID 或外部编码精确匹配；按名称匹配时不同上级下同名部门禁止静默选取。',
        enum: ['id', 'code', 'name'],
        title: '部门匹配依据',
        type: 'string',
        'x-labels': {
          id: '部门 ID（稳定标识）',
          code: '部门外部编码',
          name: '部门名称（同名冲突拦截）',
        },
        'x-visible-if': { mode: 'department' },
      },
      include_primary_department: {
        default: false,
        description: '独立输出当前主部门列，绝不覆盖左表历史经办部门列，也不回填历史归属。',
        title: '附带经办人当前主部门（非历史归属，需另核部门读权）',
        type: 'boolean',
        'x-visible-if': { mode: 'employee_no' },
      },
      include_status: {
        default: false,
        description: '附带经办人在本租户的成员状态（active / disabled）。',
        title: '附带经办人在职状态',
        type: 'boolean',
        'x-visible-if': { mode: 'employee_no' },
      },
      on_conflict: {
        default: 'reject',
        description: '不同上级下存在同名部门或右表键重复时禁止静默选首条或展开倍增行数。',
        enum: ['reject', 'mark_pending'],
        title: '冲突处理方式',
        type: 'string',
        'x-labels': {
          reject: '阻断并报错',
          mark_pending: '标为待核对（保留原行并置空匹配列）',
        },
      },
      output_prefix: {
        default: 'matched',
        description: '用于隔离输出列名，避免覆盖左表原有历史经办部门或业务字段。',
        title: '输出列前缀',
        type: 'string',
      },
    },
    required: ['left_key'],
    title: 'OrgMatchConfig',
    type: 'object',
  },
}

const baseItems = ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items
const specs = catalogue([...baseItems, ORG_MATCH_SPEC])

const marketDataset: DatasetItem = {
  id: '00000000-0000-4000-8000-000000000801',
  name: '市场报价采集表',
  kind: 'external',
  version: 1,
  columns: {
    collect_id: 'dimension',
    store: 'dimension',
    collector_emp_no: 'dimension',
    recorded_department: 'dimension',
    price: 'measure',
  },
  group_by: ['collect_id', 'store', 'collector_emp_no', 'recorded_department'],
  filterable: ['collect_id', 'store', 'collector_emp_no', 'recorded_department', 'price'],
  person_related: false,
  can_edit: true,
}

describe('Q56 经办与部门匹配节点（org_match）前端画布支持', () => {
  it('节点库将 org_match 归入「组合与关联」，且拒绝涉人上游接入', () => {
    render(<NodeLibrary specs={specs} disabled={false} add={vi.fn()} />)
    expect(screen.getByRole('button', { name: '经办与部门匹配' })).toBeEnabled()

    const spec = specFor(specs, 'org_match')
    const nonPerson = structure(draftOf().plan, '', [marketDataset], {}, specs)
    const person = structure(draftOf().plan, '', [{ ...marketDataset, person_related: true }], {}, specs)
    expect(allowed(spec, nonPerson)).toBe(true)
    expect(allowed(spec, person)).toBe(false)
  })

  it('SchemaForm 支持工号与部门匹配模式切换，并按条件显示并重置专属选项', async () => {
    const user = userEvent.setup()
    const spec = specFor(specs, 'org_match')
    const main = structure(draftOf().plan, '', [marketDataset], {}, specs)
    const initial = createNode(spec, 'step_org', marketDataset, { main })

    function Harness() {
      const [values, change] = useState<Values>({ ...initial.config })
      const [kind, setKind] = useState<Parameter['kind']>('dimension')
      return (
        <SchemaForm
          spec={spec}
          fields={spec.form.properties}
          inputs={{ main }}
          dataset={marketDataset}
          kind={kind}
          setKind={setKind}
          values={values}
          change={change}
          readOnly={false}
        />
      )
    }

    render(<Harness />)
    // 默认工号模式：展示「当前主部门（非历史归属）」复选框，不展示部门匹配依据
    const deptCheck = screen.getByRole('checkbox', { name: /当前主部门（非历史归属/ })
    expect(deptCheck).toBeVisible()
    expect(screen.queryByRole('button', { name: /部门匹配依据/ })).toBeNull()
    await user.click(deptCheck)
    expect(deptCheck).toBeChecked()

    // 切换为部门匹配模式：隐藏员工选项，展示部门匹配依据（ProSelect）
    await user.click(screen.getByRole('button', { name: /匹配模式/ }))
    await user.click(await screen.findByRole('option', { name: '按部门标识/名称匹配部门' }))
    expect(screen.queryByRole('checkbox', { name: /当前主部门（非历史归属/ })).toBeNull()
    expect(screen.getByRole('button', { name: /部门匹配依据/ })).toBeVisible()
  })

  it('NodeInspector 明确标注「当前主部门（非历史归属）」提示与新增输出列预览', () => {
    const orgNode = {
      id: 'step_org',
      type: 'org_match',
      config_version: 1,
      config: {
        mode: 'employee_no',
        left_key: 'collector_emp_no',
        department_match_by: 'id',
        include_primary_department: true,
        include_status: true,
        on_conflict: 'mark_pending',
        output_prefix: 'org',
      },
    } as unknown as Step
    const draft: Draft = {
      selected: 'step_org',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: marketDataset.id } }, orgNode],
        edges: [
          { id: 'e1', source: 'root', source_port: 'output', target: 'step_org', target_port: 'main', ordinal: 0 },
        ],
      },
    }

    render(
      <NodeInspector
        specs={specs}
        draft={draft}
        datasets={[marketDataset]}
        schema={{}}
        results={{}}
        issues={[]}
        editable
        busy={false}
        onCommit={vi.fn()}
        onOpenModal={vi.fn()}
        onLocateNode={vi.fn()}
        onCollapse={vi.fn()}
      />,
    )

    expect(within(screen.getByRole('note')).getByText('当前主部门（非历史归属）')).toBeVisible()
    expect(screen.getAllByText('当前主部门（非历史归属）')).toHaveLength(2)
    expect(screen.getByText(/严禁覆盖左表原有历史经办部门列/)).toBeVisible()
    expect(screen.getByText('org_current_primary_department')).toBeVisible()
    expect(screen.getByText('org_employee_no')).toBeVisible()
    expect(screen.getByText('org_match_status')).toBeVisible()
  })

  it('structure、validateDraft 与 issueMessage 正确推导输出列并拦截非法姓名猜测配置', () => {
    const validOrg = {
      id: 'm_emp',
      type: 'org_match',
      config_version: 1,
      config: {
        mode: 'employee_no',
        left_key: 'collector_emp_no',
        department_match_by: 'id',
        include_primary_department: true,
        include_status: false,
        on_conflict: 'reject',
        output_prefix: 'matched',
      },
    } as unknown as Step
    const rootNode: Step = {
      id: 'root',
      type: 'dataset',
      config_version: 1,
      config: { dataset_id: marketDataset.id },
    }
    const draft: Draft = {
      selected: 'm_emp',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [rootNode, validOrg],
        edges: [{ id: 'e1', source: 'root', source_port: 'output', target: 'm_emp', target_port: 'main', ordinal: 0 }],
      },
    }

    expect(validateDraft(draft, specs)).toBeUndefined()
    const inferred = structure(draft.plan, 'm_emp', [marketDataset], {}, specs)
    expect(inferred.columns).toContain('matched_employee_no')
    expect(inferred.columns).toContain('matched_employee_name')
    expect(inferred.columns).toContain('matched_current_primary_department')
    expect(inferred.dimensions).toContain('matched_current_primary_department')

    // 禁止按姓名猜测模式
    const invalidDraft: Draft = {
      ...draft,
      plan: {
        ...draft.plan,
        nodes: [
          rootNode,
          {
            id: 'm_emp',
            type: 'org_match',
            config_version: 1,
            config: { mode: 'display_name', left_key: 'collector_emp_no' },
          } as unknown as Step,
        ],
      },
    }
    expect(validateDraft(invalidDraft, specs)).toContain('经办与部门匹配')

    expect(orgMatchOutputColumns({ mode: 'department', output_prefix: 'dept', on_conflict: 'mark_pending' })).toEqual([
      { name: 'dept_department_id', note: '部门 ID' },
      { name: 'dept_department_name', note: '部门名称' },
      { name: 'dept_parent_department_name', note: '上级部门' },
      { name: 'dept_match_status', note: '匹配/待核对状态' },
    ])

    expect(issueMessage({ code: 'combine_forbidden' })).toContain('组合授权')
    expect(issueMessage({ code: 'org_match_ambiguous_department' })).toContain('同名部门')
    expect(issueMessage({ code: 'org_match_column_conflict' })).toContain('覆盖历史部门')
  })

  it('纯数值上游接入 org_match 不得抛 Zod parse 异常，应友好提示所需文本列', () => {
    const numericDataset: DatasetItem = {
      id: '00000000-0000-4000-8000-000000000809',
      name: '纯数值指标表',
      kind: 'external',
      version: 1,
      columns: {
        amount: 'measure',
        quantity: 'measure',
      },
      group_by: [],
      filterable: ['amount', 'quantity'],
      person_related: false,
      can_edit: true,
    }

    const spec = specFor(specs, 'org_match')
    const rootNode: Step = {
      id: 'root',
      type: 'dataset',
      config_version: 1,
      config: { dataset_id: numericDataset.id },
    }
    const numericMain = structure(
      { schema_version: 2, nodes: [rootNode], edges: [] },
      'root',
      [numericDataset],
      {},
      specs,
    )
    expect(numericMain.columns).toEqual(['amount', 'quantity'])
    expect(numericMain.dimensions).toEqual([])

    // 1. allowed 与 canConnectReason 必须拦截纯数值上游并说明需要文本列
    expect(allowed(spec, numericMain)).toBe(false)
    const emptyOrg = {
      id: 'step_org',
      type: 'org_match',
      config_version: 1,
      config: {},
    } as unknown as Step
    const disconnectedPlan = {
      schema_version: 2 as const,
      nodes: [rootNode, emptyOrg],
      edges: [],
    }
    const reason = canConnectReason(
      disconnectedPlan,
      { source: 'root', sourceHandle: 'output', target: 'step_org', targetHandle: 'main' },
      { specs, datasets: [numericDataset], schema: {} },
    )
    expect(reason).toContain('文本')
    expect(reason).toContain('数值列')

    // 2. 直接调用 createNode 时不得泄漏原始 ZodError，必须抛出友好中文错误说明缺少文本列
    expect(() => createNode(spec, 'step_org', numericDataset, { main: numericMain })).toThrow(/文本/)
    try {
      createNode(spec, 'step_org', numericDataset, { main: numericMain })
    } catch (err) {
      expect((err as Error).name).not.toBe('ZodError')
    }

    // 3. 当 org_match 已连在纯数值上游时，NodeInspector 与 NodeEditor 均不得崩溃，且友好展示所需文本列提示
    const connectedDraft: Draft = {
      selected: 'step_org',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [rootNode, emptyOrg],
        edges: [
          { id: 'e1', source: 'root', source_port: 'output', target: 'step_org', target_port: 'main', ordinal: 0 },
        ],
      },
    }

    const inspectorView = render(
      <NodeInspector
        specs={specs}
        draft={connectedDraft}
        datasets={[numericDataset]}
        schema={{}}
        results={{}}
        issues={[]}
        editable
        busy={false}
        onCommit={vi.fn()}
        onOpenModal={vi.fn()}
        onLocateNode={vi.fn()}
        onCollapse={vi.fn()}
      />,
    )
    expect(screen.getByRole('status')).toHaveTextContent(/文本.*数值列|数值列.*文本/)
    inspectorView.unmount()

    render(
      <NodeEditor
        specs={specs}
        draft={connectedDraft}
        initial={emptyOrg}
        datasets={[numericDataset]}
        schema={{}}
        results={{}}
        issues={[]}
        readOnly={false}
        pending={false}
        apply={vi.fn()}
        close={vi.fn()}
      />,
    )
    expect(screen.getByRole('status')).toHaveTextContent(/文本.*数值列|数值列.*文本/)
    expect(screen.getByRole('button', { name: '应用' })).toBeDisabled()
  })
})
