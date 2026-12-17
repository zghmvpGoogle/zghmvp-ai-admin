import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { UIMessage } from 'ai'
import type { DatasetItem, Plan, ProposalRequest } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { useAnalysisAnswers } from '@/features/ai/analysis-answers'
import { analysisBinding, useAnalysisBinding } from '@/features/ai/analysis-context'
import { AnalysisGuide } from '@/features/ai/components/AnalysisGuide'
import {
  ProposalCard,
  ProposalReceiptRejectedError,
  type PendingNodeProposal,
} from '@/features/ai/components/ProposalCard'
import { isProposalQuestion } from '@/features/ai/components/AnalysisChatPanel'
import {
  dataScopeKindLabel,
  describeSelection,
  hasPureFileSources,
  isClarificationCandidateQuestion,
  isFieldProposalQuestion,
  isNaturalLanguageProposalQuestion,
  isReadOnlyAnalysisQuestion,
  modelAccessLevelLabel,
} from './assistant'
import { createWorkspace, type Draft } from './model'
import { applyReviewed, captureBase, captureSourceVersions, difference, getProposalStaleReason } from './proposal'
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
  expect(isFieldProposalQuestion('按 brand 统计 price 平均值并画柱状图')).toBe(true)
  expect(isNaturalLanguageProposalQuestion('只看华东区按采集编号去重后统计各品牌平均价格并降序')).toBe(true)
  expect(isNaturalLanguageProposalQuestion('price > 500 或 price < 100 按品牌统计数量')).toBe(true)
  expect(isNaturalLanguageProposalQuestion('价格大于 5万元 按品牌统计数量')).toBe(true)
  expect(isNaturalLanguageProposalQuestion('price > 5%')).toBe(true)
  expect(isProposalQuestion('price > 500 或 price < 100 按品牌统计数量')).toBe(true)
  expect(isClarificationCandidateQuestion('计算门店覆盖率')).toBe(true)
  expect(modelAccessLevelLabel('schema')).toBe('结构')
  expect(modelAccessLevelLabel('summary')).toBe('汇总')
  expect(modelAccessLevelLabel('sample')).toBe('样本')
  expect(modelAccessLevelLabel('detail')).toBe('明细')
  expect(modelAccessLevelLabel('none')).toBe('禁止外发')
})

it('纯文件提案展示模型访问档位与字段绑定明细，应用到工作副本后支持一键撤销且不覆盖正式版', async () => {
  const excelPlan: Plan = {
    schema_version: 2,
    nodes: [
      {
        id: 'file',
        type: 'excel',
        config_version: 1,
        config: { columns: { brand: 'dimension', price: 'measure' } },
      },
    ],
    edges: [],
  }
  const initialDraft: Draft = { selected: 'file', parameters: [], plan: excelPlan }
  expect(hasPureFileSources(excelPlan)).toBe(true)

  const formalCanvas = {
    id: '42d8d8c6-f8ae-4130-91f9-0e41799841da',
    name: '正式画布',
    version: 3,
    definition: excelPlan,
    parameters: [],
    python_provenance: {},
    updated_at: '2026-12-15T00:00:00Z',
    confirmations: {},
    share_count: 0,
    can_edit: true,
    is_owner: true,
  }
  const store = createWorkspace()
  store.setState({
    current: initialDraft,
    saved: formalCanvas,
    draftReady: true,
  })
  const editor = { store, specs, dataset: undefined, datasets: [], blocked: false, flush: () => Promise.resolve(null) }
  analysisBinding.setState({ tenant: 'tenant', editor }, true)

  const base = await captureBase(editor, undefined)
  expect(base.dataset_id).toBeNull()
  expect(base.source_node_id).toBe('file')

  const candidate: Plan = {
    schema_version: 2,
    nodes: [
      ...excelPlan.nodes,
      {
        id: 'agg_brand',
        type: 'aggregate',
        config_version: 1,
        config: { groups: ['brand'], measures: [{ op: 'avg', column: 'price', alias: 'avg_price' }] },
      },
    ],
    edges: [{ id: 'e1', source: 'file', source_port: 'output', target: 'agg_brand', target_port: 'main', ordinal: 0 }],
  }
  const fieldBindings = [
    {
      source_node_id: 'file',
      dataset_id: null,
      source_kind: 'excel' as const,
      port: 'output',
      field_id: 'F1',
      column: 'brand',
      label: 'brand',
      role: 'dimension' as const,
      usage: 'group_by',
    },
    {
      source_node_id: 'file',
      dataset_id: null,
      source_kind: 'excel' as const,
      port: 'output',
      field_id: 'F2',
      column: 'price',
      label: 'price',
      role: 'measure' as const,
      usage: 'measure',
    },
  ]
  review.mockImplementation((_id: string, request: ProposalRequest) =>
    Promise.resolve({
      status: 200,
      data: {
        state: request.action === 'inspect' ? 'ready' : request.action === 'accept' ? 'accepted' : 'applied_local',
        candidate,
        proposal_id: 'prop-excel',
        operation_count: 2,
        effective_model_access_level: 'schema',
        field_bindings: fieldBindings,
      },
    }),
  )

  render(<ProposalCard editor={editor} ticket={{ base, conversation: 'conv-excel', decision: 'dec-excel' }} />)
  const card = await screen.findByRole('region', { name: '画布改动提案' })
  expect(card).toHaveTextContent('模型访问档位：结构')
  expect(card).toHaveTextContent('字段绑定明细')
  expect(card).toHaveTextContent('分组维度：brand（F1） · 本地文件')
  expect(card).toHaveTextContent('汇总度量：price（F2） · 本地文件')

  fireEvent.click(screen.getByRole('button', { name: '应用到草稿' }))
  const undoBtn = await screen.findByRole('button', { name: '撤销本次提案' })
  expect(screen.getByRole('status')).toHaveTextContent('已应用到工作副本（未覆盖正式版）')
  // 正式版版本保持不变，仅工作副本更新。
  expect(store.getState().saved).toEqual(formalCanvas)
  expect(store.getState().current.plan).toBe(candidate)

  fireEvent.click(undoBtn)
  expect(store.getState().current).toBe(initialDraft)
  expect(store.getState().proposalId).toBeUndefined()
})

