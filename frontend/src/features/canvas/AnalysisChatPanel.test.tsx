import { QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ErrorCode, type DatasetItem } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { analysisBinding } from '@/features/ai/analysis-context'
import AnalysisChatPanel from '@/features/ai/components/AnalysisChatPanel'
import { describeSelection } from '@/features/canvas/assistant'
import { createWorkspace, type Draft } from '@/features/canvas/model'
import { catalogue } from '@/features/canvas/schema'
import { ApiError } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

const chatHooks = vi.hoisted(() => ({
  sendMessage: vi.fn(),
  onFinish: undefined as
    ((event: { message: unknown; isAbort: boolean; isDisconnect: boolean; isError: boolean }) => void) | undefined,
  onData: undefined as ((part: { type: string; data?: unknown }) => void) | undefined,
  onError: undefined as ((error: Error) => void) | undefined,
  error: undefined as Error | undefined,
}))

const aiApi = vi.hoisted(() => ({
  cancelAnalysisPlan: vi.fn(),
  createAnalysisConversation: vi.fn(),
  getAnalysisConversation: vi.fn(),
  getListAnalysisConversationsQueryKey: () => ['analysis-conversations'],
  getStreamAnalysisChatUrl: (id: string) => `/api/v1/tenant/ai/analysis/conversations/${id}/chat`,
  useListAnalysisConversations: () => ({
    data: { status: 200, data: { items: [] } },
    isError: false,
    refetch: vi.fn(),
  }),
  useDeleteAnalysisConversation: () => ({ mutate: vi.fn(), isPending: false }),
}))

const proposalApi = vi.hoisted(() => ({
  reviewAnalysisProposal: vi.fn(),
}))

vi.mock('@ai-sdk/react', () => ({
  useChat: (opts: {
    onFinish?: typeof chatHooks.onFinish
    onData?: typeof chatHooks.onData
    onError?: typeof chatHooks.onError
  }) => {
    chatHooks.onFinish = opts.onFinish
    chatHooks.onData = opts.onData
    chatHooks.onError = opts.onError
    return {
      messages: [],
      status: 'ready',
      sendMessage: chatHooks.sendMessage,
      setMessages: vi.fn(),
      stop: vi.fn(),
      clearError: vi.fn(),
      error: chatHooks.error,
    }
  },
}))

vi.mock('@/api/generated/react-query/ai/ai', () => aiApi)
vi.mock('@/api/generated/react-query/analysis/analysis', () => proposalApi)

const specs = catalogue(ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items)
const dataset: DatasetItem = {
  id: '42d8d8c6-f8ae-4130-91f9-0e41799841d4',
  name: '部门指标',
  person_related: false,
  kind: 'departments',
  group_by: ['department_name'],
  columns: { department_name: 'dimension', score: 'measure' },
  version: 1,
  filterable: [],
  can_edit: true,
}

beforeEach(() => {
  chatHooks.sendMessage.mockReset()
  chatHooks.error = undefined
  aiApi.cancelAnalysisPlan.mockReset()
  aiApi.cancelAnalysisPlan.mockResolvedValue({
    status: 200,
    data: { plan_id: 'plan-1', state: 'cancelled' },
  })
  aiApi.createAnalysisConversation.mockReset()
  aiApi.createAnalysisConversation.mockResolvedValue({
    status: 201,
    data: { conversation_id: 'conv-1' },
  })
  proposalApi.reviewAnalysisProposal.mockReset()
})

afterEach(() => {
  cleanup()
  analysisBinding.setState({ tenant: null }, true)
})

function mountPanel(
  blocked: boolean,
  options?: {
    dataset?: DatasetItem
    datasets?: DatasetItem[]
    plan?: Draft['plan']
    selected?: string
    canvasId?: string
    evidence?: string | null
    context?: ReturnType<typeof describeSelection>
  },
) {
  const store = createWorkspace()
  const activeDataset = options && 'dataset' in options ? options.dataset : dataset
  const availableDatasets = options?.datasets ?? (activeDataset ? [activeDataset] : [dataset])
  store.setState({
    draftReady: true,
    ...(options?.plan
      ? {
          current: {
            plan: options.plan,
            parameters: [],
            selected: options.selected ?? options.plan.nodes.at(-1)?.id ?? '',
          },
        }
      : {}),
  })
  const editor = {
    store,
    specs,
    dataset: activeDataset,
    datasets: availableDatasets,
    blocked,
    flush: vi.fn().mockResolvedValue(null),
  }
  analysisBinding.setState(
    {
      tenant: 'tenant-1',
      canvasId: options && 'canvasId' in options ? options.canvasId : 'canvas-1',
      evidence: options && 'evidence' in options ? options.evidence : undefined,
      editor,
      context: options?.context,
    },
    true,
  )
  const client = createAppQueryClient()
  render(
    <QueryClientProvider client={client}>
      <AnalysisChatPanel sessionManager={sessionManager} tenant="tenant-1" />
    </QueryClientProvider>,
  )
  return { editor }
}

