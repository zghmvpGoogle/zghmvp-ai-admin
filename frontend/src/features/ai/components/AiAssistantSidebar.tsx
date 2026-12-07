import { useChat } from '@ai-sdk/react'
import { Alert, AlertDialog, Button, CloseButton, Spinner } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { useLocation } from '@tanstack/react-router'
import {
  DefaultChatTransport,
  isToolUIPart,
  lastAssistantMessageIsCompleteWithApprovalResponses,
  type UIMessage,
} from 'ai'
import { History, MessageSquarePlus, ShieldCheck, Sparkles, Trash2, X } from 'lucide-react'
import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from 'react'
import { useStore } from 'zustand'
import { createStore } from 'zustand/vanilla'

import {
  AiConfirmationDecision,
  AiConfirmationState,
  ErrorCode,
  type AiConfirmationCardPayload,
  type AiContextSummaryPayload,
  type AiErrorPayload,
} from '@/api/generated/model'
import { getAiConversation, getStreamAiChatUrl, saveAiConfirmationDecision } from '@/api/generated/react-query/ai/ai'
import { hasPermission } from '@/components/common'
import { AiConfirmationCard } from '@/features/ai/components/AiConfirmationCard'
import { AiMarkdown } from '@/features/ai/components/AiMarkdown'
import { AiSender } from '@/features/ai/components/AiSender'
import { AiThoughtChain, type ThoughtStepItem } from '@/features/ai/components/AiThoughtChain'
import {
  confirmationCardsReducer,
  executeConfirmationDecisionFlow,
  hasBlockingPendingConfirmations,
  hasStalledDecidedBatch,
  type ManagedConfirmationCard,
} from '@/features/ai/confirmation-state'
import {
  AI_CONTEXT_ROUTE_LABELS,
  AI_PERMISSIONS,
  formatAiErrorMessage,
  resolveAiContextRouteFromPathname,
} from '@/features/ai/constants'
import {
  aiPageContextStore,
  toAiChatContextPayload,
  type AiPageContextInput,
  type AiPageContextStore,
} from '@/features/ai/context-store'
import {
  getTenantScopedAiConversationsQueryKey,
  useAiConversationsListQuery,
  useCreateAiConversation,
  useDeleteAiConversation,
} from '@/features/ai/hooks'
import { ApiError, isStaleSessionResponseError } from '@/lib/api-client'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

type AiChatDataParts = {
  'ai-confirmation': AiConfirmationCardPayload
  'ai-context': AiContextSummaryPayload
  'ai-error': AiErrorPayload
}

export type AdminAiUIMessage = UIMessage<unknown, AiChatDataParts>

export interface AiAssistantToggleButtonProps {
  readonly sessionManager?: SessionManager
  readonly contextStore?: AiPageContextStore
}

/**
 * 顶栏 AI 助手侧栏开合按钮：仅对持有 ai:assistant:use 的租户成员渲染。
 */
export function AiAssistantToggleButton({
  sessionManager = defaultSessionManager,
  contextStore = aiPageContextStore,
}: AiAssistantToggleButtonProps) {
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const sidebarOpen = useStore(contextStore, (state) => state.sidebarOpen)

  if (!hasPermission(permissions, AI_PERMISSIONS.assistantUse)) {
    return null
  }

  return (
    <Button
      type="button"
      size="sm"
      variant={sidebarOpen ? 'secondary' : 'outline'}
      aria-label={sidebarOpen ? '收起 AI 助手' : '打开 AI 助手'}
      aria-expanded={sidebarOpen}
      data-testid="ai-assistant-toggle-btn"
      onPress={() => {
        contextStore.getState().toggleSidebar()
      }}
    >
      <Sparkles className="size-3.5 text-accent" aria-hidden="true" />
      <span className="hidden lg:inline">AI 助手</span>
    </Button>
  )
}

function normalizeHydratedMessages(
  rawMessages: readonly Record<string, unknown>[],
  confirmations: readonly AiConfirmationCardPayload[],
): AdminAiUIMessage[] {
  const cardByToolCallId = new Map<string, AiConfirmationCardPayload>()
  for (const card of confirmations) {
    cardByToolCallId.set(card.tool_call_id, card)
  }

  const result: AdminAiUIMessage[] = []
  for (let idx = 0; idx < rawMessages.length; idx += 1) {
    const raw = rawMessages[idx]
    if (!raw || typeof raw !== 'object') {
      continue
    }
    const role = raw.role === 'user' || raw.role === 'assistant' || raw.role === 'system' ? raw.role : null
    if (role === null) {
      continue
    }
    const id = typeof raw.id === 'string' && raw.id ? raw.id : `hydrated-${String(idx)}`
    const rawParts = Array.isArray(raw.parts) ? (raw.parts as Record<string, unknown>[]) : []
    const normalizedParts = rawParts.map((part) => {
      if (
        typeof part.type === 'string' &&
        (part.type.startsWith('tool-') || part.type === 'dynamic-tool') &&
        typeof part.toolCallId === 'string'
      ) {
        const card = cardByToolCallId.get(part.toolCallId)
        if (card) {
          if (card.decision === AiConfirmationDecision.pending && card.state === AiConfirmationState.open) {
            return {
              ...part,
              state: 'approval-requested',
              approval: { id: card.tool_call_id },
            }
          }
          if (part.state === 'input-available' || part.state === 'approval-requested') {
            return {
              ...part,
              state: 'approval-responded',
              approval: {
                id: card.tool_call_id,
                approved: card.decision === AiConfirmationDecision.approved && card.state !== AiConfirmationState.void,
              },
            }
          }
        }
      }
      return part
    })
    result.push({
      id,
      role,
      parts: normalizedParts as AdminAiUIMessage['parts'],
    })
  }
  return result
}