it('上游字段、文件输入批次版本或服务端标记过期后，旧提案标为已过期并禁用静默应用', async () => {
  const fileDataset: DatasetItem = {
    ...dataset,
    id: '42d8d8c6-f8ae-4130-91f9-0e41799841d9',
    name: '已保存表格',
    kind: 'file',
    input_version: 1,
    columns: { brand: 'dimension', price: 'measure' },
    group_by: ['brand'],
  }
  const filePlan: Plan = {
    schema_version: 2,
    nodes: [{ id: 'src', type: 'dataset', config_version: 1, config: { dataset_id: fileDataset.id } }],
    edges: [],
  }
  const store = createWorkspace()
  store.setState({ current: { selected: 'src', parameters: [], plan: filePlan }, draftReady: true })
  const editor = {
    store,
    specs,
    dataset: fileDataset,
    datasets: [fileDataset],
    blocked: false,
    flush: () => Promise.resolve(null),
  }
  analysisBinding.setState({ tenant: 'tenant', editor }, true)

  const base = await captureBase(editor, fileDataset)
  const sourceVersions = captureSourceVersions(editor, base)
  expect(sourceVersions[`file_input:${fileDataset.id}`]).toBe(1)

  const candidate: Plan = {
    ...filePlan,
    nodes: [
      ...filePlan.nodes,
      {
        id: 'agg',
        type: 'aggregate',
        config_version: 1,
        config: { groups: ['brand'], measures: [{ op: 'count', alias: 'row_count' }] },
      },
    ],
    edges: [{ id: 'e1', source: 'src', source_port: 'output', target: 'agg', target_port: 'main', ordinal: 0 }],
  }

  // 持久文件追加新批次（input_version 1 -> 2）后，客户端立刻识别过期并拒绝静默应用。
  const updatedEditor = {
    ...editor,
    dataset: { ...fileDataset, input_version: 2 },
    datasets: [{ ...fileDataset, input_version: 2 }],
  }
  expect(getProposalStaleReason(updatedEditor, base, sourceVersions)).toContain('输入批次版本已变更')
  expect(
    applyReviewed(
      updatedEditor,
      base,
      { state: 'accepted', proposal_id: 'p-stale', operation_count: 2, candidate },
      sourceVersions,
    ),
  ).toBe(false)

  // 服务端明确标记 stale: true 时，ProposalCard 显示过期告警并禁用应用按钮。
  review.mockResolvedValueOnce({
    status: 200,
    data: {
      state: 'conflict',
      stale: true,
      stale_reason: '上游字段结构已变更，请重新生成提案。',
      proposal_id: 'p-stale',
      operation_count: 2,
      candidate: null,
    },
  })
  render(
    <ProposalCard
      editor={editor}
      ticket={{ base, conversation: 'conv-stale', decision: 'dec-stale', capturedSourceVersions: sourceVersions }}
    />,
  )
  const alert = await screen.findByRole('alert')
  expect(alert).toHaveTextContent('上游已变更，提案已过期，请重新生成')
  expect(alert).toHaveTextContent('上游字段结构已变更，请重新生成提案。')
  expect(screen.getByRole('button', { name: '应用到草稿' })).toBeDisabled()
})

