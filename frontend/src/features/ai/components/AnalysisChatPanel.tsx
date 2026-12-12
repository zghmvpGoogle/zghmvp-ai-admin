import { useChat } from '@ai-sdk/react'
import { Button } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { captureBase, type ProposalEditor } from '@/features/canvas/proposal'
import { ProposalCard, type Ticket } from './ProposalCard'
import { DeleteConversationButton } from './AnalysisHistoryCleanup'
import { DefaultChatTransport, validateUIMessages } from 'ai'
import { useEffect, useMemo, useRef, useState } from 'react'
import { useStore } from 'zustand'
import {
  createAnalysisConversation,
  getAnalysisConversation,
  getListAnalysisConversationsQueryKey,
  getStreamAnalysisChatUrl,
  useListAnalysisConversations,
} from '@/api/generated/react-query/ai/ai'
import { ProSelect } from '@/components/common/ProSelect'
import { ApiError } from '@/lib/api-client'
import { formatDateTimeMinute } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import type { SessionManager } from '@/lib/session-manager'
import { analysisBinding } from '@/features/ai/analysis-context'
import { AiSender } from './AiSender'

interface Props {
  sessionManager: SessionManager
  tenant: string
}

function failureMessage(error: Error | undefined) {
  if (error instanceof ApiError) {
    if (error.status === 422)
      return '请按示例提问，去掉名称和筛选条件。改图前请选择数据集，询问汇总前请运行并选中节点。'
    if (error.status === 403 || error.status === 404) return '无法访问这段对话，请检查画布和数据集权限。'
    if (error.status === 429) return '已达到问答使用上限，请稍后再试或联系管理员。'
    if (error.status === 409) return '对话仍在处理中，请稍后再试。'
  }
  return '分析问答未完成，请稍后重试。若问题持续，请联系管理员检查模型配置。'
}

export default function AnalysisChatPanel({ sessionManager, tenant }: Props) {
  const binding = useStore(analysisBinding)
  if (binding.tenant !== tenant) return null
  return <Conversation key={binding.canvasId ?? 'blank'} {...binding} tenant={tenant} sessionManager={sessionManager} />
}