function extractToolName(part: Record<string, unknown>): string {
  if (part.type === 'dynamic-tool' && typeof part.toolName === 'string') {
    return part.toolName
  }
  if (typeof part.type === 'string' && part.type.startsWith('tool-')) {
    return part.type.slice(5)
  }
  return 'unknown_tool'
}

export interface AiAssistantSidebarProps {
  readonly sessionManager?: SessionManager
  readonly contextStore?: AiPageContextStore
}

/**
 * 全局 328px AI 助手侧栏（仅挂载在 _tenant 布局右侧，严禁挂载于 _platform / _public）：
 * - ≥1280px 固定 328px 右侧栏，<1280px 切换右侧抽屉覆盖；
 * - 顶部语境与脱敏提示条、历史会话管理、Streamdown、ThoughtChain、8px 确认凭证卡与 IME 安全 Sender；
 * - 切换租户时同步中止流、将全部卡片立即置为「已失效」，并重置会话与语境缓存。
 */
interface ToolTimingEntry {
  startedAt: number
  elapsedMs: number | null
}

interface SidebarRuntimeState {
  activeConversationId: string | null
  resolvedContext: AiPageContextInput
  toolTimings: Readonly<Record<string, ToolTimingEntry>>
  resumedApprovalBatchKey: string | null
}

function createSidebarRuntimeStore(initialContext: SidebarRuntimeState['resolvedContext']) {
  return createStore<SidebarRuntimeState>()(() => ({
    activeConversationId: null,
    resolvedContext: initialContext,
    toolTimings: {},
    resumedApprovalBatchKey: null,
  }))
}