it('Q2-08：四档数据范围标签、非涉人行切片凭据准入与抽样/明细只读问法识别', () => {
  expect(dataScopeKindLabel('schema_only')).toBe('仅结构')
  expect(dataScopeKindLabel('full')).toBe('全量汇总')
  expect(dataScopeKindLabel('sample')).toBe('有界样本')
  expect(dataScopeKindLabel('detail_slice')).toBe('有界明细分片')
  expect(modelAccessLevelLabel('sample')).toBe('样本')
  expect(modelAccessLevelLabel('detail')).toBe('明细')

  // 只读抽样与明细分片问法识别：不误判为改图提案，但带分组/画图子句仍走提案
  expect(isReadOnlyAnalysisQuestion('抽样检查异常记录和脏值')).toBe(true)
  expect(isReadOnlyAnalysisQuestion('核对明细分片记录')).toBe(true)
  expect(isReadOnlyAnalysisQuestion('逐行核对明细数据')).toBe(true)
  expect(isProposalQuestion('抽样检查异常记录和脏值')).toBe(false)
  expect(isProposalQuestion('核对明细分片记录')).toBe(false)
  expect(isReadOnlyAnalysisQuestion('按品牌统计均价并排查异常')).toBe(false)

  // 非涉人、非 Excel 的已完成数据来源节点允许透传行切片凭据（approved 仍仅限汇总节点）
  const rawSelection = {
    ...selection,
    current: { ...current, selected: 'source' },
    result: { ...output, node_id: 'source' },
    progress: [{ node_id: 'source', state: 'succeeded' as const, duration_ms: 0 }],
  }
  const rawCtx = describeSelection(rawSelection)
  expect(rawCtx?.approved).toBe(false)
  expect(rawCtx?.rowEvidenceApproved).toBe(true)
  // 涉人或草稿或含 Excel 上游一律禁止行切片凭据
  expect(describeSelection({ ...rawSelection, personal: true })?.rowEvidenceApproved).toBeUndefined()
  expect(describeSelection({ ...rawSelection, candidate: true })?.rowEvidenceApproved).toBeUndefined()
  const excelSpec = specs.dataset
  if (excelSpec) {
    expect(
      describeSelection({ ...rawSelection, specs: { ...specs, dataset: { ...excelSpec, type: 'excel' } } })
        ?.rowEvidenceApproved,
    ).toBeUndefined()
  }
})

