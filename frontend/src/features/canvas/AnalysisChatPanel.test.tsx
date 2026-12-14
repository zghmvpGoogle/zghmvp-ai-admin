import { QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ErrorCode, type DatasetItem } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { analysisBinding } from '@/features/ai/analysis-context'
import AnalysisChatPanel from '@/features/ai/components/AnalysisChatPanel'
import { createWorkspace } from '@/features/canvas/model'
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

function mountPanel(blocked: boolean) {
  const store = createWorkspace()
  store.setState({ draftReady: true })
  const editor = {
    store,
    specs,
    dataset,
    datasets: [dataset],
    blocked,
    flush: vi.fn().mockResolvedValue(null),
  }
  analysisBinding.setState({ tenant: 'tenant-1', canvasId: 'canvas-1', editor }, true)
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
})
