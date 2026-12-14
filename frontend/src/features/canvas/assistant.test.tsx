import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { UIMessage } from 'ai'
import type { DatasetItem, Plan, ProposalRequest } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { useAnalysisAnswers } from '@/features/ai/analysis-answers'
import { analysisBinding, useAnalysisBinding } from '@/features/ai/analysis-context'
import { AnalysisGuide } from '@/features/ai/components/AnalysisGuide'
import { ProposalCard, type PendingNodeProposal } from '@/features/ai/components/ProposalCard'
import { isProposalQuestion } from '@/features/ai/components/AnalysisChatPanel'
import { describeSelection } from './assistant'
import { createWorkspace, type Draft } from './model'
import { applyReviewed, captureBase, difference } from './proposal'
import { catalogue } from './schema'

const review = vi.hoisted(() => vi.fn())
vi.mock('@/api/generated/react-query/analysis/analysis', () => ({ reviewAnalysisProposal: review }))
const specs = catalogue(ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items)
const dataset: DatasetItem = {
  id: '42d8d8c6-f8ae-4130-91f9-0e41799841d4',
  name: '本地来源',
  person_related: false,
  kind: 'departments',
  group_by: ['name'],
  columns: { name: 'dimension' },
  version: 1,
  filterable: [],
  can_edit: true,
}
const current: Draft = {
  selected: 'agg',
  parameters: [],
  plan: {
    schema_version: 2,
    nodes: [
      { id: 'source', type: 'dataset', config_version: 1, config: { dataset_id: dataset.id } },
      {
        id: 'agg',
        type: 'aggregate',
        config_version: 1,
        config: { groups: ['name'], measures: [{ op: 'count', alias: 'private_alias' }] },
      },
    ],
    edges: [{ id: 'edge', source: 'source', target: 'agg', source_port: 'output', target_port: 'main', ordinal: 0 }],
  },
}
const output = {
  node_id: 'agg',
  port: 'output',
  suppressed: false,
  schema_only: false,
  protected_display: null,
  rows: [{ name: '敏感原文' }],
  small_groups: 0,
}
const finished = { node_id: 'agg', state: 'succeeded', duration_ms: 0 } as const
const selection = {
  current,
  specs,
  running: false,
  candidate: false,
  port: 'output',
  result: output,
  progress: [finished],
}

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  analysisBinding.setState({ tenant: null }, true)
  review.mockReset()
})

it('节点说明仅引用目录与配置，建议填入问法，不能发送原始名称或行', () => {
  const context = describeSelection(selection)
  if (!context) throw new Error('缺少节点说明')
  const choose = vi.fn()
  render(<AnalysisGuide context={context} choose={choose} canAsk disabled={false} />)
  expect(screen.getByText(/接收 读取数据集 1 的输出。按所选维度分组，M1 计数/)).toBeInTheDocument()
  expect(document.body.textContent).not.toMatch(/敏感原文|private_alias|789|本地来源|source|agg/)
  fireEvent.click(screen.getByRole('button', { name: '诊断本次汇总异常' }))
  expect(choose).toHaveBeenCalledWith('诊断本次汇总异常')
})

it('拒绝中间、草稿、错端口、旧节点、失败、样本、结构和受保护结果', () => {
  expect(describeSelection(selection)?.approved).toBe(true)
  for (const patch of [
    { running: true },
    { candidate: true },
    { port: 'matched' },
    { progress: [] },
    { progress: [{ ...finished, state: 'cancelled' as const }] },
    { result: { ...output, node_id: 'other' } },
    { result: { ...output, schema_only: true } },
    { result: { ...output, truncated: true } },
    { result: { ...output, suppressed: true } },
    { result: { ...output, small_groups: 789 } },
    { result: { ...output, protected_display: '—' as const } },
    { problem: { code: 'required_input' } },
  ])
    expect(describeSelection({ ...selection, ...patch })?.approved).toBe(false)
  const hidden = describeSelection({ ...selection, result: { ...output, suppressed: true, small_groups: 789 } })
  expect(hidden?.diagnosis).toContain('无法展示或推算')
  expect(JSON.stringify(hidden)).not.toMatch(/敏感原文|789/)
  expect(describeSelection({ ...selection, result: { ...output, truncated: true } })?.diagnosis).toContain('样本')
  const failure = describeSelection({
    ...selection,
    progress: [finished, { ...finished, node_id: 'source', state: 'failed', error_code: 'ANALYSIS_TIMEOUT' }],
  })
  expect(failure).toMatchObject({ approved: false, failedNode: 'source' })
  expect(failure?.next).toContain('超时')
})