it('Q2-09：画布提案 applied_local 回执返回 conflict/expired 时禁止静默成功，无后续编辑回滚并保护后来编辑', async () => {
  // 场景 A：无后续编辑时，applied_local 立即返回 conflict -> 回滚未确认旧改动并清晰展示失效告警（绝不显示已应用成功）
  const storeA = createWorkspace()
  storeA.setState({ current, draftReady: true })
  const editorA = {
    store: storeA,
    specs,
    dataset,
    datasets: [dataset],
    blocked: false,
    flush: () => Promise.resolve(null),
  }
  analysisBinding.setState({ tenant: 'tenant', editor: editorA }, true)
  const baseA = await captureBase(editorA, dataset)
  const nextNode = {
    id: 'agg',
    type: 'aggregate',
    config_version: 1,
    config: { groups: ['name'], measures: [{ op: 'count', alias: 'row_count' }], display: 'table' },
  } as const
  const candidate = { ...current.plan, nodes: [current.plan.nodes[0], nextNode] }
  review
    .mockResolvedValueOnce({ status: 200, data: { state: 'ready', candidate, proposal_id: 'p-c', operation_count: 1 } })
    .mockResolvedValueOnce({
      status: 200,
      data: { state: 'accepted', candidate, proposal_id: 'p-c', operation_count: 1 },
    })
    .mockResolvedValueOnce({
      status: 200,
      data: {
        state: 'conflict',
        stale: true,
        stale_reason: '当前或生成该提案的模型数据访问授权已收回或变更，旧提案已失效，请重新生成',
        candidate: null,
        proposal_id: 'p-c',
        operation_count: 1,
        field_bindings: [],
      },
    })

  const first = render(
    <ProposalCard editor={editorA} ticket={{ base: baseA, conversation: 'conv-a', decision: 'd-a' }} />,
  )
  fireEvent.click(await screen.findByRole('button', { name: '应用到草稿' }))
  const alertA = await screen.findByRole('alert')
  expect(alertA).toHaveTextContent('当前或生成该提案的模型数据访问授权已收回或变更，旧提案已失效，请重新生成')
  expect(screen.queryByText(/已应用到本地草稿/)).toBeNull()
  expect(screen.queryByText(/已应用到工作副本/)).toBeNull()
  // 未发生后续编辑，已自动回滚未确认旧改动并清除 proposalId 与 redo 历史
  expect(storeA.getState().current).toBe(current)
  expect(storeA.getState().proposalId).toBeUndefined()
  expect(storeA.getState().future).toEqual([])
  // ADR 0021：仍遵循先应用后回执（applied_local 为第 3 次调用）
  expect(review.mock.calls.map((c) => (c[1] as ProposalRequest).action)).toEqual(['inspect', 'accept', 'applied_local'])
  first.unmount()

  // 场景 B：首次 applied_local 网络失败，用户随后做了新编辑，再补交回执返回 expired -> 明确告警失效且保护后来编辑不被回滚
  review.mockReset()
  const storeB = createWorkspace()
  storeB.setState({ current, draftReady: true })
  const editorB = {
    store: storeB,
    specs,
    dataset,
    datasets: [dataset],
    blocked: false,
    flush: () => Promise.resolve(null),
  }
  analysisBinding.setState({ tenant: 'tenant', editor: editorB }, true)
  const baseB = await captureBase(editorB, dataset)
  review
    .mockResolvedValueOnce({ status: 200, data: { state: 'ready', candidate, proposal_id: 'p-e', operation_count: 1 } })
    .mockResolvedValueOnce({
      status: 200,
      data: { state: 'accepted', candidate, proposal_id: 'p-e', operation_count: 1 },
    })
    .mockRejectedValueOnce(new Error('网络波动'))
    .mockResolvedValueOnce({
      status: 200,
      data: {
        state: 'expired',
        stale: true,
        stale_reason: '提案已超过有效期，请重新生成',
        candidate: null,
        proposal_id: 'p-e',
        operation_count: 1,
        field_bindings: [],
      },
    })

  render(<ProposalCard editor={editorB} ticket={{ base: baseB, conversation: 'conv-b', decision: 'd-b' }} />)
  fireEvent.click(await screen.findByRole('button', { name: '应用到草稿' }))
  const retryBtn = await screen.findByRole('button', { name: '补交回执' })

  // 模拟用户在补交回执前继续对画布进行了手动编辑
  const laterDraft: Draft = {
    ...storeB.getState().current,
    plan: {
      ...storeB.getState().current.plan,
      nodes: [
        ...storeB.getState().current.plan.nodes,
        { id: 'manual_out', type: 'output', config_version: 1, config: { display: 'table' } },
      ],
    },
  }
  act(() => {
    storeB.getState().edit(laterDraft)
  })
  expect(storeB.getState().current.plan.nodes.some((n) => n.id === 'manual_out')).toBe(true)

  fireEvent.click(retryBtn)
  const alertB = await screen.findByRole('alert')
  expect(alertB).toHaveTextContent('提案已过期')
  expect(alertB).toHaveTextContent('提案已超过有效期，请重新生成')
  expect(screen.queryByText(/已应用到本地草稿/)).toBeNull()
  // 后来编辑必须完整保留，严禁误撤销
  expect(storeB.getState().current.plan.nodes.some((n) => n.id === 'manual_out')).toBe(true)
  expect(storeB.getState().proposalId).toBeUndefined()
})