describe('AnalysisChatPanel 问答与提案边界', () => {
  it('draftError 导致 editor.blocked 时不阻断只读问答，但仍阻断改图提案', async () => {
    const user = userEvent.setup()
    const { editor } = mountPanel(true)
    const input = screen.getByRole('textbox')

    // 只读问题直接放行且不调用 editor.flush()
    await user.type(input, '有哪些可用字段')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    await waitFor(() => {
      expect(chatHooks.sendMessage).toHaveBeenCalledTimes(1)
    })
    expect(editor.flush).not.toHaveBeenCalled()
    expect(chatHooks.sendMessage.mock.calls[0]?.[1]).toEqual({
      body: { conversationId: 'conv-1', workMode: 'collaborative', evidence: undefined, proposal: undefined },
    })

    // 改图提案在 blocked 时被明确阻断
    await user.type(input, '按部门统计人数并画柱状图')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    expect(await screen.findByRole('alert')).toHaveTextContent('草稿同步未完成或页面正在处理操作')
    expect(chatHooks.sendMessage).toHaveBeenCalledTimes(1)
  })

  it('提案流中途断连且未收到提案帧时不生成 404 幽灵提案卡，而是显示断连提示', async () => {
    const user = userEvent.setup()
    mountPanel(false)
    chatHooks.sendMessage.mockImplementationOnce(() => {
      chatHooks.onFinish?.({
        message: { id: 'm1', role: 'assistant', parts: [] },
        isAbort: false,
        isDisconnect: true,
        isError: false,
      })
      return Promise.resolve()
    })
    const input = screen.getByRole('textbox')
    await user.type(input, '按部门统计人数并画柱状图')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    expect(await screen.findByRole('alert')).toHaveTextContent('分析对话连接已中断，请重试。')
    expect(proposalApi.reviewAnalysisProposal).not.toHaveBeenCalled()
    expect(screen.queryByRole('region', { name: '画布改动提案' })).toBeNull()
  })

  it('422 校验错误直接展示服务端返回的具体原因', () => {
    chatHooks.error = new ApiError(422, {
      code: ErrorCode.VALIDATION_FAILED,
      message: '分析对话不支持筛选条件或执行指令',
    })
    mountPanel(false)
    expect(screen.getByRole('alert')).toHaveTextContent('分析对话不支持筛选条件或执行指令')
  })

  it('输入 / 展示快捷分析指令菜单并支持点击填入精确指令', async () => {
    const user = userEvent.setup()
    mountPanel(false)
    const input = screen.getByRole('textbox')
    await user.type(input, '/字段')
    const menu = screen.getByRole('listbox', { name: '快捷分析指令' })
    const item = within(menu).getByRole('option', { name: /\/字段/ })
    expect(item).toBeVisible()
    await user.click(item)
    expect(input).toHaveValue('有哪些可用字段')
    expect(screen.queryByRole('listbox', { name: '快捷分析指令' })).toBeNull()
  })

  const marketDataset: DatasetItem = {
    id: '42d8d8c6-f8ae-4130-91f9-0e41799841d5',
    name: '门店市场采集表',
    person_related: false,
    kind: 'external',
    group_by: ['brand', 'city'],
    columns: { brand: 'dimension', city: 'dimension', price: 'measure' },
    version: 1,
    filterable: ['brand', 'city', 'price'],
    can_edit: true,
  }

  it('非涉人外部表首维为品牌时，空对话示例与快捷指令均不引导按部门统计，直接提问也在发送前明确拒绝', async () => {
    const user = userEvent.setup()
    const { editor } = mountPanel(false, { dataset: marketDataset, datasets: [marketDataset] })

    expect(screen.queryByRole('button', { name: /按部门/ })).toBeNull()
    expect(screen.getByRole('button', { name: '有哪些可用字段' })).toBeVisible()

    const input = screen.getByRole('textbox')
    await user.type(input, '/')
    const menu = screen.getByRole('listbox', { name: '快捷分析指令' })
    expect(within(menu).queryByRole('option', { name: /按部门/ })).toBeNull()
    expect(within(menu).getByRole('option', { name: /\/起草SQL/ })).toBeVisible()
    expect(within(menu).getByRole('option', { name: /\/字段/ })).toBeVisible()

    await user.clear(input)
    await user.type(input, '按部门统计数量并画柱状图')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    expect(await screen.findByRole('alert')).toHaveTextContent('当前数据集没有可确认的部门维度')
    expect(editor.flush).not.toHaveBeenCalled()
    expect(chatHooks.sendMessage).not.toHaveBeenCalled()
  })

  it('选中首维为品牌的非涉人外部表节点时，节点助手不推荐按部门统计提案', () => {
    const marketPlan: Draft['plan'] = {
      schema_version: 2,
      nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: marketDataset.id } }],
      edges: [],
    }
    const context = describeSelection({
      current: { plan: marketPlan, parameters: [], selected: 'root' },
      specs,
      dataset: marketDataset,
      port: 'output',
      candidate: false,
      running: false,
      progress: [],
    })
    mountPanel(false, {
      dataset: marketDataset,
      datasets: [marketDataset],
      plan: marketPlan,
      selected: 'root',
      context,
    })

    const guide = screen.getByRole('region', { name: '当前节点助手' })
    expect(within(guide).queryByRole('button', { name: /按部门/ })).toBeNull()
  })

  const departmentDatasetCases: Array<{
    title: string
    item: DatasetItem
    expectedPrompt: string
    expectedCommand: RegExp
  }> = [
    {
      title: '员工数据集',
      item: {
        id: '42d8d8c6-f8ae-4130-91f9-0e41799841d6',
        name: '在职员工',
        person_related: true,
        kind: 'employees',
        group_by: ['department_name'],
        columns: { department_name: 'dimension' },
        version: 1,
        filterable: [],
        can_edit: true,
      },
      expectedPrompt: '按部门统计人数并画柱状图',
      expectedCommand: /\/按部门统计人数/,
    },
    {
      title: '部门数据集',
      item: {
        id: '42d8d8c6-f8ae-4130-91f9-0e41799841d7',
        name: '组织部门',
        person_related: false,
        kind: 'departments',
        group_by: ['name'],
        columns: { name: 'dimension' },
        version: 1,
        filterable: [],
        can_edit: true,
      },
      expectedPrompt: '按部门统计数量并画柱状图',
      expectedCommand: /\/按部门统计数量/,
    },
    {
      title: '涉人工号映射外表',
      item: {
        id: '42d8d8c6-f8ae-4130-91f9-0e41799841d8',
        name: '员工绩效外表',
        person_related: true,
        kind: 'external',
        group_by: ['department_name'],
        columns: { score: 'measure', department_name: 'dimension' },
        version: 1,
        filterable: ['score'],
        can_edit: true,
      },
      expectedPrompt: '按部门统计人数并画柱状图',
      expectedCommand: /\/按部门统计人数/,
    },
  ]

  it.each(departmentDatasetCases)(
    '$title 保留按部门示例与快捷指令',
    async ({ item, expectedPrompt, expectedCommand }) => {
      const user = userEvent.setup()
      mountPanel(false, { dataset: item, datasets: [item] })

      expect(screen.getByRole('button', { name: expectedPrompt })).toBeVisible()
      const input = screen.getByRole('textbox')
      await user.type(input, '/')
      const menu = screen.getByRole('listbox', { name: '快捷分析指令' })
      expect(within(menu).getByRole('option', { name: expectedCommand })).toBeVisible()
    },
  )

  it('纯文件画布不自动选到后台唯一无关数据集，也不附带该数据集发起提案', async () => {
    const user = userEvent.setup()
    const excelPlan: Draft['plan'] = {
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
    const { editor } = mountPanel(false, {
      dataset: undefined,
      datasets: [dataset],
      plan: excelPlan,
      selected: 'file',
      canvasId: undefined,
    })

    expect(screen.queryByRole('button', { name: /按部门/ })).toBeNull()
    const input = screen.getByRole('textbox')
    await user.type(input, '/')
    const menu = screen.getByRole('listbox', { name: '快捷分析指令' })
    expect(within(menu).queryByRole('option', { name: /按部门/ })).toBeNull()

    await user.clear(input)
    await user.type(input, '按部门统计数量并画柱状图')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    await waitFor(() => {
      expect(chatHooks.sendMessage.mock.calls.length > 0 || screen.queryByRole('alert') !== null).toBe(true)
    })
    expect(editor.flush).not.toHaveBeenCalled()
    if (chatHooks.sendMessage.mock.calls.length > 0) {
      expect(chatHooks.sendMessage.mock.calls[0]?.[1]).toEqual({
        body: { conversationId: 'conv-1', workMode: 'collaborative', evidence: undefined, proposal: undefined },
      })
    }
  })

  it('纯文件画布支持按已批准文件列发起字段绑定提案，且绝不误选后台无关数据集', async () => {
    const user = userEvent.setup()
    const excelPlan: Draft['plan'] = {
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
    mountPanel(false, {
      dataset: undefined,
      datasets: [dataset],
      plan: excelPlan,
      selected: 'file',
      canvasId: undefined,
    })

    const input = screen.getByRole('textbox')
    await user.type(input, '按 brand 统计 price 平均值并画柱状图')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    await waitFor(() => {
      expect(chatHooks.sendMessage).toHaveBeenCalledTimes(1)
    })
    const sent = chatHooks.sendMessage.mock.calls[0]?.[1] as {
      body: {
        proposal?: {
          dataset_id?: string | null
          source_node_id?: string | null
          draft?: { dataset_versions?: Record<string, number> }
        }
      }
    }
    expect(sent.body.proposal?.dataset_id).toBeNull()
    expect(sent.body.proposal?.source_node_id).toBe('file')
    expect(sent.body.proposal?.draft?.dataset_versions).toEqual({})
  })

  it('收到口径澄清帧（如门店覆盖率缺目标门店全集分母）时展示澄清卡片并支持点击选用维度，不生成幽灵提案', async () => {
    const user = userEvent.setup()
    mountPanel(false, { dataset: marketDataset, datasets: [marketDataset] })
    chatHooks.sendMessage.mockImplementationOnce(() => {
      chatHooks.onData?.({
        type: 'data-analysis-clarification',
        data: {
          status: 'clarification_needed',
          reason_code: 'missing_denominator',
          clarification_questions: [
            '计算“门店覆盖率”缺少“目标门店全集”分母来源，请明确分母口径或补充目标门店表。',
            '请确认覆盖率的统计周期（如近 30 天或当月）。',
          ],
          available_dimensions: [
            {
              dataset_id: marketDataset.id,
              source_kind: 'external',
              port: 'output',
              field_id: 'F1',
              column: 'brand',
              label: 'brand',
              role: 'dimension',
              usage: 'available_dimension',
            },
          ],
        },
      })
      chatHooks.onFinish?.({
        message: { id: 'm-clarify', role: 'assistant', parts: [] },
        isAbort: false,
        isDisconnect: false,
        isError: false,
      })
      return Promise.resolve()
    })

    const input = screen.getByRole('textbox')
    await user.type(input, '计算门店覆盖率')
    await user.click(screen.getByRole('button', { name: /发送/ }))

    const card = await screen.findByRole('region', { name: '口径澄清' })
    expect(card).toHaveTextContent('需要澄清分析口径')
    expect(card).toHaveTextContent('目标门店全集')
    expect(screen.queryByRole('region', { name: '画布改动提案' })).toBeNull()
    expect(proposalApi.reviewAnalysisProposal).not.toHaveBeenCalled()

    await user.click(within(card).getByRole('button', { name: 'brand' }))
    expect(input).toHaveValue('按 brand 统计数量并画柱状图')
  })

  it('展示回答依据与四档模型访问档位，并在配额耗尽时给出清晰提示且保留已有画布步骤', async () => {
    const existingPlan: Draft['plan'] = {
      schema_version: 2,
      nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: marketDataset.id } }],
      edges: [],
    }
    chatHooks.error = new ApiError(403, {
      code: ErrorCode.PLAN_LIMIT_EXCEEDED,
      message: '本月 AI Token 配额已用尽，已停止新增调用并保留已有画布与审计记录',
    })
    const { editor } = mountPanel(false, {
      dataset: marketDataset,
      datasets: [marketDataset],
      plan: existingPlan,
      selected: 'root',
    })
    expect(screen.getByRole('alert')).toHaveTextContent('本月 AI Token 配额已用尽')
    expect(editor.store.getState().current.plan.nodes).toHaveLength(1)

    // 验证回答流元数据展示模型访问档位与数值引用
    cleanup()
    chatHooks.error = undefined
    const user = userEvent.setup()
    mountPanel(false, { dataset: marketDataset, datasets: [marketDataset] })
    chatHooks.sendMessage.mockImplementationOnce(() => {
      chatHooks.onData?.({
        type: 'data-analysis-answer',
        data: {
          node_code: 'N2',
          text: '品牌 A 均价 128 元',
          effective_model_access_level: 'summary',
          fact_citations: [
            {
              node_code: 'N2',
              source: '门店市场采集表',
              group_label: '品牌 A',
              metric_label: 'price',
              operation: 'avg',
              value: '128',
              numerator: '1280',
              denominator: '10',
              unit: '元',
              scope_kind: 'full',
            },
          ],
        },
      })
      chatHooks.onFinish?.({
        message: { id: 'm-ans', role: 'assistant', parts: [] },
        isAbort: false,
        isDisconnect: false,
        isError: false,
      })
      return Promise.resolve()
    })
    const input = screen.getByRole('textbox')
    await user.type(input, '有哪些可用字段')
    await user.click(screen.getByRole('button', { name: /发送/ }))

    const meta = await screen.findByRole('region', { name: '回答依据与模型档位' })
    expect(meta).toHaveTextContent('本次模型数据访问档位：汇总')
    expect(meta).toHaveTextContent('品牌 A · price：128元（分子：1280 / 分母：10）')
  })

  it('Q2-05：带筛选条件、去重与排序的自然语言问题自动携带提案基线并在纯文件画布不误选后台数据集', async () => {
    const user = userEvent.setup()
    const marketPlan: Draft['plan'] = {
      schema_version: 2,
      nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: marketDataset.id } }],
      edges: [],
    }
    mountPanel(false, {
      dataset: marketDataset,
      datasets: [marketDataset],
      plan: marketPlan,
      selected: 'root',
    })

    const input = screen.getByRole('textbox')
    await user.type(input, '只看华东区按采集编号去重后统计各品牌平均价格并降序')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    await waitFor(() => {
      expect(chatHooks.sendMessage).toHaveBeenCalledTimes(1)
    })
    const firstSent = chatHooks.sendMessage.mock.calls[0]?.[1] as {
      body: { proposal?: { dataset_id?: string | null; turn_id?: string } }
    }
    expect(firstSent.body.proposal?.dataset_id).toBe(marketDataset.id)
    expect(firstSent.body.proposal?.turn_id).toBeTruthy()

    // 切换为纯文件画布：带条件提问同样附带纯文件 proposal，绝不挂靠后台数据集
    cleanup()
    chatHooks.sendMessage.mockReset()
    const excelPlan: Draft['plan'] = {
      schema_version: 2,
      nodes: [
        {
          id: 'file1',
          type: 'excel',
          config_version: 1,
          config: { columns: { region: 'dimension', brand: 'dimension', price: 'measure' } },
        },
      ],
      edges: [],
    }
    mountPanel(false, {
      dataset: undefined,
      datasets: [dataset],
      plan: excelPlan,
      selected: 'file1',
      canvasId: undefined,
    })
    const excelInput = screen.getByRole('textbox')
    await user.type(excelInput, '排除价格大于 500 的记录后按品牌画柱状图')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    await waitFor(() => {
      expect(chatHooks.sendMessage).toHaveBeenCalledTimes(1)
    })
    const excelSent = chatHooks.sendMessage.mock.calls[0]?.[1] as {
      body: { proposal?: { dataset_id?: string | null; source_node_id?: string | null } }
    }
    expect(excelSent.body.proposal?.dataset_id).toBeNull()
    expect(excelSent.body.proposal?.source_node_id).toBe('file1')
  })

  it('Q2-06：复杂任务先渲染分析方案确认卡片，确认后按 confirmedPlanId 触发提案，取消/修改/过期均可靠阻断', async () => {
    const user = userEvent.setup()
    const marketPlan: Draft['plan'] = {
      schema_version: 2,
      nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: marketDataset.id } }],
      edges: [],
    }
    const sampleOutline = (planId: string, turnId: string) => ({
      plan_id: planId,
      turn_id: turnId,
      status: 'pending' as const,
      expires_at: new Date(Date.now() + 15 * 60 * 1000).toISOString(),
      base_version: null,
      plan_revision: null,
      source_versions: { [`dataset:${marketDataset.id}`]: marketDataset.version },
      complexity_reasons: ['包含去重清洗步骤，需先确认去重主键、保留排序依据及与筛选的执行顺序'],
      steps: [
        { step_no: 1, node_type: 'filter', action_label: '条件筛选', summary: '筛选区域等于「华东区」' },
        { step_no: 2, node_type: 'deduplicate', action_label: '按主键去重', summary: '按采集编号去重' },
        { step_no: 3, node_type: 'aggregate', action_label: '分组汇总', summary: '按品牌计算价格平均值' },
        { step_no: 4, node_type: 'sort', action_label: '结果排序', summary: '按汇总指标从高到低降序排列' },
      ],
      sources: [
        {
          source_code: 'D1',
          label: '门店市场采集表',
          source_kind: 'external' as const,
          protected: false,
          version: 1,
        },
      ],
      field_bindings: [
        {
          source_node_id: 'root',
          dataset_id: marketDataset.id,
          source_kind: 'external' as const,
          port: 'output',
          field_id: 'brand',
          column: 'brand',
          label: '品牌',
          role: 'dimension' as const,
          usage: 'group_by' as const,
        },
      ],
      methodology_notes: ['执行顺序为「先执行条件筛选，再按采集编号去重」。'],
      required_model_access_level: 'schema' as const,
      risk_warnings: ['确认本方案仅授权生成画布工作副本改动提案，绝不替代正式保存或高危写入确认。'],
    })

    // 1. 复杂任务先返回方案大纲，不打开 ProposalCard、不调用 reviewAnalysisProposal
    mountPanel(false, {
      dataset: marketDataset,
      datasets: [marketDataset],
      plan: marketPlan,
      selected: 'root',
    })
    chatHooks.sendMessage.mockImplementationOnce((_msg, opts?: { body?: { proposal?: { turn_id?: string } } }) => {
      const tid = opts?.body?.proposal?.turn_id ?? 'turn-1'
      chatHooks.onData?.({
        type: 'data-analysis-plan-outline',
        data: sampleOutline('plan-1', tid),
      })
      chatHooks.onData?.({
        type: 'data-analysis-answer',
        data: { run_id: 'run-1', text: '请确认分析方案', status: 'plan_confirmation_required' },
      })
      chatHooks.onFinish?.({
        message: { id: 'm-plan', role: 'assistant', parts: [] },
        isAbort: false,
        isDisconnect: false,
        isError: false,
      })
      return Promise.resolve()
    })

    const input = screen.getByRole('textbox')
    await user.type(input, '只看华东区按采集编号去重后统计各品牌平均价格并降序')
    await user.click(screen.getByRole('button', { name: /发送/ }))

    const card = await screen.findByRole('region', { name: '分析方案确认卡片' })
    expect(card).toHaveTextContent('待确认分析方案')
    expect(card).toHaveTextContent('预计模型访问档位：结构')
    expect(card).toHaveTextContent('条件筛选')
    expect(card).toHaveTextContent('按主键去重')
    expect(card).toHaveTextContent('门店市场采集表')
    expect(card).toHaveTextContent('绝不替代正式保存或高危写入确认')
    expect(proposalApi.reviewAnalysisProposal).not.toHaveBeenCalled()
    expect(screen.queryByRole('region', { name: '画布改动提案' })).toBeNull()

    // 2. 点击「确认方案并生成提案」后附带 confirmedPlanId 发起流，收到提案后卡片转为已确认
    proposalApi.reviewAnalysisProposal.mockResolvedValue({
      status: 200,
      data: {
        proposal_id: 'prop-confirmed-1',
        state: 'ready',
        operation_count: 4,
        candidate: {
          schema_version: 2,
          nodes: [
            ...marketPlan.nodes,
            {
              id: 'agg_1',
              type: 'aggregate',
              config_version: 1,
              config: { groups: ['brand'], measures: [{ op: 'avg', column: 'price', alias: 'total' }] },
            },
          ],
          edges: [
            { id: 'e1', source: 'root', source_port: 'output', target: 'agg_1', target_port: 'main', ordinal: 0 },
          ],
        },
      },
    })
    chatHooks.sendMessage.mockImplementationOnce(
      (_msg, opts?: { body?: { proposal?: { turn_id?: string }; confirmedPlanId?: string } }) => {
        const tid = opts?.body?.proposal?.turn_id ?? 'turn-2'
        chatHooks.onData?.({
          type: 'data-analysis-proposal',
          data: { proposal_id: 'prop-confirmed-1', turn_id: tid, base_version: null },
        })
        chatHooks.onFinish?.({
          message: { id: 'm-prop', role: 'assistant', parts: [] },
          isAbort: false,
          isDisconnect: false,
          isError: false,
        })
        return Promise.resolve()
      },
    )

    await user.click(within(card).getByRole('button', { name: '确认方案并生成提案' }))
    await waitFor(() => {
      expect(chatHooks.sendMessage).toHaveBeenCalledTimes(2)
    })
    const confirmMsg = chatHooks.sendMessage.mock.calls[1]?.[0] as { text?: string }
    expect(confirmMsg.text).toBe('确认分析方案并生成提案')
    const confirmBody = chatHooks.sendMessage.mock.calls[1]?.[1] as {
      body: { confirmedPlanId?: string; proposal?: { turn_id?: string } }
    }
    expect(confirmBody.body.confirmedPlanId).toBe('plan-1')
    expect(await screen.findByText(/已按确认方案生成待审阅提案/)).toBeVisible()
    expect(await screen.findByRole('region', { name: '画布改动提案' })).toBeVisible()

    // 3. 取消方案与修改方案要求闭环 + 画布编辑导致本地过期阻断
    cleanup()
    chatHooks.sendMessage.mockReset()
    aiApi.cancelAnalysisPlan.mockResolvedValue({
      status: 200,
      data: { plan_id: 'plan-2', state: 'cancelled' },
    })
    const { editor: editor2 } = mountPanel(false, {
      dataset: marketDataset,
      datasets: [marketDataset],
      plan: marketPlan,
      selected: 'root',
    })
    chatHooks.sendMessage.mockImplementationOnce((_msg, opts?: { body?: { proposal?: { turn_id?: string } } }) => {
      const tid = opts?.body?.proposal?.turn_id ?? 'turn-cancel'
      chatHooks.onData?.({
        type: 'data-analysis-plan-outline',
        data: sampleOutline('plan-2', tid),
      })
      chatHooks.onFinish?.({
        message: { id: 'm-plan2', role: 'assistant', parts: [] },
        isAbort: false,
        isDisconnect: false,
        isError: false,
      })
      return Promise.resolve()
    })
    await user.type(screen.getByRole('textbox'), '对比门店甲和门店乙的均价')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    const card2 = await screen.findByRole('region', { name: '分析方案确认卡片' })
    await user.click(within(card2).getByRole('button', { name: '修改方案要求' }))
    await waitFor(() => {
      expect(aiApi.cancelAnalysisPlan).toHaveBeenCalledWith('conv-1', 'plan-2', expect.any(Object))
    })
    expect(screen.getByRole('textbox')).toHaveValue('对比门店甲和门店乙的均价')
    expect(card2).toHaveTextContent('已取消分析方案')

    // 4. 画布本地修改后，确认按钮立即禁用并提示过期
    chatHooks.sendMessage.mockImplementationOnce((_msg, opts?: { body?: { proposal?: { turn_id?: string } } }) => {
      const tid = opts?.body?.proposal?.turn_id ?? 'turn-stale'
      chatHooks.onData?.({
        type: 'data-analysis-plan-outline',
        data: sampleOutline('plan-3', tid),
      })
      chatHooks.onFinish?.({
        message: { id: 'm-plan3', role: 'assistant', parts: [] },
        isAbort: false,
        isDisconnect: false,
        isError: false,
      })
      return Promise.resolve()
    })
    await user.click(screen.getByRole('button', { name: /发送/ }))
    await waitFor(() => {
      expect(chatHooks.sendMessage).toHaveBeenCalledTimes(2)
    })
    const card3 = await screen.findByRole('region', { name: '分析方案确认卡片' })
    expect(card3).toHaveTextContent('待确认分析方案')
    // 模拟用户编辑画布导致 revision 变更
    act(() => {
      editor2.store.setState({ revision: 'rev-changed-locally' })
    })
    await waitFor(() => {
      expect(within(card3).getByRole('button', { name: '确认方案并生成提案' })).toBeDisabled()
    })
    expect(card3).toHaveTextContent('方案基线或状态已变更，无法继续确认')

    // 5. 服务端返回 409 冲突（如策略变更/过期）时，卡片转为失效并展示服务端具体原因
    cleanup()
    chatHooks.sendMessage.mockReset()
    mountPanel(false, {
      dataset: marketDataset,
      datasets: [marketDataset],
      plan: marketPlan,
      selected: 'root',
    })
    chatHooks.sendMessage.mockImplementationOnce((_msg, opts?: { body?: { proposal?: { turn_id?: string } } }) => {
      const tid = opts?.body?.proposal?.turn_id ?? 'turn-409'
      chatHooks.onData?.({
        type: 'data-analysis-plan-outline',
        data: sampleOutline('plan-409', tid),
      })
      chatHooks.onFinish?.({
        message: { id: 'm-plan409', role: 'assistant', parts: [] },
        isAbort: false,
        isDisconnect: false,
        isError: false,
      })
      return Promise.resolve()
    })
    await user.type(screen.getByRole('textbox'), '对比门店甲和门店乙的均价')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    const card409 = await screen.findByRole('region', { name: '分析方案确认卡片' })
    chatHooks.sendMessage.mockImplementationOnce(() => {
      chatHooks.onError?.(
        new ApiError(409, {
          code: ErrorCode.OBJECT_VERSION_CONFLICT,
          message: '当前权限策略已变更，待确认分析方案已失效，请重新规划',
        }),
      )
      return Promise.resolve()
    })
    await user.click(within(card409).getByRole('button', { name: '确认方案并生成提案' }))
    expect(await within(card409).findByText('当前权限策略已变更，待确认分析方案已失效，请重新规划')).toBeVisible()
    expect(within(card409).getByRole('button', { name: '确认方案并生成提案' })).toBeDisabled()
  })

  it('Q2-07：支持多轮澄清续接、增量追问上下文展示、新对话重置以及字段撤权失效告警', async () => {
    const user = userEvent.setup()
    const marketPlan: Draft['plan'] = {
      schema_version: 2,
      nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: marketDataset.id } }],
      edges: [],
    }
    mountPanel(false, {
      dataset: marketDataset,
      datasets: [marketDataset],
      plan: marketPlan,
      selected: 'root',
    })

    // 1. 第 1 轮问「门店覆盖率」-> 返回 missing_denominator 澄清 + data-analysis-context（带可选维度与分母度量）
    chatHooks.sendMessage.mockImplementationOnce(() => {
      chatHooks.onData?.({
        type: 'data-analysis-clarification',
        data: {
          status: 'clarification_needed',
          reason_code: 'missing_denominator',
          missing_items: ['分组维度', '比率分母全集字段'],
          clarification_questions: ['请明确分组维度与目标门店分母字段。'],
          available_dimensions: [
            {
              source_node_id: 'root',
              dataset_id: marketDataset.id,
              source_kind: 'external',
              port: 'output',
              field_id: 'city',
              column: 'city',
              label: '城市',
              role: 'dimension',
              usage: 'available_dimension',
            },
          ],
          available_measures: [
            {
              source_node_id: 'root',
              dataset_id: marketDataset.id,
              source_kind: 'external',
              port: 'output',
              field_id: 'target_stores',
              column: 'target_stores',
              label: '目标门店数',
              role: 'measure',
              usage: 'available_measure',
            },
          ],
        },
      })
      chatHooks.onData?.({
        type: 'data-analysis-context',
        data: {
          turn_count: 1,
          inherited_from_previous: false,
          active_summary: ['待澄清口径：门店覆盖率', '待补充：分组维度、比率分母全集字段'],
          pending_clarification_reason: 'missing_denominator',
          context_invalidated_reason: null,
        },
      })
      chatHooks.onFinish?.({
        message: { id: 'm-q207-1', role: 'assistant', parts: [] },
        isAbort: false,
        isDisconnect: false,
        isError: false,
      })
      return Promise.resolve()
    })

    const input = screen.getByRole('textbox')
    await user.type(input, '门店覆盖率')
    await user.click(screen.getByRole('button', { name: /发送/ }))

    const clarCard = await screen.findByRole('region', { name: '口径澄清' })
    expect(clarCard).toHaveTextContent('待确认项：分组维度、比率分母全集字段')
    const ctxBanner = await screen.findByRole('region', { name: '多轮分析上下文' })
    expect(ctxBanner).toHaveTextContent('待补充口径')
    expect(ctxBanner).toHaveTextContent('待澄清口径：门店覆盖率')

    // 点击可选维度与可选分母度量按钮，自动组合成续接补全句
    await user.click(within(clarCard).getByRole('button', { name: '城市' }))
    expect(input).toHaveValue('按 city 统计')
    await user.click(within(clarCard).getByRole('button', { name: '目标门店数' }))
    expect(input).toHaveValue('按 city 统计，分母用 target_stores')

    // 2. 第 2 轮发送续接补全 -> 自动携带 proposal 基线，返回待确认方案大纲与「已承接上轮」上下文摘要
    chatHooks.sendMessage.mockImplementationOnce((_msg, opts?: { body?: { proposal?: { turn_id?: string } } }) => {
      const tid = opts?.body?.proposal?.turn_id ?? 'turn-q207-2'
      chatHooks.onData?.({
        type: 'data-analysis-plan-outline',
        data: {
          plan_id: 'plan-q207-ratio',
          turn_id: tid,
          status: 'pending',
          expires_at: new Date(Date.now() + 15 * 60 * 1000).toISOString(),
          base_version: null,
          plan_revision: null,
          source_versions: { [`dataset:${marketDataset.id}`]: marketDataset.version },
          complexity_reasons: ['包含比率后计算步骤，需先确认分子、分母口径及重复采集风险'],
          steps: [
            {
              step_no: 1,
              node_type: 'aggregate',
              action_label: '分组汇总',
              summary: '按城市统计记录数与目标门店数求和',
            },
            { step_no: 2, node_type: 'post_calc', action_label: '比率计算', summary: '计算分子与分母比值' },
          ],
          sources: [
            {
              source_code: 'D1',
              label: '门店市场采集表',
              source_kind: 'external',
              protected: false,
              version: 1,
            },
          ],
          field_bindings: [],
          methodology_notes: ['分子采用记录计数，分母采用目标门店数求和。'],
          required_model_access_level: 'schema',
          risk_warnings: ['如存在重复采集可能导致分子虚高，请核对是否需先去重。'],
        },
      })
      chatHooks.onData?.({
        type: 'data-analysis-context',
        data: {
          turn_count: 2,
          inherited_from_previous: true,
          active_summary: ['分组：城市', '比值：记录计数 / 目标门店数'],
          pending_clarification_reason: null,
          context_invalidated_reason: null,
        },
      })
      chatHooks.onFinish?.({
        message: { id: 'm-q207-2', role: 'assistant', parts: [] },
        isAbort: false,
        isDisconnect: false,
        isError: false,
      })
      return Promise.resolve()
    })

    await user.click(screen.getByRole('button', { name: /发送/ }))
    await waitFor(() => {
      expect(chatHooks.sendMessage).toHaveBeenCalledTimes(2)
    })
    const turn2Body = chatHooks.sendMessage.mock.calls[1]?.[1] as {
      body: { proposal?: { dataset_id?: string | null; turn_id?: string } }
    }
    expect(turn2Body.body.proposal?.dataset_id).toBe(marketDataset.id)
    expect(await screen.findByRole('region', { name: '分析方案确认卡片' })).toHaveTextContent('比率计算')
    expect(ctxBanner).toHaveTextContent('已承接上轮')
    expect(ctxBanner).toHaveTextContent('第 2 轮')
    expect(ctxBanner).toHaveTextContent('比值：记录计数 / 目标门店数')

    // 3. 字段被撤权时服务端返回 403，上下文条转为「上下文已失效」且不泄露隐藏列名
    chatHooks.sendMessage.mockImplementationOnce(() => {
      chatHooks.onError?.(
        new ApiError(403, {
          code: ErrorCode.PERMISSION_DENIED,
          message: '上一轮分析依赖的部分字段权限已变更，旧上下文已自动作废，请基于当前可见字段重新提问',
        }),
      )
      return Promise.resolve()
    })
    await user.type(input, '把华南区加一条对比分支')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    await waitFor(() => {
      expect(ctxBanner).toHaveTextContent('上下文已失效')
    })
    expect(ctxBanner).toHaveTextContent('字段权限已变化，多轮上下文已失效')

    // 4. 点击「新对话」清空多轮上下文状态条
    await user.click(screen.getByRole('button', { name: '新对话' }))
    await waitFor(() => {
      expect(screen.queryByRole('region', { name: '多轮分析上下文' })).toBeNull()
    })
  })

  it('Q2-08：四档按需授权展示样本/明细分片范围与采样局限提示，越档 403 展示明确拦截告警', async () => {
    const user = userEvent.setup()
    const marketDataset: DatasetItem = {
      id: '33333333-3333-4333-8333-333333333333',
      name: '华东市场采价表',
      person_related: false,
      kind: 'external',
      group_by: ['region', 'brand'],
      columns: { region: 'dimension', brand: 'dimension', price: 'measure' },
      version: 1,
      filterable: ['region'],
      can_edit: true,
    }
    const plan: Draft['plan'] = {
      schema_version: 2,
      nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: marketDataset.id } }],
      edges: [],
    }
    mountPanel(false, {
      dataset: marketDataset,
      datasets: [marketDataset],
      plan,
      selected: 'root',
      evidence: 'sealed-row-slice-token',
      context: {
        nodeCode: 'N1',
        title: '读取数据集 1 · 输出',
        explanation: '市场采价明细表。',
        diagnosis: '',
        next: '先分组汇总，再比较各组指标。',
        approved: false,
        rowEvidenceApproved: true,
        started: Date.now(),
      },
    })

    // 1. 抽样诊断：展示 sample 档位、有界样本范围徽标与采样局限提示，发送时不构造 proposal
    chatHooks.sendMessage.mockImplementationOnce(() => {
      chatHooks.onData?.({
        type: 'data-analysis-answer',
        data: {
          node_code: 'N1',
          text: '已抽样检查前 10 条脱敏记录，发现 1 条异常备注。',
          effective_model_access_level: 'sample',
          data_scope_kind: 'sample',
          sample_limitation:
            '有界抽样诊断：仅外发脱敏样本前 10 / 共 15 行，仅用于异常记录、脏值排查与清洗规则识别，不可直接等同于全量统计结论。',
          fact_citations: [],
        },
      })
      chatHooks.onFinish?.({
        message: { id: 'm-q208-sample', role: 'assistant', parts: [] },
        isAbort: false,
        isDisconnect: false,
        isError: false,
      })
      return Promise.resolve()
    })

    await user.click(screen.getByRole('button', { name: '抽样检查异常记录和脏值' }))
    await user.click(screen.getByRole('button', { name: /发送/ }))
    const meta = await screen.findByRole('region', { name: '回答依据与模型档位' })
    expect(meta).toHaveTextContent('本次模型数据访问档位：样本')
    expect(screen.getByTestId('analysis-answer-scope-badge')).toHaveTextContent('数据范围：有界样本')
    expect(screen.getByTestId('analysis-answer-sample-limitation')).toHaveTextContent(
      '有界抽样诊断：仅外发脱敏样本前 10',
    )
    const sampleCallBody = chatHooks.sendMessage.mock.calls[0]?.[1] as {
      body: { evidence?: string | null; proposal?: unknown }
    }
    expect(sampleCallBody.body.evidence).toBe('sealed-row-slice-token')
    expect(sampleCallBody.body.proposal).toBeUndefined()

    // 2. 明细分片核对：展示 detail 档位与有界明细分片范围
    chatHooks.sendMessage.mockImplementationOnce(() => {
      chatHooks.onData?.({
        type: 'data-analysis-answer',
        data: {
          node_code: 'N1',
          text: '已核对 15 条脱敏明细分片。',
          effective_model_access_level: 'detail',
          data_scope_kind: 'detail_slice',
          sample_limitation:
            '有界明细分片：仅外发脱敏明细分片前 15 / 共 15 行，仅用于局部逐行明细核对，不可等同于全表无界导出。',
          fact_citations: [],
        },
      })
      chatHooks.onFinish?.({
        message: { id: 'm-q208-detail', role: 'assistant', parts: [] },
        isAbort: false,
        isDisconnect: false,
        isError: false,
      })
      return Promise.resolve()
    })

    const input = screen.getByRole('textbox')
    await user.type(input, '核对明细分片记录')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    await waitFor(() => {
      expect(screen.getByTestId('analysis-answer-scope-badge')).toHaveTextContent('数据范围：有界明细分片')
    })
    expect(meta).toHaveTextContent('本次模型数据访问档位：明细')
    expect(screen.getByTestId('analysis-answer-sample-limitation')).toHaveTextContent('有界明细分片')

    // 3. 越档或涉人阻断返回 403 -> 明确错误告警
    chatHooks.sendMessage.mockRejectedValueOnce(
      new ApiError(403, {
        code: ErrorCode.PERMISSION_DENIED,
        message: '当前运行者的数据集策略仅允许「汇总」模型访问，不足以承载本次所需的「样本」级别，已停止发送',
      }),
    )
    await user.type(input, '抽样检查异常记录和脏值')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('仅允许「汇总」模型访问')
  })

  it('BL-010：三态工作模式切换在手动（仅建议）模式下绝不发送 proposal 且支持参考节点定位与切入自主模式', async () => {
    const user = userEvent.setup()
    const onSwitchToAutonomous = vi.fn()
    const locateNode = vi.fn()
    const store = createWorkspace()
    store.setState({
      draftReady: true,
      current: {
        plan: {
          schema_version: 2,
          nodes: [
            {
              id: 'src',
              type: 'dataset',
              config_version: 1,
              config: { dataset_id: dataset.id },
            },
          ],
          edges: [],
        },
        parameters: [],
        selected: 'src',
      },
    })
    const editor = {
      store,
      specs,
      dataset,
      datasets: [dataset],
      blocked: false,
      flush: vi.fn().mockResolvedValue(null),
    }
    analysisBinding.setState(
      {
        tenant: 'tenant-1',
        canvasId: 'canvas-1',
        editor,
        locateNode,
        canvasNodeIds: new Set(['src']),
      },
      true,
    )
    const client = createAppQueryClient()
    render(
      <QueryClientProvider client={client}>
        <AnalysisChatPanel
          sessionManager={sessionManager}
          tenant="tenant-1"
          onSwitchToAutonomous={onSwitchToAutonomous}
        />
      </QueryClientProvider>,
    )

    // 默认处于协作模式
    expect(screen.getByTestId('ai-work-mode-switcher')).toBeVisible()
    expect(screen.getByTestId('ai-mode-collaborative')).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByTestId('ai-mode-manual')).toHaveAttribute('aria-pressed', 'false')

    // 切换至手动（仅建议）模式：隐藏改图快捷提案词，显示手动模式说明
    await user.click(screen.getByTestId('ai-mode-manual'))
    expect(screen.getByTestId('ai-mode-manual')).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByTestId('ai-work-mode-hint')).toHaveTextContent('手动模式（仅建议）')
    expect(screen.queryByRole('button', { name: /按部门统计/ })).toBeNull()

    // 即使输入协作改图句式，也发送 workMode='manual' 且绝不附带 proposal、不调用 editor.flush()
    chatHooks.sendMessage.mockImplementationOnce(() => {
      chatHooks.onData?.({
        type: 'data-analysis-answer',
        data: {
          text: '【手动模式（仅建议）】建议拖入汇总与图表节点。',
          node_id: 'src',
        },
      })
      // 即便服务端异常下发 proposal/plan 帧，手动模式也必须忽略，不渲染提案卡
      chatHooks.onData?.({
        type: 'data-analysis-plan-outline',
        data: {
          plan_id: 'plan-ignored',
          turn_id: 'turn-ignored',
          expires_at: '2099-01-01T00:00:00Z',
          steps: [],
          complexity_reasons: ['multi_step'],
        },
      })
      chatHooks.onFinish?.({
        message: { id: 'm-manual-1', role: 'assistant', parts: [] },
        isAbort: false,
        isDisconnect: false,
        isError: false,
      })
      return Promise.resolve()
    })

    const input = screen.getByRole('textbox')
    await user.type(input, '按部门统计数量并画柱状图')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    await waitFor(() => {
      expect(chatHooks.sendMessage).toHaveBeenCalledTimes(1)
    })
    expect(editor.flush).not.toHaveBeenCalled()
    expect(chatHooks.sendMessage.mock.calls[0]?.[1]).toEqual({
      body: {
        conversationId: 'conv-1',
        workMode: 'manual',
        evidence: undefined,
        proposal: undefined,
      },
    })
    expect(screen.queryByText('确认方案')).toBeNull()

    // 参考节点定位按钮可用
    const locateBtn = await screen.findByTestId('chat-answer-locate-node-btn')
    await user.click(locateBtn)
    expect(locateNode).toHaveBeenCalledWith('src')

    // 点击「自主」模式入口触发切换到自主探索工作台
    await user.click(screen.getByTestId('ai-mode-autonomous'))
    expect(onSwitchToAutonomous).toHaveBeenCalledTimes(1)
  })

  it('BL-010 预审回归：双分支画布手动建议优先定位提问时选中节点，无选中时明确标注建议起点；方案确认在途期间禁止切换模式', async () => {
    const user = userEvent.setup()
    const locateNode = vi.fn()
    const dualBranchPlan: Draft['plan'] = {
      schema_version: 2,
      nodes: [
        { id: 'src', type: 'dataset', label: '原始数据', config_version: 1, config: { dataset_id: dataset.id } },
        {
          id: 'branch_a',
          type: 'aggregate',
          label: '华东分支汇总',
          config_version: 1,
          config: { groups: ['department_name'], measures: [{ op: 'count', alias: 'cnt' }] },
        },
        {
          id: 'branch_b',
          type: 'aggregate',
          label: '华南分支汇总',
          config_version: 1,
          config: { groups: ['department_name'], measures: [{ op: 'count', alias: 'cnt' }] },
        },
      ],
      edges: [
        { id: 'e1', source: 'src', source_port: 'output', target: 'branch_a', target_port: 'main', ordinal: 0 },
        { id: 'e2', source: 'src', source_port: 'output', target: 'branch_b', target_port: 'main', ordinal: 0 },
      ],
    }
    const store = createWorkspace()
    store.setState({
      draftReady: true,
      current: { plan: dualBranchPlan, parameters: [], selected: 'branch_a' },
    })
    const flushGate: { release?: () => void } = {}
    let blockFlush = false
    const editor = {
      store,
      specs,
      dataset,
      datasets: [dataset],
      blocked: false,
      flush: vi.fn(() => {
        if (!blockFlush) return Promise.resolve('rev-1')
        return new Promise<string | null>((resolve) => {
          flushGate.release = () => {
            resolve('rev-1')
          }
        })
      }),
    }
    analysisBinding.setState(
      {
        tenant: 'tenant-1',
        canvasId: 'canvas-1',
        editor,
        locateNode,
        canvasNodeIds: new Set(['src', 'branch_a', 'branch_b']),
      },
      true,
    )
    const client = createAppQueryClient()
    render(
      <QueryClientProvider client={client}>
        <AnalysisChatPanel sessionManager={sessionManager} tenant="tenant-1" onSwitchToAutonomous={vi.fn()} />
      </QueryClientProvider>,
    )

    // 1. 切换手动模式并选中 branch_a 提问：即使服务端返回数组末节点 branch_b，也优先定位提问时选中的 branch_a
    await user.click(screen.getByTestId('ai-mode-manual'))
    chatHooks.sendMessage.mockImplementationOnce(() => {
      chatHooks.onData?.({
        type: 'data-analysis-answer',
        data: { text: '【手动模式（仅建议）】按步骤配置。', node_id: 'branch_b' },
      })
      chatHooks.onFinish?.({
        message: { id: 'm-dual-1', role: 'assistant', parts: [] },
        isAbort: false,
        isDisconnect: false,
        isError: false,
      })
      return Promise.resolve()
    })

    const input = screen.getByRole('textbox')
    await user.type(input, '按部门统计数量并画柱状图')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    const selectedHint = await screen.findByTestId('chat-answer-node-hint')
    expect(selectedHint).toHaveTextContent('参考节点（提问时选中）：华东分支汇总')
    const locateSelectedBtn = screen.getByTestId('chat-answer-locate-node-btn')
    expect(locateSelectedBtn).toHaveTextContent('定位选中节点')
    await user.click(locateSelectedBtn)
    expect(locateNode).toHaveBeenCalledWith('branch_a')

    // 2. 清空选中节点后再提问：明确标注为「建议起点（未选中目标节点）」并定位服务端返回的建议起点
    locateNode.mockClear()
    act(() => {
      store.setState({ current: { plan: dualBranchPlan, parameters: [], selected: '' } })
    })
    chatHooks.sendMessage.mockImplementationOnce(() => {
      chatHooks.onData?.({
        type: 'data-analysis-answer',
        data: { text: '【手动模式（仅建议）】按步骤配置。', node_id: 'branch_b' },
      })
      chatHooks.onFinish?.({
        message: { id: 'm-dual-2', role: 'assistant', parts: [] },
        isAbort: false,
        isDisconnect: false,
        isError: false,
      })
      return Promise.resolve()
    })
    await user.type(input, '增加一个排序节点')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    await waitFor(() => {
      expect(screen.getByTestId('chat-answer-node-hint')).toHaveTextContent('建议起点（未选中目标节点）：华南分支汇总')
    })
    const locateStartBtn = screen.getByTestId('chat-answer-locate-node-btn')
    expect(locateStartBtn).toHaveTextContent('定位建议起点')
    await user.click(locateStartBtn)
    expect(locateNode).toHaveBeenCalledWith('branch_b')

    // 3. 协作模式下触发复杂待确认方案，在 confirmPlan 在途（planBusy=true）期间禁止切换至手动/自主模式
    await user.click(screen.getByTestId('ai-mode-collaborative'))
    act(() => {
      store.setState({ current: { plan: dualBranchPlan, parameters: [], selected: 'branch_a' } })
    })
    chatHooks.sendMessage.mockImplementationOnce(() => {
      chatHooks.onData?.({
        type: 'data-analysis-plan-outline',
        data: {
          plan_id: 'plan-busy-1',
          turn_id: 'turn-busy-1',
          expires_at: '2099-01-01T00:00:00Z',
          source_versions: { [dataset.id]: 1 },
          steps: [{ step_no: 1, title: '分组汇总', detail: '按部门统计数量' }],
          complexity_reasons: ['multi_step'],
        },
      })
      chatHooks.onFinish?.({
        message: { id: 'm-plan-1', role: 'assistant', parts: [] },
        isAbort: false,
        isDisconnect: false,
        isError: false,
      })
      return Promise.resolve()
    })
    await user.type(input, '按部门统计数量并画柱状图')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    const confirmPlanBtn = await screen.findByRole('button', { name: /确认方案并生成提案/ })

    // 挂起 confirmPlan 内部的 captureBase/flush，验证 planBusy 期间三态按钮全部禁用
    blockFlush = true
    await user.click(confirmPlanBtn)
    await waitFor(() => {
      expect(screen.getByTestId('ai-mode-manual')).toBeDisabled()
      expect(screen.getByTestId('ai-mode-collaborative')).toBeDisabled()
      expect(screen.getByTestId('ai-mode-autonomous')).toBeDisabled()
    })
    flushGate.release?.()
    await waitFor(() => {
      expect(screen.getByTestId('ai-mode-manual')).toBeEnabled()
    })
  })
})
