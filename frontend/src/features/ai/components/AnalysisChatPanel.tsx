import { useChat } from '@ai-sdk/react'
import { Button, TextArea } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { contentOf } from '@/features/canvas/drafts'
import type { Draft, Step } from '@/features/canvas/model'
import { captureBase, type ProposalEditor } from '@/features/canvas/proposal'
import type { AssistantContext } from '@/features/canvas/assistant'
import { useAnalysisAnswers } from '@/features/ai/analysis-answers'
import { AnalysisGuide } from './AnalysisGuide'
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
      return '可询问画布结构、字段、节点类型或汇总结果。暂不支持筛选条件。改图前请选择数据集，询问汇总前请运行并选中节点。'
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

const instructions = {
  sql: ['按维度统计数量', '计算平均值'],
  python: ['将度量乘以二', '计算平均值'],
  formula: ['将度量乘以二', '将空值填零', '计算文本长度', '提取年份'],
}
export interface AssistantProps extends Props {
  editor: ProposalEditor
}
interface Target {
  kind: keyof typeof instructions
  snapshot: () => Draft
  apply: (node: Step, proposal: string) => void
}
export function NodeAssistant({ target, ...props }: AssistantProps & { target: Target }) {
  return <Conversation {...props} canvasId={props.editor.store.getState().saved?.id} target={target} />
}