it('Q2-09：节点助手应用前只读 inspect 复核且 applied_local 返回 conflict/expired 时禁止 acknowledged()', async () => {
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
  let staged: PendingNodeProposal | undefined
  const apply = vi.fn((_node: Plan['nodes'][number], _proposal: string, pending?: PendingNodeProposal) => {
    staged = pending
  })
  const acknowledged = vi.fn()
  review
    .mockResolvedValueOnce({ status: 200, data: { state: 'ready', candidate, proposal_id: 'p-n', operation_count: 1 } })
    .mockResolvedValueOnce({
      status: 200,
      data: { state: 'accepted', candidate, proposal_id: 'p-n', operation_count: 1 },
    })
    .mockResolvedValueOnce({
      status: 200,
      data: {
        state: 'expired',
        stale: true,
        stale_reason: '提案已超过有效期，请重新生成',
        candidate: null,
        proposal_id: 'p-n',
        operation_count: 1,
      },
    })
    .mockResolvedValueOnce({
      status: 200,
      data: {
        state: 'conflict',
        stale: true,
        stale_reason: '模型授权已收回',
        candidate: null,
        proposal_id: 'p-n',
        operation_count: 1,
      },
    })

  render(
    <ProposalCard
      editor={editor}
      ticket={{ base, conversation: 'conv-n', decision: 'dec-n' }}
      nodeTarget={{ apply, acknowledged }}
    />,
  )
  fireEvent.click(await screen.findByRole('button', { name: '填入编辑器' }))
  await waitFor(() => {
    expect(staged).toBeDefined()
  })

  // 1) verify() 使用只读 inspect 复核，返回失效时不发送 applied_local 且不触发 acknowledged
  let checkResult: { valid: boolean; reason?: string } | undefined
  await act(async () => {
    checkResult = await staged?.verify?.()
  })
  expect(checkResult?.valid).toBe(false)
  expect(checkResult?.reason).toContain('提案已超过有效期')
  expect(review.mock.calls[2]?.[1]).toEqual({ base, action: 'inspect', proposal_id: 'p-n', decision_id: undefined })
  expect(acknowledged).not.toHaveBeenCalled()

  // 2) 若应用后发送 applied_local 回执返回 conflict，必须抛出 ProposalReceiptRejectedError 且绝不调用 acknowledged()
  let caughtErr: unknown
  await act(async () => {
    try {
      await staged?.confirm()
    } catch (err) {
      caughtErr = err
    }
  })
  expect(caughtErr).toBeInstanceOf(ProposalReceiptRejectedError)
  expect(acknowledged).not.toHaveBeenCalled()
  expect(review.mock.calls[3]?.[1]).toEqual({ base, action: 'applied_local', proposal_id: 'p-n', decision_id: 'dec-n' })

  // 3) 真实弹窗打开态：analysisBinding.editor.blocked 为 true（因弹窗开启）但节点助手 editor.blocked 为 false 时，
  //    合法 inspect（state === 'accepted'）必须通过核验；返回未确认态 ready 必须拒绝；期间画布切换亦必须判无效
  analysisBinding.setState({ tenant: 'tenant', editor: { ...editor, blocked: true } }, true)
  review.mockResolvedValueOnce({
    status: 200,
    data: { state: 'ready', candidate, proposal_id: 'p-n', operation_count: 1 },
  })
  let readyOnlyCheck: { valid: boolean; reason?: string } | undefined
  await act(async () => {
    readyOnlyCheck = await staged?.verify?.()
  })
  expect(readyOnlyCheck?.valid).toBe(false)

  review.mockResolvedValueOnce({
    status: 200,
    data: { state: 'accepted', candidate, proposal_id: 'p-n', operation_count: 1 },
  })
  let modalOpenCheck: { valid: boolean; reason?: string } | undefined
  await act(async () => {
    modalOpenCheck = await staged?.verify?.()
  })
  expect(modalOpenCheck).toEqual({ valid: true })

  let resolveSlowInspect!: (value: unknown) => void
  review.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        resolveSlowInspect = resolve
      }),
  )
  const slowCheckPromise = staged?.verify?.()
  const otherStore = createWorkspace()
  otherStore.setState({ current, draftReady: true })
  analysisBinding.setState({ tenant: 'tenant', editor: { ...editor, store: otherStore, blocked: true } }, true)
  let slowCheckResult: { valid: boolean; reason?: string } | undefined
  await act(async () => {
    resolveSlowInspect({ status: 200, data: { state: 'accepted', candidate, proposal_id: 'p-n', operation_count: 1 } })
    slowCheckResult = await slowCheckPromise
  })
  expect(slowCheckResult?.valid).toBe(false)
  expect(slowCheckResult?.reason).toContain('画布已切换')
})