export function AiAssistantSidebar({
  sessionManager = defaultSessionManager,
  contextStore = aiPageContextStore,
}: AiAssistantSidebarProps) {
  const queryClient = useQueryClient()
  const pathname = useLocation({ select: (location) => location.pathname })
  const session = useStore(sessionManager.store, (state) => state.session)
  const localSessionVersion = useStore(sessionManager.store, (state) => state.sessionVersion)
  const permissions = session?.permissions
  const tenantId = session?.tenant?.tenant_id ?? null
  const workspaceKey = `${tenantId ?? 'none'}:${String(session?.session_version ?? 0)}`

  const sidebarOpen = useStore(contextStore, (state) => state.sidebarOpen)
  const registeredPageContext = useStore(contextStore, (state) => state.pageContext)
  const sessionResetNotice = useStore(contextStore, (state) => state.sessionResetNotice)

  const canUseAi = hasPermission(permissions, AI_PERMISSIONS.assistantUse)

  const resolvedContext = useMemo(() => {
    if (registeredPageContext !== null) {
      return registeredPageContext
    }
    return {
      routeName: resolveAiContextRouteFromPathname(pathname),
      selected: null,
      filter: {},
    }
  }, [pathname, registeredPageContext])

  const [runtimeStore] = useState(() => createSidebarRuntimeStore(resolvedContext))
  const activeConversationId = useStore(runtimeStore, (state) => state.activeConversationId)
  const toolTimings = useStore(runtimeStore, (state) => state.toolTimings)

  const [inputText, setInputText] = useState('')
  const [historyOpen, setHistoryOpen] = useState(false)
  const [loadingConversationId, setLoadingConversationId] = useState<string | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<{ id: string; title: string } | null>(null)
  const [chatError, setChatError] = useState<string | null>(null)
  const [isCreatingConv, setIsCreatingConv] = useState(false)
  const [isCancellingBatch, setIsCancellingBatch] = useState(false)
  const [cardsState, dispatchCards] = useReducer(confirmationCardsReducer, {})
  const cardsStateRef = useRef(cardsState)

  const lastStreamErrorFromDataRef = useRef<string | null>(null)
  const sessionVersionRef = useRef(localSessionVersion)
  const lastWorkspaceKeyRef = useRef(workspaceKey)
  const autoRespondedVoidRef = useRef<Set<string>>(new Set())

  useEffect(() => {
    cardsStateRef.current = cardsState
  }, [cardsState])

  useEffect(() => {
    runtimeStore.setState({ resolvedContext })
  }, [resolvedContext, runtimeStore])

  useEffect(() => {
    sessionVersionRef.current = localSessionVersion
  }, [localSessionVersion])

  const createConvMutation = useCreateAiConversation()
  const deleteConvMutation = useDeleteAiConversation()

  const conversationsQuery = useAiConversationsListQuery({ page: 1, page_size: 20 }, sessionManager, {
    enabled: canUseAi && sidebarOpen,
  })

  const refreshConversationList = useCallback(() => {
    void queryClient.invalidateQueries({
      queryKey: getTenantScopedAiConversationsQueryKey(tenantId),
    })
  }, [queryClient, tenantId])

  const transport = useMemo(
    () =>
      new DefaultChatTransport<AdminAiUIMessage>({
        api: '/api/v1/tenant/ai/conversations/pending/chat',
        fetch: sessionManager.apiStreamFetch,
        prepareSendMessagesRequest: ({ messages, trigger }) => {
          const snapshot = runtimeStore.getState()
          const convId = snapshot.activeConversationId
          if (!convId) {
            throw new Error('AI 会话尚未初始化')
          }
          const latest = messages.at(-1)
          const isResume = latest?.role === 'assistant'
          return {
            api: getStreamAiChatUrl(convId),
            body: {
              id: convId,
              messages: latest ? [latest] : [],
              trigger: isResume ? 'resume-approval' : trigger,
              context: toAiChatContextPayload(snapshot.resolvedContext),
            },
          }
        },
      }),
    [runtimeStore, sessionManager],
  )

  const { messages, status, sendMessage, stop, setMessages, addToolApprovalResponse, clearError } =
    useChat<AdminAiUIMessage>({
      id: `ai-assistant:${workspaceKey}`,
      transport,
      sendAutomaticallyWhen: ({ messages: currentMessages }) => {
        if (!lastAssistantMessageIsCompleteWithApprovalResponses({ messages: currentMessages })) {
          return false
        }
        const lastMsg = currentMessages.at(-1)
        if (!lastMsg) {
          return false
        }
        const respondedIds = lastMsg.parts
          .filter((part) => isToolUIPart(part) && part.state === 'approval-responded')
          .map((part) => (isToolUIPart(part) ? part.toolCallId : ''))
          .filter(Boolean)
          .sort()
        const batchKey = `${lastMsg.id}:${respondedIds.join(',')}`
        if (runtimeStore.getState().resumedApprovalBatchKey === batchKey) {
          return false
        }
        runtimeStore.setState({ resumedApprovalBatchKey: batchKey })
        return true
      },
      onData: (dataPart) => {
        if (dataPart.type === 'data-ai-confirmation') {
          dispatchCards({ type: 'UPSERT_FROM_SERVER', payload: dataPart.data })
        } else if (dataPart.type === 'data-ai-error') {
          const errPayload = dataPart.data
          lastStreamErrorFromDataRef.current = errPayload.message
          setChatError(errPayload.message)
          if (errPayload.code === ErrorCode.ANNOUNCEMENT_ACK_REQUIRED) {
            void sessionManager.apiRuntime.onAnnouncementAckRequired?.(
              new ApiError(403, {
                code: errPayload.code,
                message: errPayload.message,
                detail: errPayload.detail ?? null,
              }),
              sessionManager.store.getState().sessionVersion,
            )
          }
        }
      },
      onFinish: () => {
        refreshConversationList()
      },
      onError: (err) => {
        if (isStaleSessionResponseError(err)) {
          return
        }
        if (lastStreamErrorFromDataRef.current !== null) {
          const msg = lastStreamErrorFromDataRef.current
          lastStreamErrorFromDataRef.current = null
          setChatError(msg)
          return
        }
        setChatError(formatAiErrorMessage(err, 'AI 对话请求失败，请稍后重试'))
      },
    })

  const stopRef = useRef(stop)
  const setMessagesRef = useRef(setMessages)
  useEffect(() => {
    stopRef.current = stop
    setMessagesRef.current = setMessages
  }, [setMessages, stop])

  // 接入统一会话切换/清理钩子：切换租户或登出时同一同步步立即中止流、置所有卡片「已失效」并清空语境
  useEffect(() => {
    return sessionManager.subscribeSessionReset(() => {
      void stopRef.current()
      const hadPending = Object.keys(cardsStateRef.current).length > 0
      dispatchCards({ type: 'INVALIDATE_ALL_FOR_SESSION_CHANGE' })
      contextStore.getState().resetForSessionChange(hadPending ? '已切换工作区，原会话待确认操作已全部失效' : null)
    })
  }, [contextStore, sessionManager])

  // 当真正切换到新的工作区实例（租户或服务端会话版本变更）时，彻底清空旧租户消息、会话与卡片状态
  useEffect(() => {
    if (lastWorkspaceKeyRef.current === workspaceKey) {
      return
    }
    lastWorkspaceKeyRef.current = workspaceKey
    void stopRef.current()
    runtimeStore.setState({ activeConversationId: null, toolTimings: {}, resumedApprovalBatchKey: null })
    setMessagesRef.current([])
    dispatchCards({ type: 'CLEAR_ALL' })
    autoRespondedVoidRef.current.clear()
    setChatError(null)
    setInputText('')
    setHistoryOpen(false)
    setDeleteTarget(null)
  }, [runtimeStore, workspaceKey])

  // 记录只读工具调用开始与结束耗时（供 ThoughtChain 展示）
  useEffect(() => {
    const prev = runtimeStore.getState().toolTimings
    const now = Date.now()
    let next: Record<string, ToolTimingEntry> | null = null
    for (const msg of messages) {
      if (msg.role !== 'assistant') {
        continue
      }
      for (const part of msg.parts) {
        if (!isToolUIPart(part)) {
          continue
        }
        const currentMap: Readonly<Record<string, ToolTimingEntry>> = next ?? prev
        const entry = currentMap[part.toolCallId]
        const finished =
          part.state === 'output-available' || part.state === 'output-error' || part.state === 'output-denied'
        if (!entry) {
          next = { ...(next ?? prev), [part.toolCallId]: { startedAt: now, elapsedMs: finished ? 0 : null } }
        } else if (entry.elapsedMs === null && finished) {
          next = {
            ...(next ?? prev),
            [part.toolCallId]: { ...entry, elapsedMs: Math.max(1, now - entry.startedAt) },
          }
        }
      }
    }
    if (next !== null) {
      runtimeStore.setState({ toolTimings: next })
    }
  }, [messages, runtimeStore])

  // 服务端下发即 void 的确认凭证卡：待流结束后自动以 approved=false 回答审批，防止同批次卡死
  useEffect(() => {
    if (status === 'streaming' || status === 'submitted') {
      return
    }
    for (const card of Object.values(cardsState)) {
      if (
        card.uiStatus === 'invalid' &&
        !card.approvalResponded &&
        card.voidReason !== 'session_changed' &&
        !autoRespondedVoidRef.current.has(card.payload.tool_call_id)
      ) {
        const hasPendingApprovalPart = messages.some((msg) =>
          msg.parts.some(
            (part) =>
              isToolUIPart(part) &&
              part.state === 'approval-requested' &&
              part.approval.id === card.payload.tool_call_id,
          ),
        )
        if (hasPendingApprovalPart) {
          autoRespondedVoidRef.current.add(card.payload.tool_call_id)
          dispatchCards({ type: 'MARK_APPROVAL_RESPONDED', confirmationId: card.payload.confirmation_id })
          void addToolApprovalResponse({
            id: card.payload.tool_call_id,
            approved: false,
            reason: card.voidReason ?? 'state_invalid',
          })
        }
      }
    }
  }, [addToolApprovalResponse, cardsState, messages, status])

  const isStreaming = status === 'streaming' || status === 'submitted'
  const hasPendingConfirmations = useMemo(() => hasBlockingPendingConfirmations(cardsState), [cardsState])
  const hasStalledBatch = useMemo(() => hasStalledDecidedBatch(cardsState), [cardsState])

  const handleCreateNewConversation = async (): Promise<string | null> => {
    if (isStreaming) {
      void stop()
    }
    setChatError(null)
    contextStore.getState().setSessionResetNotice(null)
    setIsCreatingConv(true)
    try {
      const resp = await createConvMutation.mutateAsync()
      if (resp.status === 201) {
        const nextId = resp.data.conversation_id
        runtimeStore.setState({ activeConversationId: nextId, toolTimings: {}, resumedApprovalBatchKey: null })
        setMessages([])
        dispatchCards({ type: 'CLEAR_ALL' })
        autoRespondedVoidRef.current.clear()
        setHistoryOpen(false)
        clearError()
        refreshConversationList()
        return nextId
      }
      return null
    } catch (err) {
      if (!isStaleSessionResponseError(err)) {
        setChatError(formatAiErrorMessage(err, '创建 AI 会话失败，请稍后重试'))
      }
      return null
    } finally {
      setIsCreatingConv(false)
    }
  }

  const handleSelectConversation = async (conversationId: string) => {
    if (isStreaming) {
      void stop()
    }
    setChatError(null)
    contextStore.getState().setSessionResetNotice(null)
    setLoadingConversationId(conversationId)
    try {
      const resp = await getAiConversation(conversationId)
      if (resp.status === 200) {
        runtimeStore.setState({
          activeConversationId: resp.data.conversation_id,
          toolTimings: {},
          resumedApprovalBatchKey: null,
        })
        const hydrated = normalizeHydratedMessages(resp.data.messages ?? [], resp.data.pending_confirmations ?? [])
        setMessages(hydrated)
        dispatchCards({ type: 'HYDRATE_ALL', payloads: resp.data.pending_confirmations ?? [] })
        autoRespondedVoidRef.current.clear()
        setHistoryOpen(false)
        clearError()
      }
    } catch (err) {
      if (!isStaleSessionResponseError(err)) {
        setChatError(formatAiErrorMessage(err, '加载历史会话失败，请稍后重试'))
      }
    } finally {
      setLoadingConversationId(null)
    }
  }

  const handleConfirmDeleteConversation = async () => {
    if (!deleteTarget) {
      return
    }
    const targetId = deleteTarget.id
    setChatError(null)
    try {
      await deleteConvMutation.mutateAsync({ conversationId: targetId })
      if (runtimeStore.getState().activeConversationId === targetId) {
        runtimeStore.setState({ activeConversationId: null, toolTimings: {}, resumedApprovalBatchKey: null })
        setMessages([])
        dispatchCards({ type: 'CLEAR_ALL' })
        autoRespondedVoidRef.current.clear()
      }
      setDeleteTarget(null)
      refreshConversationList()
    } catch (err) {
      if (!isStaleSessionResponseError(err)) {
        setChatError(formatAiErrorMessage(err, '删除会话失败，请稍后重试'))
      }
      setDeleteTarget(null)
    }
  }

  const handleSend = async () => {
    const trimmed = inputText.trim()
    if (!trimmed || isStreaming || hasPendingConfirmations || hasStalledBatch) {
      return
    }
    setChatError(null)
    lastStreamErrorFromDataRef.current = null
    contextStore.getState().setSessionResetNotice(null)

    let convId = runtimeStore.getState().activeConversationId
    if (!convId) {
      convId = await handleCreateNewConversation()
      if (!convId) {
        return
      }
    }
    setInputText('')
    try {
      await sendMessage({ text: trimmed })
    } catch (err) {
      if (!isStaleSessionResponseError(err)) {
        setChatError(formatAiErrorMessage(err, '发送消息失败，请稍后重试'))
      }
    }
  }

  const handleConfirmationDecision = (card: ManagedConfirmationCard, decision: 'approve' | 'reject') => {
    const startEpoch = sessionVersionRef.current
    void executeConfirmationDecisionFlow({
      card,
      decision,
      saveDecision: async (confirmationId, nextDecision) => {
        const resp = await saveAiConfirmationDecision(confirmationId, { decision: nextDecision })
        if (resp.status !== 200) {
          throw new Error('保存确认决定失败')
        }
        return resp.data
      },
      addToolApprovalResponse: async (response) => {
        await addToolApprovalResponse(response)
      },
      dispatch: dispatchCards,
      isStaleSession: () => sessionVersionRef.current !== startEpoch,
    })
  }

  const handleLocalExpire = (confirmationId: string) => {
    dispatchCards({ type: 'MARK_LOCAL_EXPIRED', confirmationId })
  }

  const handleResumeStalledBatch = async () => {
    if (isStreaming || isCancellingBatch || !hasStalledBatch) {
      return
    }
    setChatError(null)
    lastStreamErrorFromDataRef.current = null
    try {
      await sendMessage()
    } catch (err) {
      if (!isStaleSessionResponseError(err)) {
        setChatError(formatAiErrorMessage(err, '继续执行确认批次失败，请稍后重试'))
      }
    }
  }

  const handleCancelStalledBatch = async () => {
    if (isStreaming || isCancellingBatch) {
      return
    }
    const targetOpenCard = Object.values(cardsState).find(
      (card) => card.payload.state === AiConfirmationState.open && card.payload.outcome == null,
    )
    if (!targetOpenCard) {
      return
    }
    setChatError(null)
    setIsCancellingBatch(true)
    try {
      const resp = await saveAiConfirmationDecision(targetOpenCard.payload.confirmation_id, {
        decision: 'cancel_batch',
      })
      if (resp.status === 200) {
        dispatchCards({ type: 'INVALIDATE_ALL_WITH_REASON', voidReason: 'user_cancelled_batch' })
        refreshConversationList()
      }
    } catch (err) {
      if (isStaleSessionResponseError(err)) {
        return
      }
      if (err instanceof ApiError && err.code === ErrorCode.AI_CONFIRMATION_INVALID) {
        const reason = typeof err.detail?.reason === 'string' ? err.detail.reason : 'state_invalid'
        dispatchCards({ type: 'INVALIDATE_ALL_WITH_REASON', voidReason: reason })
        refreshConversationList()
        return
      }
      setChatError(formatAiErrorMessage(err, '放弃待确认批次失败，请稍后重试'))
    } finally {
      setIsCancellingBatch(false)
    }
  }

  // 构建按 tool_call_id 索引的确认卡片，便于与助手消息部件一一对应并避免重复渲染
  const cardByToolCallId = useMemo(() => {
    const map = new Map<string, ManagedConfirmationCard>()
    for (const card of Object.values(cardsState)) {
      map.set(card.payload.tool_call_id, card)
    }
    return map
  }, [cardsState])

  if (!canUseAi || !sidebarOpen) {
    return null
  }

  const routeLabel = AI_CONTEXT_ROUTE_LABELS[resolvedContext.routeName]
  const selectedCount = resolvedContext.selected?.ids?.length ?? 0
  const conversations = conversationsQuery.data?.status === 200 ? conversationsQuery.data.data.items : []

  const renderedCardIds = new Set<string>()

  return (
    <>
      {/* <1280px 抽屉模式遮罩 */}
      <div
        aria-hidden="true"
        data-testid="ai-sidebar-backdrop"
        onClick={() => {
          contextStore.getState().setSidebarOpen(false)
        }}
        className="fixed inset-0 z-30 bg-backdrop xl:hidden"
      />

      <aside
        aria-label="全局 AI 助手"
        data-testid="ai-assistant-sidebar"
        className="fixed top-[52px] right-0 bottom-0 z-40 flex w-[328px] max-w-[92vw] shrink-0 flex-col border-l border-separator bg-surface shadow-overlay xl:sticky xl:top-[52px] xl:z-auto xl:h-[calc(100dvh-52px)] xl:max-w-none xl:shadow-none"
      >
        {/* 顶栏标题与会话操作 */}
        <div className="flex h-11 shrink-0 items-center justify-between gap-2 border-b border-separator px-3">
          <div className="flex min-w-0 items-center gap-1.5">
            <Sparkles className="size-4 shrink-0 text-accent" aria-hidden="true" />
            <h2 className="truncate text-sm font-semibold text-foreground">AI 助手</h2>
          </div>

          <div className="flex shrink-0 items-center gap-1">
            <Button
              type="button"
              isIconOnly
              size="sm"
              variant="ghost"
              aria-label="新建会话"
              data-testid="ai-new-conversation-btn"
              isPending={isCreatingConv}
              onPress={() => {
                void handleCreateNewConversation()
              }}
            >
              <MessageSquarePlus className="size-4" aria-hidden="true" />
            </Button>
            <Button
              type="button"
              isIconOnly
              size="sm"
              variant={historyOpen ? 'secondary' : 'ghost'}
              aria-label="历史会话"
              aria-expanded={historyOpen}
              data-testid="ai-history-toggle-btn"
              onPress={() => {
                setHistoryOpen((prev) => !prev)
              }}
            >
              <History className="size-4" aria-hidden="true" />
            </Button>
            <Button
              type="button"
              isIconOnly
              size="sm"
              variant="ghost"
              aria-label="关闭 AI 助手"
              data-testid="ai-sidebar-close-btn"
              onPress={() => {
                contextStore.getState().setSidebarOpen(false)
              }}
            >
              <X className="size-4" aria-hidden="true" />
            </Button>
          </div>
        </div>

        {/* 顶部语境与脱敏提示条 */}
        <div
          data-testid="ai-context-bar"
          className="flex shrink-0 flex-col gap-1 border-b border-separator bg-surface-secondary px-3 py-2 text-xs"
        >
          <div className="flex items-center justify-between gap-2">
            <span className="truncate font-medium text-foreground">当前页面：{routeLabel}</span>
            {selectedCount > 0 ? (
              <span data-testid="ai-context-selected-count" className="shrink-0 text-muted tabular-nums">
                已选 {formatNumber(selectedCount)} 项
              </span>
            ) : null}
          </div>
          <div className="flex items-center gap-1 text-muted">
            <ShieldCheck className="size-3.5 shrink-0 text-accent" aria-hidden="true" />
            <span>已按可外发字段清单自动脱敏</span>
          </div>
        </div>

        {/* 历史会话列表抽屉区 */}
        {historyOpen ? (
          <div
            data-testid="ai-history-panel"
            className="flex max-h-64 shrink-0 flex-col gap-1 overflow-y-auto overscroll-contain border-b border-separator bg-surface-secondary p-2"
          >
            <div className="flex items-center justify-between px-1 py-0.5 text-xs font-medium text-muted">
              <span>本人历史会话</span>
              <span className="tabular-nums">{formatNumber(conversations.length)} 条</span>
            </div>
            {conversationsQuery.isPending ? (
              <div className="flex items-center justify-center gap-2 py-4 text-xs text-muted">
                <Spinner size="sm" />
                <span>正在加载会话…</span>
              </div>
            ) : conversations.length === 0 ? (
              <p className="px-2 py-3 text-center text-xs text-muted">暂无历史会话</p>
            ) : (
              conversations.map((item) => {
                const isActive = item.conversation_id === activeConversationId
                const displayTitle = item.title?.trim() || '新对话'
                return (
                  <div
                    key={item.conversation_id}
                    className={`flex items-center justify-between gap-1 rounded-md px-2 py-1.5 text-xs transition-colors motion-reduce:transition-none ${
                      isActive ? 'bg-accent-soft text-accent-soft-foreground' : 'text-foreground hover:bg-surface'
                    }`}
                  >
                    <button
                      type="button"
                      disabled={loadingConversationId === item.conversation_id}
                      onClick={() => {
                        void handleSelectConversation(item.conversation_id)
                      }}
                      className="flex min-w-0 flex-1 flex-col items-start rounded-sm text-left focus-visible:outline-2 focus-visible:outline-accent"
                    >
                      <span className="w-full truncate font-medium">{displayTitle}</span>
                      <span className="text-[11px] text-muted tabular-nums">
                        {formatDateTimeMinute(item.last_message_at ?? item.created_at)}
                        {item.has_pending_confirmation ? ' · 待确认' : ''}
                      </span>
                    </button>
                    <Button
                      type="button"
                      isIconOnly
                      size="sm"
                      variant="ghost"
                      aria-label={`删除会话：${displayTitle}`}
                      data-testid={`ai-delete-conv-${item.conversation_id}`}
                      onPress={() => {
                        setDeleteTarget({ id: item.conversation_id, title: displayTitle })
                      }}
                    >
                      <Trash2 className="size-3.5 text-muted" aria-hidden="true" />
                    </Button>
                  </div>
                )
              })
            )}
          </div>
        ) : null}

        {/* 消息与确认卡主滚动区 */}
        <div
          data-testid="ai-messages-container"
          className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto overscroll-contain p-3"
        >
          {sessionResetNotice !== null ? (
            <Alert status="warning" role="status" data-testid="ai-session-reset-notice">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title className="text-xs">{sessionResetNotice}</Alert.Title>
              </Alert.Content>
              <CloseButton
                aria-label="关闭工作区切换提示"
                onPress={() => {
                  contextStore.getState().setSessionResetNotice(null)
                }}
              />
            </Alert>
          ) : null}

          {chatError !== null ? (
            <Alert status="danger" role="alert" data-testid="ai-chat-error">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title className="text-xs">{chatError}</Alert.Title>
              </Alert.Content>
              <CloseButton
                aria-label="关闭 AI 错误提示"
                onPress={() => {
                  setChatError(null)
                  clearError()
                }}
              />
            </Alert>
          ) : null}

          {messages.length === 0 && Object.keys(cardsState).length === 0 ? (
            <div className="my-auto flex flex-col items-center gap-2 px-3 py-6 text-center">
              <span
                aria-hidden="true"
                className="flex size-10 items-center justify-center rounded-lg border border-separator bg-surface-secondary text-accent"
              >
                <Sparkles className="size-5" />
              </span>
              <p className="text-sm font-medium text-foreground">您好，我是数据分析后台 AI 助手</p>
              <p className="text-xs leading-relaxed text-muted">
                可在当前权限范围内协助查询员工、查阅公告草稿，或经您逐一确认后更新公告草稿。
              </p>
            </div>
          ) : (
            messages.map((msg, msgIndex) => {
              const isLastMessage = msgIndex === messages.length - 1
              if (msg.role === 'user') {
                const text = msg.parts
                  .filter((p): p is Extract<AdminAiUIMessage['parts'][number], { type: 'text' }> => p.type === 'text')
                  .map((p) => p.text)
                  .join('')
                return (
                  <div key={msg.id} className="flex justify-end">
                    <div
                      data-testid="ai-user-bubble"
                      className="max-w-[88%] rounded-lg border border-ai-user-border bg-ai-user px-3 py-2 text-xs leading-relaxed whitespace-pre-wrap text-foreground"
                    >
                      {text}
                    </div>
                  </div>
                )
              }

              // 收集本条助手消息的只读工具步骤、确认卡片与 Markdown 文本
              const thoughtSteps: ThoughtStepItem[] = []
              const messageCards: ManagedConfirmationCard[] = []
              const textSegments: string[] = []

              for (const part of msg.parts) {
                if (part.type === 'text' && part.text) {
                  textSegments.push(part.text)
                  continue
                }
                if (part.type === 'data-ai-confirmation') {
                  const managed = cardsState[part.data.confirmation_id]
                  if (managed && !renderedCardIds.has(managed.payload.confirmation_id)) {
                    renderedCardIds.add(managed.payload.confirmation_id)
                    messageCards.push(managed)
                  }
                  continue
                }
                if (isToolUIPart(part)) {
                  const matchedCard = cardByToolCallId.get(part.toolCallId)
                  if (matchedCard) {
                    if (!renderedCardIds.has(matchedCard.payload.confirmation_id)) {
                      renderedCardIds.add(matchedCard.payload.confirmation_id)
                      messageCards.push(matchedCard)
                    }
                    continue
                  }
                  const toolName = extractToolName(part)
                  const timing = toolTimings[part.toolCallId]
                  const stepStatus =
                    part.state === 'output-available'
                      ? 'completed'
                      : part.state === 'output-error'
                        ? 'error'
                        : part.state === 'output-denied'
                          ? 'denied'
                          : 'running'
                  thoughtSteps.push({
                    toolCallId: part.toolCallId,
                    toolName,
                    status: stepStatus,
                    elapsedMs: timing?.elapsedMs ?? null,
                    output: part.state === 'output-available' ? part.output : undefined,
                    errorText: part.state === 'output-error' ? part.errorText : undefined,
                  })
                }
              }

              const joinedText = textSegments.join('\n')
              const streamingThisMsg = isStreaming && isLastMessage

              return (
                <div key={msg.id} data-testid="ai-assistant-message" className="flex flex-col gap-2">
                  {thoughtSteps.length > 0 ? <AiThoughtChain steps={thoughtSteps} /> : null}
                  {joinedText ? (
                    <div className="rounded-lg border border-separator bg-surface px-3 py-2">
                      <AiMarkdown isStreaming={streamingThisMsg}>{joinedText}</AiMarkdown>
                    </div>
                  ) : null}
                  {messageCards.map((card) => (
                    <AiConfirmationCard
                      key={card.payload.confirmation_id}
                      card={card}
                      onApprove={(target) => {
                        handleConfirmationDecision(target, 'approve')
                      }}
                      onReject={(target) => {
                        handleConfirmationDecision(target, 'reject')
                      }}
                      onLocalExpire={handleLocalExpire}
                    />
                  ))}
                </div>
              )
            })
          )}

          {/* 兜底渲染来自 getAiConversation 恢复但尚未关联到消息部件的确认凭证卡片 */}
          {Object.values(cardsState)
            .filter((card) => !renderedCardIds.has(card.payload.confirmation_id))
            .map((card) => (
              <AiConfirmationCard
                key={card.payload.confirmation_id}
                card={card}
                onApprove={(target) => {
                  handleConfirmationDecision(target, 'approve')
                }}
                onReject={(target) => {
                  handleConfirmationDecision(target, 'reject')
                }}
                onLocalExpire={handleLocalExpire}
              />
            ))}

          {!isStreaming && hasStalledBatch ? (
            <div
              data-testid="ai-stalled-batch-recovery"
              role="region"
              aria-label="中断确认批次恢复操作"
              className="flex flex-col gap-2 rounded-lg border border-warning-border bg-warning-soft px-3 py-2.5 text-xs text-warning-soft-foreground"
            >
              <p className="leading-5">
                检测到上一次确认批次的选择已保存，但恢复流中断尚未完成。您可以继续完成该批次，或主动放弃本批次后继续提问。
              </p>
              <div className="flex flex-wrap items-center justify-end gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  data-testid="ai-cancel-stalled-batch-btn"
                  isDisabled={isCancellingBatch}
                  isPending={isCancellingBatch}
                  onPress={() => {
                    void handleCancelStalledBatch()
                  }}
                >
                  放弃本批次
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="primary"
                  data-testid="ai-resume-stalled-batch-btn"
                  isDisabled={isCancellingBatch}
                  onPress={() => {
                    void handleResumeStalledBatch()
                  }}
                >
                  继续完成
                </Button>
              </div>
            </div>
          ) : null}

          {isStreaming ? (
            <div className="flex items-center gap-2 text-xs text-muted">
              <Spinner size="sm" />
              <span>AI 正在生成回复…</span>
            </div>
          ) : null}
        </div>

        {/* 底部 Sender 复合输入框 */}
        <AiSender
          value={inputText}
          onChange={setInputText}
          onSubmit={() => {
            void handleSend()
          }}
          onStop={() => {
            void stop()
          }}
          isStreaming={isStreaming}
          disabledReason={
            hasPendingConfirmations ? '请先处理待确认操作' : hasStalledBatch ? '请先继续或放弃已保存的确认批次' : null
          }
        />
      </aside>

      {/* 删除会话二次确认弹窗 */}
      <AlertDialog.Backdrop
        isOpen={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open && !deleteConvMutation.isPending) {
            setDeleteTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px] rounded-lg">
            <AlertDialog.Header>
              <AlertDialog.Heading>确认删除 AI 会话</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body>
              <p className="text-sm text-foreground">确定删除会话「{deleteTarget?.title ?? ''}」吗？</p>
              <p className="mt-2 text-xs text-muted">删除后正文立即清除、保留计量与工具审计，且无法恢复。</p>
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                isDisabled={deleteConvMutation.isPending}
                onPress={() => {
                  setDeleteTarget(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="danger"
                data-testid="ai-delete-conv-confirm-btn"
                isPending={deleteConvMutation.isPending}
                onPress={() => {
                  void handleConfirmDeleteConversation()
                }}
              >
                确认删除
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </>
  )
}