it('存在 Excel 上游时仅说明用途，不使用汇总凭据', () => {
  const excel = specs.dataset
  if (!excel) throw new Error('缺少数据集目录')
  const context = describeSelection({ ...selection, specs: { ...specs, dataset: { ...excel, type: 'excel' } } })
  expect(context?.approved).toBe(false)
  expect(context?.diagnosis).toContain('Excel 输入仅供本次运行查看')
})

it('从发起运行起五分钟撤销凭据，换选和重渲染不会延长有效期', () => {
  vi.useFakeTimers()
  const started = Date.now()
  const hook = renderHook(
    (running: boolean) => {
      useAnalysisBinding('tenant', 'canvas', 'token', undefined, describeSelection({ ...selection, started, running }))
    },
    { initialProps: true },
  )
  expect(analysisBinding.getState().evidence).toBeNull()
  vi.advanceTimersByTime(299_999)
  hook.rerender(false)
  expect(analysisBinding.getState().evidence).toBe('token')
  vi.advanceTimersByTime(1)
  expect(analysisBinding.getState().evidence).toBeNull()
  hook.rerender(false)
  expect(analysisBinding.getState().evidence).toBeNull()
})

it('未核验的分片、错节点和旧运行的迟到答案均不可见', () => {
  const context = describeSelection(selection)
  analysisBinding.setState({ tenant: 'tenant', context, evidence: 'first' }, true)
  const hook = renderHook((token: string) => useAnalysisAnswers(token), { initialProps: 'first' })
  const message: UIMessage = { id: 'response', role: 'assistant', parts: [{ type: 'text', text: '旧数值' }] }
  hook.result.current.begin()
  act(() => {
    hook.result.current.complete(message)
  })
  expect(hook.result.current.visible(message)).toBe(false)
  const data = { node_code: 'N1', text: '旧数值' }
  message.parts.push({ type: 'data-analysis-answer', data })
  act(() => {
    hook.result.current.complete(message)
  })
  expect(hook.result.current.visible(message)).toBe(false)
  data.node_code = 'N2'
  analysisBinding.setState({ evidence: 'second' })
  hook.rerender('second')
  act(() => {
    hook.result.current.complete(message)
  })
  expect(hook.result.current.visible(message)).toBe(false)
  analysisBinding.setState({ evidence: 'first' })
  hook.rerender('first')
  act(() => {
    hook.result.current.complete(message)
  })
  expect(hook.result.current.visible(message)).toBe(false)
})

it('JSON 属性换序不产生数据集修改，差异预览不写图，确认后可整批撤销', async () => {
  const store = createWorkspace()
  store.setState({ current, draftReady: true })
  const editor = { store, specs, dataset, datasets: [dataset], blocked: false, flush: () => Promise.resolve(null) }
  analysisBinding.setState({ tenant: 'tenant', editor }, true)
  const base = await captureBase(editor, dataset)
  const reordered: Plan = {
    ...current.plan,
    nodes: [
      { config: { dataset_id: dataset.id }, type: 'dataset', config_version: 1, id: 'source' },
      ...current.plan.nodes.slice(1),
    ],
  }
  expect(difference(current.plan, reordered).nodes.size).toBe(0)
  expect(
    applyReviewed(editor, base, { state: 'accepted', proposal_id: 'p', operation_count: 1, candidate: reordered }),
  ).toBe(false)
  const candidate: Plan = {
    ...reordered,
    nodes: [
      ...reordered.nodes,
      { id: 'sort', config_version: 1, type: 'sort', config: { column: 'private_alias', descending: true } },
    ],
    edges: [
      ...reordered.edges,
      { id: 'next', source: 'agg', source_port: 'output', target: 'sort', target_port: 'main', ordinal: 0 },
    ],
  }
  review.mockImplementation((_id: string, request: ProposalRequest) =>
    Promise.resolve({
      status: 200,
      data: {
        state: request.action === 'inspect' ? 'ready' : request.action === 'accept' ? 'accepted' : 'applied_local',
        candidate,
        proposal_id: 'p',
        operation_count: 2,
      },
    }),
  )
  render(<ProposalCard editor={editor} ticket={{ base, conversation: 'conv', decision: 'decision' }} />)
  fireEvent.click(await screen.findByRole('button', { name: '查看差异' }))
  expect(screen.queryByText(/修改 · 读取数据集/)).not.toBeInTheDocument()
  expect(screen.getByText(/新增 · 排序/)).toBeInTheDocument()
  expect(store.getState().current).toBe(current)
  expect(store.getState().past).toHaveLength(0)
  fireEvent.click(screen.getByRole('button', { name: '应用到草稿' }))
  const undo = await screen.findByRole('button', { name: '撤销本次提案' })
  expect(store.getState().current.plan).toBe(candidate)
  expect(store.getState().past).toEqual([current])
  fireEvent.click(undo)
  expect(store.getState().current).toBe(current)
  expect(store.getState().proposalId).toBeUndefined()
  expect(store.getState().results).toEqual({})
})