function Conversation({
  target,
  tenant,
  canvasId,
  evidence,
  context,
  editor,
  sessionManager,
}: Props & {
  canvasId?: string
  context?: AssistantContext
  evidence?: string | null
  editor?: ProposalEditor
  target?: Target
}) {
  const answers = useAnalysisAnswers(evidence)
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
    query: { queryKey: withTenantQueryKey(getListAnalysisConversationsQueryKey(params), tenant), enabled: !target },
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
    onFinish: ({ message, isAbort, isDisconnect, isError }) => {
      if (!isAbort && !isDisconnect && !isError && answered.current) answers.complete(message)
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
    if (list && (messages.length || ticket)) list.scrollTop = list.scrollHeight
  }, [messages, ticket, status])
  useEffect(() => {
    if (log.current && context?.title) log.current.scrollTop = 0
  }, [context?.title, context?.diagnosis, evidence])

  async function open(next: string) {
    if (pending || streaming) return
    setPending(true)
    setFailure('')
    clearError()
    try {
      const response = next ? await getAnalysisConversation(next, { signal: controller.current.signal }) : null
      if (response && response.status !== 200) throw new Error('无法读取历史')
      const saved = response?.data.messages ?? []
      const restored = saved.length ? await validateUIMessages({ messages: saved }) : []
      answers.restore(restored)
      setMessages(restored)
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

  async function send(instruction?: string) {
    const text = instruction ?? input.trim()
    if (!text || pending || streaming) return
    if (
      !target &&
      /^(?:请|帮我)?(?:解释(?:一下)?(?:这个|当前|选中)?节点|(?:这个|当前)?节点做了什么|为什么(?:运行)?失败|诊断(?:运行)?失败|推荐下一步|下一步(?:做什么|怎么做))[？?。！!]*$/.test(
        text,
      )
    ) {
      clearError()
      setFailure(context ? '' : '请先在画布中选中要了解的节点。')
      if (context) {
        setInput('')
        log.current?.querySelector<HTMLElement>('[aria-label="当前节点助手"]')?.focus()
        if (log.current) log.current.scrollTop = 0
      }
      return
    }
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
        if (!target) void history.refetch()
      }
      const proposal = editor && dataset && !editor.blocked ? await captureBase(editor, dataset) : undefined
      if (controller.current.signal.aborted) return
      if (target && proposal && dataset && editor) {
        const snapshot = target.snapshot()
        proposal.anchor = snapshot.selected
        proposal.anchor_port = 'output'
        proposal.draft = contentOf(snapshot, proposal.draft.dataset_versions, editor.store.getState().saved)
        setTicket(undefined)
      }
      if (!target) {
        const latest = analysisBinding.getState()
        if (latest.evidence !== evidence || latest.context?.title !== context?.title || latest.canvasId !== canvasId) {
          setFailure('当前节点或汇总依据已变化，请核对后重新发送。')
          return
        }
      }
      answers.begin()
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

  if (target && editor)
    return (
      <section
        aria-label="节点助手"
        className="grid min-w-0 gap-2 rounded-lg border border-separator bg-surface-secondary p-3 text-sm"
      >
        <p className="font-medium">节点助手</p>
        <p className="text-xs text-muted">仅发送支持的指令、节点类型和输入字段代号与类型。请按下方示例描述计算。</p>
        <div className="flex min-w-0 items-center gap-2">
          <TextArea
            className="min-w-0 flex-1"
            aria-label="起草指令"
            placeholder={instructions[target.kind][0]}
            rows={1}
            maxLength={120}
            value={input}
            onChange={(event) => {
              setInput(event.target.value)
            }}
          />
          <Button
            size="sm"
            isDisabled={!input.trim() || pending || streaming || editor.blocked}
            onPress={() => void send(`起草${target.kind === 'formula' ? '公式' : target.kind}${input.trim()}`)}
          >
            起草候选
          </Button>
        </div>
        <div className="flex flex-wrap gap-2">
          {instructions[target.kind].map((label) => (
            <Button
              key={label}
              size="sm"
              variant="outline"
              isDisabled={pending || streaming || editor.blocked}
              onPress={() => void send(`起草${target.kind === 'formula' ? '公式' : target.kind}${label}`)}
            >
              {label}
            </Button>
          ))}
        </div>
        {streaming && <p role="status">正在校验候选…</p>}
        {(error || failure) && (
          <p role="alert" className="text-danger">
            {failure || failureMessage(error)}
          </p>
        )}
        {ticket && <ProposalCard key={ticket.base.turn_id} editor={editor} ticket={ticket} onNode={target.apply} />}
        {!streaming && !pending && !ticket && messages.length > 0 && !error && (
          <p role="status">请检查输入列是否支持这项运算。</p>
        )}
      </section>
    )

  return (
    <>
      <div className="flex items-center gap-2">
        <ProSelect
          size="sm"
          aria-label="分析会话历史"
          className="min-w-0 flex-1"
          triggerClassName="pe-7"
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
          ? '先预览差异，再应用到草稿。可撤销，正式保存需另行确认。'
          : canvasId
            ? '只读已保存的画布。'
            : '打开或保存画布后可询问结构。'}
        模型仅接收受控指令、代号和获准的汇总事实。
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
        {context && (
          <AnalysisGuide
            context={context}
            editor={editor}
            canAsk={!!evidence}
            disabled={pending || streaming}
            choose={setInput}
          />
        )}
        {!messages.length && (
          <div className="flex flex-col items-start gap-2">
            {[
              ...(dataset && !context
                ? [dataset.person_related ? '按部门统计人数并画柱状图' : '按部门统计数量并画柱状图']
                : []),
              ...(editor?.dataset
                ? ['起草 SQL 按维度统计数量', ...(editor.specs.python?.can_add ? ['起草 Python 将度量乘以二'] : [])]
                : []),
              '有哪些可用字段',
              '支持哪些节点类型',
              ...(canvasId ? ['解释当前画布结构'] : []),
              ...(evidence && !context ? ['解读本次汇总结果'] : []),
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
        {messages
          .filter((message) => answers.visible(message))
          .map((message) => (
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
      {canvasId && (!context || evidence) && (
        <p className="text-xs text-muted">
          {evidence
            ? `仅依据${context ? ` ${context.title} ` : ''}本次运行的可见汇总。`
            : '运行并选中分组汇总节点后，可询问结果。'}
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
