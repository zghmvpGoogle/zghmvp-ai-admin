import { QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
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
  error: undefined as Error | undefined,
}))

const aiApi = vi.hoisted(() => ({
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
  useChat: (opts: { onFinish?: typeof chatHooks.onFinish; onData?: typeof chatHooks.onData }) => {
    chatHooks.onFinish = opts.onFinish
    chatHooks.onData = opts.onData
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
      body: { conversationId: 'conv-1', evidence: undefined, proposal: undefined },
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
        body: { conversationId: 'conv-1', evidence: undefined, proposal: undefined },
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
})