it('节点助手仅在写入草稿确认后发送 applied_local，补交沿用同一决定，取消时发送 cancel', async () => {
  const store = createWorkspace()
  store.setState({ current, draftReady: true })
  const editor = { store, specs, dataset, datasets: [dataset], blocked: false, flush: () => Promise.resolve(null) }
  analysisBinding.setState({ tenant: 'tenant', editor }, true)
  const base = await captureBase(editor, dataset)
  const node = {
    id: 'agg',
    type: 'formula',
    config_version: 1,
    config: { alias: 'label', expression: 'length(name)' },
  } as const
  const candidate = { ...current.plan, nodes: [current.plan.nodes[0], node] }
  const result = (state: string) => ({ status: 200, data: { state, candidate, proposal_id: 'p', operation_count: 1 } })
  let staged: PendingNodeProposal | undefined
  const apply = vi.fn((_node: Plan['nodes'][number], _proposal: string, pending?: PendingNodeProposal) => {
    staged = pending
  })
  const acknowledged = vi.fn()
  review
    .mockResolvedValueOnce(result('ready'))
    .mockResolvedValueOnce(result('accepted'))
    .mockRejectedValueOnce(new Error('发送回执失败'))
    .mockResolvedValueOnce(result('applied_local'))
  const firstRender = render(
    <ProposalCard
      editor={editor}
      ticket={{ base, conversation: 'conv', decision: 'decision' }}
      nodeTarget={{ apply, acknowledged }}
    />,
  )
  fireEvent.click(await screen.findByRole('button', { name: '填入编辑器' }))
  await waitFor(() => {
    expect(apply).toHaveBeenCalledTimes(1)
  })
  expect(apply.mock.calls[0]?.[0]).toEqual(node)
  expect(apply.mock.calls[0]?.[1]).toBe('p')
  expect(staged).toBeDefined()
  // 填入编辑器时尚未写入草稿，不得提前发送 applied_local。
  expect(review).toHaveBeenCalledTimes(2)
  expect(acknowledged).not.toHaveBeenCalled()
  // 用户点击应用写入草稿后才调用 confirm 发送 applied_local；首次失败后补交沿用同一 decision_id 且不重复 apply。
  await expect(staged?.confirm()).rejects.toThrow('发送回执失败')
  expect(acknowledged).not.toHaveBeenCalled()
  await act(async () => {
    await staged?.confirm()
  })
  expect(acknowledged).toHaveBeenCalledTimes(1)
  expect(apply).toHaveBeenCalledTimes(1)
  expect(review).toHaveBeenCalledTimes(4)
  expect(review.mock.calls[2]?.[1]).toEqual({
    base,
    action: 'applied_local',
    proposal_id: 'p',
    decision_id: 'decision',
  })
  expect(review.mock.calls[3]?.[1]).toEqual(review.mock.calls[2]?.[1])

  // 取消路径：填入编辑器后用户未应用而关闭弹窗，必须发送 cancel 维持审计状态。
  firstRender.unmount()
  review.mockReset()
  staged = undefined
  review
    .mockResolvedValueOnce(result('ready'))
    .mockResolvedValueOnce(result('accepted'))
    .mockResolvedValueOnce(result('cancelled'))
  render(
    <ProposalCard
      editor={editor}
      ticket={{ base, conversation: 'conv', decision: 'decision-2' }}
      nodeTarget={{ apply, acknowledged }}
    />,
  )
  fireEvent.click(await screen.findByRole('button', { name: '填入编辑器' }))
  await waitFor(() => {
    expect(staged).toBeDefined()
  })
  await act(async () => {
    await staged?.cancel()
  })
  expect(review.mock.calls[2]?.[1]).toEqual({
    base,
    action: 'cancel',
    proposal_id: 'p',
    decision_id: 'decision-2',
  })
})

it('区分只读问答与改图提案问题，避免 draftError 误阻断只读问答', () => {
  expect(isProposalQuestion('有哪些可用字段')).toBe(false)
  expect(isProposalQuestion('支持哪些节点类型')).toBe(false)
  expect(isProposalQuestion('解释当前画布结构')).toBe(false)
  expect(isProposalQuestion('解读本次汇总结果')).toBe(false)
  expect(isProposalQuestion('按部门统计人数并画柱状图')).toBe(true)
  expect(isProposalQuestion('起草 SQL 按维度统计数量')).toBe(true)
  expect(isProposalQuestion('删除选中节点')).toBe(true)
})
