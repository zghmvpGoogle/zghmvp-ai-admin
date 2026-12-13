import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { DatasetItem } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { sessionStore } from '@/stores/session-store'
import { contentOf } from './drafts'
import { draftOf, placeNode, validateDraft, type Draft } from './model'
import { NodeEditor } from './NodeEditor'
import { NodeLibrary } from './NodeLibrary'
import { catalogue, databaseInput, specFor } from './schema'

const api = vi.hoisted(() => ({ validateAnalysisDraft: vi.fn(), previewAnalysisDraft: vi.fn() }))
vi.mock('@/api/generated/react-query/analysis/analysis', () => api)
const specs = catalogue(ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items)
const external: DatasetItem = {
  id: '42d8d8c6-f8ae-4130-91f9-0e41799841d4',
  name: '业务月报',
  person_related: false,
  kind: 'external',
  group_by: ['region'],
  columns: { region: 'dimension', sales: 'measure' },
  version: 4,
  filterable: ['region', 'sales'],
  can_edit: false,
}
const person = {
  ...external,
  id: '42d8d8c6-f8ae-4130-91f9-0e41799841d5',
  name: '涉人报表',
  person_related: true,
  filterable: [],
}
const builtin: DatasetItem = {
  ...external,
  id: '42d8d8c6-f8ae-4130-91f9-0e41799841d6',
  kind: 'departments',
  name: '部门内置视图',
}
const root = {
  node_id: 'root',
  port: 'output',
  columns: { region: 'String', sales: 'Float64' },
  schema_only: true,
  rows: [],
}
beforeEach(() => {
  api.validateAnalysisDraft.mockResolvedValue({ status: 200, data: { nodes: [root], issues: [] } })
  api.previewAnalysisDraft.mockResolvedValue({
    status: 200,
    data: { nodes: [{ ...root, schema_only: false, rows: [{ region: '华东', sales: 150 }] }] },
  })
})
afterEach(() => {
  vi.clearAllMocks()
  sessionStore.getState().reset()
})

function mount(datasets = [external, person, builtin], base = draftOf()) {
  const draft = placeNode(base, specFor(specs, databaseInput), { x: 24, y: 18 })
  const initial = draft.plan.nodes.at(-1)
  if (!initial) throw new Error('缺少数据库入口')
  const apply = vi.fn<(draft: Draft) => void>()
  render(
    <NodeEditor
      draft={draft}
      initial={initial}
      specs={specs}
      datasets={datasets}
      schema={{}}
      results={{}}
      close={vi.fn()}
      apply={apply}
      readOnly={false}
      pending={false}
      issues={[]}
    />,
  )
  return apply
}

it('数据库输入可搜索和添加，沿用目录权限', async () => {
  const add = vi.fn()
  const user = userEvent.setup()
  render(<NodeLibrary specs={specs} disabled={false} add={add} />)
  await user.type(screen.getByRole('textbox', { name: '搜索节点' }), '数据库')
  await user.click(screen.getByRole('button', { name: '数据库输入' }))
  expect(add).toHaveBeenCalledWith(specFor(specs, databaseInput))
})

it('只显示授权外表，推导结构并把筛选和选列作为独立节点一次应用', async () => {
  const user = userEvent.setup()
  const apply = mount()
  await user.click(screen.getByRole('button', { name: /只读外表/ }))
  expect(screen.queryByText(builtin.name)).toBeNull()
  await user.click(await screen.findByRole('option', { name: /业务月报/ }))
  expect(await screen.findByText(/Float64/)).toBeVisible()
  expect(screen.queryByText('预览原表样例')).toBeNull()
  expect(api.validateAnalysisDraft).toHaveBeenCalledWith(
    {
      dataset_versions: { [external.id]: 4 },
      definition: {
        schema_version: 2,
        edges: [],
        nodes: [{ id: 'root', config_version: 1, type: 'dataset', config: { dataset_id: external.id } }],
      },
    },
    expect.anything(),
  )
  await user.click(screen.getByRole('checkbox', { name: 'region' }))
  await user.click(screen.getByRole('checkbox', { name: '添加筛选条件' }))
  await user.click(screen.getByRole('button', { name: '应用' }))
  expect(apply).toHaveBeenCalledTimes(1)
  const next = apply.mock.calls[0]?.[0]
  if (!next) throw new Error('未应用选列与筛选')
  expect(next.plan.nodes.map((n) => n.type)).toEqual(['dataset', 'filter', 'select_rename'])
  expect(next.plan.nodes.map((n) => n.config)).toMatchObject([
    { dataset_id: external.id },
    { column: 'region', parameter: 'condition' },
    { columns: { sales: 'sales' } },
  ])
  expect(next.parameters).toEqual([{ name: 'condition', kind: 'dimension' }])
  expect(next.plan.positions?.root).toEqual({ x: 24, y: 18 })
  expect(next.plan.edges.map((e) => [e.source, e.target])).toEqual([
    ['root', 'step_2'],
    ['step_2', 'step_3'],
  ])
  expect(contentOf(next, { [external.id]: 4 }).dataset_versions).toEqual({ [external.id]: 4 })
  expect(validateDraft(next, specs)).toBeUndefined()
})

it('有执行权限时按需预览，切换涉人表清空样例且仅给出字段结构', async () => {
  const user = userEvent.setup()
  sessionStore
    .getState()
    .setSession({ ...responseExamples.getCurrentSession['200'], menus: [], permissions: ['analysis:canvas:execute'] })
  const apply = mount()
  await user.click(screen.getByRole('button', { name: /只读外表/ }))
  await user.click(await screen.findByRole('option', { name: /业务月报/ }))
  const preview = await screen.findByRole('button', { name: '预览原表样例' })
  expect(api.previewAnalysisDraft).not.toHaveBeenCalled()
  await user.click(preview)
  expect(await screen.findByText('华东')).toBeVisible()
  expect(api.previewAnalysisDraft).toHaveBeenCalledWith(
    expect.objectContaining({ sample_size: 10, dataset_versions: { [external.id]: 4 } }),
    expect.anything(),
  )
  await user.click(screen.getByRole('button', { name: /只读外表/ }))
  await user.click(await screen.findByRole('option', { name: /涉人报表/ }))
  expect(await screen.findByText(/涉人外表仅提供字段结构/)).toBeVisible()
  expect(screen.queryByRole('checkbox')).toBeNull()
  expect(screen.queryByText('华东')).toBeNull()
  expect(screen.queryByText('预览原表样例')).toBeNull()
  await user.click(screen.getByRole('button', { name: '应用' }))
  expect(apply.mock.calls[0]?.[0].plan.nodes).toEqual([
    { type: 'dataset', id: 'root', config_version: 1, config: { dataset_id: person.id } },
  ])
})

it('已有涉人入口时排除所有涉人表', () => {
  mount([person, builtin], placeNode(draftOf(), specFor(specs, 'dataset'), undefined, person))
  expect(screen.getByText(/暂无可添加的只读外表/)).toBeVisible()
  expect(screen.getByRole('button', { name: '应用' })).toBeDisabled()
})