function Conversation({
  tenant,
  canvasId,
  evidence,
  editor,
  sessionManager,
}: Props & { canvasId?: string; evidence?: string | null; editor?: ProposalEditor }) {
  const client = useQueryClient()
  const [datasetId, setDatasetId] = useState('')
  const dataset =
    editor?.dataset ??
    (editor?.datasets.length === 1 ? editor.datasets[0] : editor?.datasets.find((d) => d.id === datasetId))
  const [ticket, setTicket] = useState<Ticket>()
  const sending = useRef<Ticket | undefined>(undefined)
  const received = useRef(false)
  const answered = useRef(false)
  const [id, setId] = useState('')
  const [input, setInput] = useState('')
  const [pending, setPending] = useState(false)
  const [failure, setFailure] = useState('')
  const log = useRef<HTMLDivElement>(null)
  const params = { canvas_id: canvasId, page_size: 100 }
  const history = useListAnalysisConversations(params, {
    query: { queryKey: withTenantQueryKey(getListAnalysisConversationsQueryKey(params), tenant) },
  })
  const items = history.data?.status === 200 ? history.data.data.items : []
  const controller = useRef(new AbortController())
  const transport = useMemo(
    () =>
      new DefaultChatTransport({
        fetch: sessionManager.apiStreamFetch,
        prepareSendMessagesRequest: ({ messages, body }) => {
          const latest = messages.at(-1)
          const text = latest?.parts.find((part) => part.type === 'text')
          if (latest?.role !== 'user' || !text || typeof body?.conversationId !== 'string')
            throw new Error('分析问题无效')
          return {
            api: getStreamAnalysisChatUrl(body.conversationId),
            body: {
              question: text.text,
              evidence: typeof body.evidence === 'string' ? body.evidence : null,
              proposal: body.proposal as unknown,
            },
          }
        },
      }),
    [sessionManager],
  )
  const { messages, status, sendMessage, setMessages, stop, clearError, error } = useChat({
    transport,
    onData: (part) => {
      if (
        part.type === 'data-analysis-proposal' &&
        part.data &&
        typeof part.data === 'object' &&
        'turn_id' in part.data &&
        part.data.turn_id === sending.current?.base.turn_id
      )
        received.current = true
      if (part.type === 'data-analysis-answer') answered.current = true
    },
    onFinish: ({ isAbort, isDisconnect, isError }) => {
      const active = sending.current
      sending.current = undefined
      if (active && (received.current || isDisconnect || (!answered.current && !isError))) {
        editor?.store.setState({ comparison: undefined })
        setTicket({ ...active, cancelled: isAbort })
      }
      void client.invalidateQueries({ queryKey: getListAnalysisConversationsQueryKey() })
    },
  })
  const streaming = status === 'streaming' || status === 'submitted'
  useEffect(() => {
    const current = new AbortController()
    controller.current = current
    return () => {
      current.abort()
      void stop()
    }
  }, [stop])
  useEffect(() => {
    const list = log.current
    if (list) list.scrollTop = list.scrollHeight
  }, [messages, ticket])

  async function open(next: string) {
    if (pending || streaming) return
    setPending(true)
    setFailure('')
    clearError()
    try {
      const response = next ? await getAnalysisConversation(next, { signal: controller.current.signal }) : null
      if (response && response.status !== 200) throw new Error('无法读取历史')
      const saved = response?.data.messages ?? []
      setMessages(saved.length ? await validateUIMessages({ messages: saved }) : [])
      setId(next)
      setTicket(undefined)
      editor?.store.setState({ comparison: undefined })
      setInput('')
    } catch {
      setFailure('无法读取这段对话，请刷新后重试。')
    } finally {
      setPending(false)
    }
  }

  async function send() {
    const text = input.trim()
    if (!text || pending || streaming) return
    setPending(true)
    setFailure('')
    clearError()
    try {
      let conversationId = id
      if (!conversationId) {
        const response = await createAnalysisConversation(
          { canvas_id: canvasId },
          { signal: controller.current.signal },
        )
        if (controller.current.signal.aborted) return
        if (response.status !== 201) throw new Error('创建分析会话失败')
        conversationId = response.data.conversation_id
        setId(conversationId)
        void history.refetch()
      }
      const proposal = editor && dataset && !editor.blocked ? await captureBase(editor, dataset) : undefined
      if (controller.current.signal.aborted) return
      received.current = false
      answered.current = false
      sending.current = proposal
        ? { base: proposal, conversation: conversationId, decision: crypto.randomUUID() }
        : undefined
      setInput('')
      await sendMessage({ text }, { body: { conversationId, evidence, proposal } })
    } catch {
      setFailure('未能发送问题，请检查草稿同步状态后重试。')
    } finally {
      setPending(false)
    }
  }

  return (
    <>
      <div className="flex items-center gap-2">
        <ProSelect
          size="sm"
          aria-label="分析会话历史"
          className="min-w-0 flex-1"
          value={id}
          placeholder="当前新对话"
          disabled={pending || streaming || !items.length}
          onChange={(next) => {
            void open(next)
          }}
          options={items.map((item) => ({
            value: item.conversation_id,
            label: item.title ?? '新对话',
            meta: formatDateTimeMinute(item.last_message_at ?? item.created_at),
          }))}
        />
        <Button
          size="sm"
          variant="outline"
          isDisabled={pending || streaming || !id}
          onPress={() => {
            void open('')
          }}
        >
          新对话
        </Button>
        {id && (
          <DeleteConversationButton
            key={id}
            id={id}
            label={`当前对话 ${id.slice(-8)}`}
            disabled={pending || streaming}
            onDeleted={() => {
              void open('')
            }}
          />
        )}
      </div>
      <p className="text-xs leading-relaxed text-muted">
        {editor
          ? '改图前可查看差异，应用后需另行保存。'
          : canvasId
            ? '只读已保存的画布。'
            : '打开或保存画布后可询问结构。'}
        字段和节点仅使用代号。
      </p>
      {editor && !editor.dataset && editor.datasets.length > 1 && (
        <ProSelect
          aria-label="提案数据集"
          placeholder="为提案选择数据集"
          size="sm"
          value={datasetId}
          options={editor.datasets.map((d) => ({ label: d.name, value: d.id }))}
          disabled={streaming || pending}
          onChange={setDatasetId}
        />
      )}
      <div
        ref={log}
        role="log"
        aria-label="分析问答记录"
        className="flex min-h-28 flex-1 flex-col gap-3 overflow-y-auto text-sm"
      >
        {!messages.length && (
          <div className="flex flex-col items-start gap-2">
            {[
              ...(dataset ? [dataset.person_related ? '按部门统计人数并画柱状图' : '按部门统计数量并画柱状图'] : []),
              '有哪些可用字段',
              '支持哪些节点类型',
              ...(canvasId ? ['解释当前画布结构'] : []),
              ...(evidence ? ['解读本次汇总结果'] : []),
            ].map((question) => (
              <Button
                size="sm"
                variant="secondary"
                key={question}
                onPress={() => {
                  setInput(question)
                }}
              >
                {question}
              </Button>
            ))}
          </div>
        )}
        {messages.map((message) => (
          <p
            key={message.id}
            className={
              message.role === 'user'
                ? 'self-end rounded-md bg-accent-soft p-2 break-all text-accent-soft-foreground'
                : 'break-words whitespace-pre-wrap text-foreground'
            }
          >
            {message.parts.map((part) => (part.type === 'text' ? part.text : '')).join('')}
          </p>
        ))}
        {ticket && editor && <ProposalCard key={ticket.base.turn_id} ticket={ticket} editor={editor} />}
        {streaming && (
          <p role="status" className="text-xs text-muted">
            正在核对分析依据…
          </p>
        )}
      </div>
      {(error || failure || history.isError) && (
        <p role="alert" className="text-xs text-danger">
          {failure || (history.isError ? '无法加载会话列表。' : failureMessage(error))}
        </p>
      )}
      {canvasId && (
        <p className="text-xs text-muted">
          {evidence ? '已选中本次运行的汇总节点。' : '运行并选中分组汇总节点后，可询问结果。'}
        </p>
      )}
      <div className="-mx-4 -mb-4">
        <AiSender
          value={input}
          onChange={setInput}
          onSubmit={() => {
            void send()
          }}
          onStop={() => {
            void stop()
          }}
          isStreaming={streaming}
          isDisabled={pending && !streaming}
        />
      </div>
    </>
  )
}
