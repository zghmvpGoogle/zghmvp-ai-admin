import { useChat } from '@ai-sdk/react'
import { Button, TextArea } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import {
  DiagnosticErrorCode,
  type AnalysisAnswerDataScopeKind,
  type AnalysisContextSummary,
  type AnalysisPlanOutline,
  type CalculationEvidenceRef,
  type DatasetModelAccessLevel,
  type ProposalBase,
} from '@/api/generated/model'
import { Crosshair, ShieldCheck } from 'lucide-react'
import { CalculationEvidenceDetail } from '@/features/canvas/CalculationEvidenceDetail'
import { contentOf } from '@/features/canvas/drafts'
import { createWorkspace, type Draft } from '@/features/canvas/model'
import {
  captureBase,
  captureSourceVersions,
  getProposalStaleReason,
  type FactCitationSummary,
  type FieldBindingSummary,
  type ProposalEditor,
} from '@/features/canvas/proposal'
import {
  dataScopeKindLabel,
  excelSourceColumns,
  hasConfirmedDepartmentDimension,
  hasPureFileSources,
  isClarificationCandidateQuestion,
  isDepartmentProposalQuestion,
  isFieldProposalQuestion,
  isNaturalLanguageProposalQuestion,
  isReadOnlyAnalysisQuestion,
  modelAccessLevelLabel,
  type AssistantContext,
} from '@/features/canvas/assistant'
import { useAnalysisAnswers } from '@/features/ai/analysis-answers'
import { AnalysisGuide } from './AnalysisGuide'
import { AnalysisPlanOutlineCard, type PendingPlanState } from './AnalysisPlanOutlineCard'
import { ProposalCard, type NodeTarget, type Ticket } from './ProposalCard'
import { DeleteConversationButton } from './AnalysisHistoryCleanup'
import { DefaultChatTransport, validateUIMessages } from 'ai'
import { useEffect, useMemo, useRef, useState } from 'react'
import { useStore } from 'zustand'
import {
  cancelAnalysisPlan,
  createAnalysisConversation,
  getAnalysisConversation,
  getListAnalysisConversationsQueryKey,
  getStreamAnalysisChatUrl,
  useListAnalysisConversations,
} from '@/api/generated/react-query/ai/ai'
import { ProSelect } from '@/components/common/ProSelect'
import { ApiError } from '@/lib/api-client'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import type { SessionManager } from '@/lib/session-manager'
import { analysisBinding } from '@/features/ai/analysis-context'
import { AiMarkdown } from './AiMarkdown'
import { AiSender } from './AiSender'

export type AnalysisWorkMode = 'manual' | 'collaborative'

interface Props {
  sessionManager: SessionManager
  tenant: string
  embedded?: boolean
  workMode?: AnalysisWorkMode
  onChangeWorkMode?: (mode: AnalysisWorkMode) => void
  onSwitchToAutonomous?: () => void
}

interface SlashCommandItem {
  readonly command: string
  readonly label: string
  readonly prompt: string
}

interface ClarificationState {
  status: 'clarification_needed'
  reason_code: string
  missing_items: string[]
  clarification_questions: string[]
  available_dimensions: FieldBindingSummary[]
  available_measures: FieldBindingSummary[]
}

interface AnswerMetadata {
  accessLevel?: DatasetModelAccessLevel | null
  dataScopeKind?: AnalysisAnswerDataScopeKind | null
  sampleLimitation?: string | null
  calculationEvidence?: CalculationEvidenceRef | null
  nodeId?: string | null
  nodeSource?: 'selected' | 'suggested_start'
  nodeLabel?: string | null
  citations: FactCitationSummary[]
}

const EMPTY_WORKSPACE = createWorkspace()

const PROPOSAL_PATTERNS = [
  /^(?:起草|生成|写)?sql(?:按(?:部门|维度))?(?:统计(?:人数|数量|记录数)|计数)?$/i,
  /^(?:起草|生成|写)?sql(?:计算|求)平均值$/i,
  /^(?:起草|生成|写)?python(?:将度量乘以[二2]|翻倍)?$/i,
  /^(?:起草|生成|写)?python(?:计算|求)平均值$/i,
  /^(?:起草|生成|写)?公式(?:将度量乘以[二2]|翻倍)?$/,
  /^(?:起草|生成|写)?公式将空值填[零0]$/,
  /^(?:起草|生成|写)?公式计算文本长度$/,
  /^(?:起草|生成|写)?公式提取年份$/,
  /^按部门(?:分组)?(?:统计|汇总)(?:人数|数量|记录数)$/,
  /^按部门(?:分组)?(?:统计|汇总)(?:人数|数量|记录数),?(?:并|再|然后|并用)?(?:画|绘制|生成|做)?(?:一张|个)?柱状图(?:展示)?$/,
  /^(?:把(?:当前|选中)(?:的)?图表)?(?:改为|换成|改成)折线图$/,
  /^从(?:当前|选中)节点(?:的输出)?(?:新建|添加|增加)?(?:一个)?分支(?:添加|接)?输出(?:节点)?$/,
  /^删除选中节点$/,
  /^按(?:第一个)?汇总(?:值|指标)(?:从高到低|从大到小|降序)(?:排列|排序)?$/,
  /^(?:在(?:当前|选中)节点后)?(?:添加|增加|接)(?:一个)?输出节点$/,
  /^关联已选数据集$/,
  /^追加合并已选数据集$/,
  /^查维后按部门统计人数$/,
]

export function isProposalQuestion(question: string): boolean {
  const normalized = question
    .normalize('NFKC')
    .replace(/\s+/g, '')
    .replace(/[?。!.！?？]+$/u, '')
    .replace(/^(?:请问|请帮我|帮我|请|能否|能不能|可以帮我),?/, '')
    .replace(/^(?:说明|解释|解读|查看|介绍|看看|分析|列出|描述|总结|看)(?:一下)?[:,]?/, '')
  return (
    PROPOSAL_PATTERNS.some((pattern) => pattern.test(normalized)) ||
    isFieldProposalQuestion(question) ||
    isNaturalLanguageProposalQuestion(question)
  )
}

function failureMessage(error: Error | undefined) {
  if (error instanceof ApiError) {
    const serverMessage = error.response.message.trim()
    if (error.response.code === 'PLAN_LIMIT_EXCEEDED') {
      return serverMessage || '本月平台 AI 配额已用尽，已停止新增调用并保留已有画布草稿与审计记录。'
    }
    if (error.status === 422)
      return (
        serverMessage ||
        '可询问画布结构、字段、节点类型、汇总结果，或直接用自然语言提出带筛选、去重、分组、排序与图表的业务问题。改图前请选择数据源或本地文件。'
      )
    if (error.status === 401) {
      return serverMessage || '当前会话已失效或权限状态已变更，请刷新会话或重新登录后继续。'
    }
    if (error.status === 403 || error.status === 404)
      return serverMessage || '无法访问这段对话，请检查画布、数据集权限或模型访问授权档位。'
    if (error.status === 429) return serverMessage || '已达到问答使用上限，请稍后再试或联系管理员。'
    if (error.status === 409) return serverMessage || '对话仍在处理中，请稍后再试。'
    if (serverMessage) return serverMessage
  }
  return '分析问答未完成，请稍后重试。若问题持续，请联系管理员检查模型配置。'
}

export default function AnalysisChatPanel({
  sessionManager,
  tenant,
  embedded = false,
  workMode,
  onChangeWorkMode,
  onSwitchToAutonomous,
}: Props) {
  const binding = useStore(analysisBinding)
  if (binding.tenant !== tenant) return null
  return (
    <Conversation
      key={binding.canvasId ?? 'blank'}
      {...binding}
      tenant={tenant}
      sessionManager={sessionManager}
      embedded={embedded}
      workMode={workMode}
      onChangeWorkMode={onChangeWorkMode}
      onSwitchToAutonomous={onSwitchToAutonomous}
    />
  )
}

const instructions = {
  sql: ['按维度统计数量', '计算平均值'],
  python: ['将度量乘以二', '计算平均值'],
  formula: ['将度量乘以二', '将空值填零', '计算文本长度', '提取年份'],
}

const CODE_EXPLAIN_QUESTIONS: Readonly<Record<keyof typeof instructions, string>> = {
  sql: '解释当前 SQL 代码',
  python: '解释当前 Python 代码',
  formula: '解释当前公式代码',
}

const CODE_FIX_QUESTIONS: Readonly<Record<keyof typeof instructions, string>> = {
  sql: '修复当前 SQL 报错代码',
  python: '修复当前 Python 报错代码',
  formula: '修复当前公式报错代码',
}

const DIAGNOSTIC_CODE_OPTIONS: Readonly<
  Record<keyof typeof instructions, ReadonlyArray<{ value: DiagnosticErrorCode; label: string }>>
> = {
  sql: [
    { value: DiagnosticErrorCode.sql_syntax_error, label: 'SQL 语法错误' },
    { value: DiagnosticErrorCode.sql_unknown_column, label: 'SQL 引用列不存在' },
    { value: DiagnosticErrorCode.sql_forbidden_statement, label: 'SQL 包含禁用语句' },
    { value: DiagnosticErrorCode.sql_person_reduction_required, label: '涉人 SQL 需按部门保护汇总' },
    { value: DiagnosticErrorCode.validation_failed, label: '画布结构或节点校验失败' },
  ],
  python: [
    { value: DiagnosticErrorCode.python_syntax_error, label: 'Python 语法或表达式错误' },
    { value: DiagnosticErrorCode.python_missing_compute, label: 'Python 缺少 compute 入口函数' },
    { value: DiagnosticErrorCode.python_missing_return, label: 'Python 缺少返回值' },
    { value: DiagnosticErrorCode.python_forbidden_import, label: 'Python 包含受限导入或调用' },
    { value: DiagnosticErrorCode.python_person_reduction_required, label: '涉人 Python 需按部门保护汇总' },
    { value: DiagnosticErrorCode.python_runtime_error, label: 'Python 运行期异常' },
  ],
  formula: [
    { value: DiagnosticErrorCode.formula_syntax_error, label: '公式语法错误' },
    { value: DiagnosticErrorCode.formula_unknown_column, label: '公式引用列不存在' },
    { value: DiagnosticErrorCode.formula_type_error, label: '公式参数或列类型不匹配' },
    { value: DiagnosticErrorCode.formula_division_by_zero, label: '公式存在除零风险' },
    { value: DiagnosticErrorCode.validation_failed, label: '节点配置校验失败' },
  ],
}

export interface AssistantProps extends Props {
  editor: ProposalEditor
}
interface Target extends NodeTarget {
  kind: keyof typeof instructions
  snapshot: () => Draft
  /** 当前代码节点是否已填写代码/表达式（控制「解释当前代码」与「修复报错代码」可用性） */
  hasExistingCode?: boolean
  /** 仅允许只读解释，不可起草或修复改图（例如只读成员或缺少 Python 作者权限） */
  readOnly?: boolean
  /** 从当前节点最新校验错误推导出的封闭诊断码 */
  defaultDiagnosticCode?: DiagnosticErrorCode
}
export function NodeAssistant({ target, ...props }: AssistantProps & { target: Target }) {
  return <Conversation {...props} canvasId={props.editor.store.getState().saved?.id} target={target} />
}

function parseClarificationData(raw: unknown): ClarificationState | undefined {
  if (!raw || typeof raw !== 'object') return undefined
  const obj = raw as Record<string, unknown>
  if (obj.status !== 'clarification_needed' || !Array.isArray(obj.clarification_questions)) return undefined
  return {
    status: 'clarification_needed',
    reason_code: typeof obj.reason_code === 'string' ? obj.reason_code : 'clarification_needed',
    missing_items: Array.isArray(obj.missing_items)
      ? obj.missing_items.filter((v): v is string => typeof v === 'string')
      : [],
    clarification_questions: obj.clarification_questions.filter((v): v is string => typeof v === 'string'),
    available_dimensions: Array.isArray(obj.available_dimensions)
      ? (obj.available_dimensions as FieldBindingSummary[])
      : [],
    available_measures: Array.isArray(obj.available_measures) ? (obj.available_measures as FieldBindingSummary[]) : [],
  }
}

function parsePlanOutlineData(raw: unknown): AnalysisPlanOutline | undefined {
  if (!raw || typeof raw !== 'object') return undefined
  const obj = raw as Record<string, unknown>
  if (
    typeof obj.plan_id !== 'string' ||
    typeof obj.turn_id !== 'string' ||
    typeof obj.expires_at !== 'string' ||
    !Array.isArray(obj.steps) ||
    !Array.isArray(obj.complexity_reasons)
  ) {
    return undefined
  }
  return obj as unknown as AnalysisPlanOutline
}

function parseAnalysisContextData(raw: unknown): AnalysisContextSummary | undefined {
  if (!raw || typeof raw !== 'object') return undefined
  const obj = raw as Record<string, unknown>
  if (typeof obj.turn_count !== 'number' || !Number.isFinite(obj.turn_count)) return undefined
  return {
    turn_count: Math.max(0, Math.floor(obj.turn_count)),
    inherited_from_previous: Boolean(obj.inherited_from_previous),
    active_summary: Array.isArray(obj.active_summary)
      ? obj.active_summary.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
      : [],
    pending_clarification_reason:
      typeof obj.pending_clarification_reason === 'string' ? obj.pending_clarification_reason : null,
    context_invalidated_reason:
      typeof obj.context_invalidated_reason === 'string' ? obj.context_invalidated_reason : null,
  }
}

const CONTEXT_INVALIDATED_LABELS: Record<string, string> = {
  revoked_field: '字段权限已变化，多轮上下文已失效',
  policy_changed: '权限策略已更新，多轮上下文已失效',
  source_version_changed: '数据版本已更新，多轮上下文已失效',
  baseline_drifted: '画布草稿或正式版本已变化，多轮上下文已失效',
  canvas_changed: '画布对象已切换，多轮上下文已失效',
}

function parseCalculationEvidenceRef(raw: unknown): CalculationEvidenceRef | null {
  if (!raw || typeof raw !== 'object') return null
  const obj = raw as Record<string, unknown>
  if (
    typeof obj.run_id !== 'string' ||
    typeof obj.node_id !== 'string' ||
    typeof obj.node_type !== 'string' ||
    typeof obj.plan_digest !== 'string'
  ) {
    return null
  }
  return obj as unknown as CalculationEvidenceRef
}

function Conversation({
  target,
  tenant,
  canvasId,
  evidence,
  context,
  editor,
  locateNode,
  currentPlanDigest,
  savedCanvasVersion,
  isDraftDirty,
  canvasNodeIds,
  onOpenModelAccessRecords,
  sessionManager,
  embedded = false,
  workMode,
  onChangeWorkMode,
  onSwitchToAutonomous,
}: Props & {
  canvasId?: string
  context?: AssistantContext
  evidence?: string | null
  editor?: ProposalEditor
  locateNode?: (nodeId: string) => void
  currentPlanDigest?: string | null
  savedCanvasVersion?: number | null
  isDraftDirty?: boolean
  canvasNodeIds?: ReadonlySet<string>
  onOpenModelAccessRecords?: (opts?: { conversationId?: string }) => void
  target?: Target
}) {
  const answers = useAnalysisAnswers(evidence)
  const client = useQueryClient()
  const [internalWorkMode, setInternalWorkMode] = useState<AnalysisWorkMode>('collaborative')
  const activeWorkMode: AnalysisWorkMode = target ? 'collaborative' : (workMode ?? internalWorkMode)
  const isManualMode = !target && activeWorkMode === 'manual'
  const workModeRef = useRef<AnalysisWorkMode>(activeWorkMode)
  const isCurrentlyManual = () => workModeRef.current === 'manual'
  const manualSelectedNodeAtSend = useRef<{ id: string; label?: string } | null>(null)
  useEffect(() => {
    workModeRef.current = activeWorkMode
  }, [activeWorkMode])
  const currentDraft = useStore(editor?.store ?? EMPTY_WORKSPACE, (s) => s.current)
  const hasNodes = currentDraft.plan.nodes.length > 0
  const pureFileSource = useMemo(
    () =>
      hasPureFileSources(currentDraft.plan) ? excelSourceColumns(currentDraft.plan, currentDraft.selected) : undefined,
    [currentDraft.plan, currentDraft.selected],
  )
  const [datasetId, setDatasetId] = useState('')
  const dataset =
    editor?.dataset ??
    (hasNodes
      ? undefined
      : editor?.datasets.length === 1
        ? editor.datasets[0]
        : editor?.datasets.find((d) => d.id === datasetId))
  const hasDepartmentDimension = hasConfirmedDepartmentDimension(dataset)
  const [ticket, setTicket] = useState<Ticket>()
  const [clarification, setClarification] = useState<ClarificationState>()
  const [pendingPlan, setPendingPlan] = useState<PendingPlanState>()
  const [analysisContext, setAnalysisContext] = useState<AnalysisContextSummary>()
  const [planBusy, setPlanBusy] = useState(false)
  const [answerMeta, setAnswerMeta] = useState<AnswerMetadata>()
  const sending = useRef<Ticket | undefined>(undefined)
  const received = useRef(false)
  const answered = useRef(false)
  const clarified = useRef(false)
  const planned = useRef(false)
  const lastQuestion = useRef('')
  const confirmingPlanId = useRef<string | undefined>(undefined)
  const [id, setId] = useState('')
  const [input, setInput] = useState('')
  const [diagnosticCode, setDiagnosticCode] = useState<DiagnosticErrorCode>(
    () =>
      target?.defaultDiagnosticCode ??
      (target ? DIAGNOSTIC_CODE_OPTIONS[target.kind][0]?.value : DiagnosticErrorCode.validation_failed) ??
      DiagnosticErrorCode.validation_failed,
  )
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
              work_mode: body.workMode === 'manual' ? 'manual' : 'collaborative',
              evidence: typeof body.evidence === 'string' ? body.evidence : null,
              proposal: body.proposal as unknown,
              ...(typeof body.confirmedPlanId === 'string' ? { confirmed_plan_id: body.confirmedPlanId } : {}),
            },
          }
        },
      }),
    [sessionManager],
  )
  const { messages, status, sendMessage, setMessages, stop, clearError, error } = useChat({
    transport,
    onData: (part) => {
      if (part.type === 'data-analysis-context') {
        const parsed = parseAnalysisContextData(part.data)
        if (parsed) {
          setAnalysisContext(parsed)
        }
        return
      }
      if (part.type === 'data-analysis-clarification') {
        const parsed = parseClarificationData(part.data)
        if (parsed) {
          clarified.current = true
          setClarification(parsed)
          setPendingPlan(undefined)
          setTicket(undefined)
        }
        return
      }
      if (part.type === 'data-analysis-plan-outline') {
        if (workModeRef.current === 'manual') return
        const parsed = parsePlanOutlineData(part.data)
        if (parsed && sending.current) {
          planned.current = true
          setPendingPlan({
            conversationId: sending.current.conversation,
            originalQuestion: lastQuestion.current,
            base: sending.current.base,
            outline: parsed,
            status: 'pending',
          })
          setClarification(undefined)
          setTicket(undefined)
        }
        return
      }
      if (
        part.type === 'data-analysis-proposal' &&
        workModeRef.current !== 'manual' &&
        part.data &&
        typeof part.data === 'object' &&
        'turn_id' in part.data &&
        part.data.turn_id === sending.current?.base.turn_id
      ) {
        received.current = true
        const confirmedId = confirmingPlanId.current
        if (confirmedId) {
          setPendingPlan((prev) =>
            prev && prev.outline.plan_id === confirmedId
              ? { ...prev, status: 'confirmed', conflictMessage: undefined }
              : prev,
          )
        }
        const data = part.data as Record<string, unknown>
        if (sending.current) {
          sending.current = {
            ...sending.current,
            effectiveModelAccessLevel:
              typeof data.effective_model_access_level === 'string'
                ? (data.effective_model_access_level as DatasetModelAccessLevel)
                : sending.current.effectiveModelAccessLevel,
            usedModelId: typeof data.used_model_id === 'string' ? data.used_model_id : sending.current.usedModelId,
            fieldBindings: Array.isArray(data.field_bindings)
              ? (data.field_bindings as FieldBindingSummary[])
              : sending.current.fieldBindings,
            capturedSourceVersions:
              data.source_versions && typeof data.source_versions === 'object'
                ? (data.source_versions as Record<string, number>)
                : sending.current.capturedSourceVersions,
          }
        }
      }
      if (part.type === 'data-analysis-answer') {
        answered.current = true
        if (part.data && typeof part.data === 'object') {
          const data = part.data as Record<string, unknown>
          const accessLevel =
            typeof data.effective_model_access_level === 'string'
              ? (data.effective_model_access_level as DatasetModelAccessLevel)
              : null
          const dataScopeKind =
            typeof data.data_scope_kind === 'string' &&
            (data.data_scope_kind === 'schema_only' ||
              data.data_scope_kind === 'full' ||
              data.data_scope_kind === 'sample' ||
              data.data_scope_kind === 'detail_slice')
              ? (data.data_scope_kind as AnalysisAnswerDataScopeKind)
              : null
          const sampleLimitation =
            typeof data.sample_limitation === 'string' && data.sample_limitation.trim()
              ? data.sample_limitation.trim()
              : null
          const citations = Array.isArray(data.fact_citations) ? (data.fact_citations as FactCitationSummary[]) : []
          const calculationEvidence =
            parseCalculationEvidenceRef(data.calculation_evidence) ??
            parseCalculationEvidenceRef(citations[0]?.calculation_evidence)
          const serverNodeId = typeof data.node_id === 'string' && data.node_id.trim() ? data.node_id.trim() : null
          const latestNodes = editor?.store.getState().current.plan.nodes
          let resolvedNodeId: string | null = serverNodeId
          let resolvedNodeSource: 'selected' | 'suggested_start' | undefined = serverNodeId
            ? 'suggested_start'
            : undefined
          let resolvedNodeLabel: string | null = null
          if (workModeRef.current === 'manual') {
            const captured = manualSelectedNodeAtSend.current
            const capturedValid = Boolean(captured && (!latestNodes || latestNodes.some((n) => n.id === captured.id)))
            if (capturedValid && captured) {
              resolvedNodeId = captured.id
              resolvedNodeSource = 'selected'
              resolvedNodeLabel =
                captured.label ?? latestNodes?.find((n) => n.id === captured.id)?.label?.trim() ?? null
            } else if (serverNodeId) {
              resolvedNodeId = serverNodeId
              resolvedNodeSource = 'suggested_start'
              resolvedNodeLabel = latestNodes?.find((n) => n.id === serverNodeId)?.label?.trim() ?? null
            }
          } else if (serverNodeId) {
            resolvedNodeLabel = latestNodes?.find((n) => n.id === serverNodeId)?.label?.trim() ?? null
          }
          setAnswerMeta(
            accessLevel ||
              dataScopeKind ||
              sampleLimitation ||
              calculationEvidence ||
              resolvedNodeId ||
              citations.length
              ? {
                  accessLevel,
                  dataScopeKind,
                  sampleLimitation,
                  calculationEvidence,
                  nodeId: resolvedNodeId,
                  nodeSource: resolvedNodeSource,
                  nodeLabel: resolvedNodeLabel,
                  citations,
                }
              : undefined,
          )
        }
      }
    },
    onError: (err) => {
      const confirmedId = confirmingPlanId.current
      confirmingPlanId.current = undefined
      if (confirmedId) {
        const msg = failureMessage(err)
        setPendingPlan((prev) =>
          prev && prev.outline.plan_id === confirmedId ? { ...prev, status: 'expired', conflictMessage: msg } : prev,
        )
      }
      if (err instanceof ApiError && (err.status === 403 || err.status === 409)) {
        const reason = err.status === 403 ? 'revoked_field' : 'baseline_drifted'
        setAnalysisContext((prev) => (prev ? { ...prev, context_invalidated_reason: reason } : prev))
      }
    },
    onFinish: ({ message, isAbort, isDisconnect, isError }) => {
      if (!isAbort && !isDisconnect && !isError && answered.current) answers.complete(message)
      const active = sending.current
      sending.current = undefined
      confirmingPlanId.current = undefined
      if (isDisconnect && !received.current && !answered.current && !clarified.current && !planned.current) {
        setFailure('分析对话连接已中断，请重试。')
      } else if (
        workModeRef.current !== 'manual' &&
        active &&
        !clarified.current &&
        !planned.current &&
        (received.current || (isAbort && !answered.current && !isError))
      ) {
        editor?.store.setState({ comparison: undefined })
        setTicket({ ...active, cancelled: isAbort })
      }
      void client.invalidateQueries({ queryKey: getListAnalysisConversationsQueryKey() })
    },
  })
  const streaming = status === 'streaming' || status === 'submitted'
  const setWorkMode = (nextMode: AnalysisWorkMode) => {
    if (pending || streaming || planBusy || nextMode === activeWorkMode) return
    workModeRef.current = nextMode
    if (workMode === undefined) setInternalWorkMode(nextMode)
    onChangeWorkMode?.(nextMode)
    if (nextMode === 'manual') {
      setTicket(undefined)
      setPendingPlan(undefined)
      setClarification(undefined)
      setFailure('')
      editor?.store.setState({ comparison: undefined })
    }
  }
  const visibleTicket = isManualMode ? undefined : ticket
  const visiblePendingPlan = isManualMode ? undefined : pendingPlan
  const visibleClarification = isManualMode ? undefined : clarification
  useEffect(() => {
    if (!isManualMode) return
    editor?.store.setState({ comparison: undefined })
  }, [isManualMode, editor])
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
    if (list && (messages.length || ticket || clarification || pendingPlan)) list.scrollTop = list.scrollHeight
  }, [messages, ticket, clarification, pendingPlan, status])

  const hasEditorDataset = Boolean(editor?.dataset)
  const canAddPython = Boolean(editor?.specs.python?.can_add)
  const firstBusinessDim = useMemo(() => {
    if (pureFileSource?.dimensions.length) return pureFileSource.dimensions[0]
    if (dataset && !hasDepartmentDimension && dataset.group_by.length > 0) return dataset.group_by[0]
    return undefined
  }, [pureFileSource, dataset, hasDepartmentDimension])

  const firstBusinessMeasure = useMemo(() => {
    if (pureFileSource?.measures.length) return pureFileSource.measures[0]
    if (dataset && !hasDepartmentDimension) {
      return Object.entries(dataset.columns).find(([, role]) => role === 'measure')?.[0]
    }
    return undefined
  }, [pureFileSource, dataset, hasDepartmentDimension])

  const slashCommands = useMemo<SlashCommandItem[]>(() => {
    const list: SlashCommandItem[] = []
    if (!isManualMode) {
      if (dataset && hasDepartmentDimension) {
        list.push(
          dataset.person_related
            ? { command: '/按部门统计人数', label: '按部门统计人数并画柱状图', prompt: '按部门统计人数并画柱状图' }
            : { command: '/按部门统计数量', label: '按部门统计数量并画柱状图', prompt: '按部门统计数量并画柱状图' },
        )
      } else if (firstBusinessDim) {
        const prompt = firstBusinessMeasure
          ? `按 ${firstBusinessDim} 统计 ${firstBusinessMeasure} 平均值并画柱状图`
          : `按 ${firstBusinessDim} 统计数量并画柱状图`
        list.push({
          command: `/按${firstBusinessDim}汇总`,
          label: prompt,
          prompt,
        })
      }
      if (hasEditorDataset) {
        list.push(
          { command: '/改折线图', label: '把当前图表改为折线图', prompt: '把当前图表改为折线图' },
          { command: '/降序排序', label: '按第一个汇总值从高到低排序', prompt: '按第一个汇总值从高到低排序' },
          { command: '/添加输出', label: '在当前节点后添加一个输出节点', prompt: '在当前节点后添加一个输出节点' },
          { command: '/分支输出', label: '从当前节点新建分支添加输出节点', prompt: '从当前节点新建分支添加输出节点' },
          { command: '/起草SQL', label: '起草 SQL 按维度统计数量', prompt: '起草 SQL 按维度统计数量' },
          ...(canAddPython
            ? [{ command: '/起草Python', label: '起草 Python 将度量乘以二', prompt: '起草 Python 将度量乘以二' }]
            : []),
          { command: '/起草公式', label: '起草公式将度量乘以二', prompt: '起草公式将度量乘以二' },
        )
      } else if (pureFileSource) {
        list.push({
          command: '/添加输出',
          label: '在当前文件节点后添加一个输出节点',
          prompt: '在当前节点后添加一个输出节点',
        })
      }
    }
    list.push(
      { command: '/字段', label: '查看有哪些可用字段', prompt: '有哪些可用字段' },
      { command: '/节点类型', label: '查看支持哪些节点类型', prompt: '支持哪些节点类型' },
    )
    if (canvasId) {
      list.push({ command: '/结构', label: '解释当前画布结构', prompt: '解释当前画布结构' })
    }
    if (isManualMode) {
      list.push({ command: '/操作建议', label: '获取手动拆解分析步骤建议', prompt: '如何按维度汇总并排查异常' })
    }
    if (evidence && context?.rowEvidenceApproved) {
      list.push(
        { command: '/抽样诊断', label: '抽样检查异常记录和脏值', prompt: '抽样检查异常记录和脏值' },
        { command: '/明细分片', label: '核对明细分片记录', prompt: '核对明细分片记录' },
      )
    } else if (evidence) {
      list.push({ command: '/解读结果', label: '解读本次汇总结果', prompt: '解读本次汇总结果' })
    }
    return list
  }, [
    isManualMode,
    canvasId,
    dataset,
    hasDepartmentDimension,
    firstBusinessDim,
    firstBusinessMeasure,
    hasEditorDataset,
    pureFileSource,
    canAddPython,
    evidence,
    context?.rowEvidenceApproved,
  ])

  const slashQuery = input.startsWith('/') ? input.slice(1).trim().toLowerCase() : null
  const matchingSlashCommands = useMemo(() => {
    if (slashQuery === null) return []
    if (!slashQuery) return slashCommands
    return slashCommands.filter(
      (item) =>
        item.command.toLowerCase().includes(slashQuery) ||
        item.label.toLowerCase().includes(slashQuery) ||
        item.prompt.toLowerCase().includes(slashQuery),
    )
  }, [slashCommands, slashQuery])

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
      setClarification(undefined)
      setPendingPlan(undefined)
      setAnalysisContext(undefined)
      setAnswerMeta(undefined)
      editor?.store.setState({ comparison: undefined })
      setInput('')
    } catch {
      setFailure('无法读取这段对话，请刷新后重试。')
    } finally {
      setPending(false)
    }
  }

  async function send(
    instruction?: string,
    sendOptions?: { nodeAction?: 'draft' | 'explain' | 'fix'; diagnosticErrorCode?: DiagnosticErrorCode },
  ) {
    const text = instruction ?? input.trim()
    if (!text || pending || streaming) return
    const nodeAction = target ? (sendOptions?.nodeAction ?? 'draft') : undefined
    const isNodeExplain = nodeAction === 'explain'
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
    const wantsClarification = !target && !isManualMode && isClarificationCandidateQuestion(text)
    const hasActiveFollowupContext =
      !target &&
      !isManualMode &&
      Boolean(clarification || (analysisContext && !analysisContext.context_invalidated_reason))
    const wantsProposal =
      !isManualMode &&
      !isNodeExplain &&
      (Boolean(target) ||
        isProposalQuestion(text) ||
        (hasActiveFollowupContext && !wantsClarification && !isReadOnlyAnalysisQuestion(text)))
    if (wantsProposal && editor?.blocked) {
      clearError()
      setFailure('草稿同步未完成或页面正在处理操作，暂不能发起改图提案，但可继续只读问答。')
      return
    }
    // 纯文件画布禁止走「按部门」提案且绝不挂靠后台无关数据集；仅允许使用当前画布文件列结构发起业务字段提案。
    if (!target && !isManualMode && pureFileSource && isDepartmentProposalQuestion(text)) {
      clearError()
      setFailure(
        '纯文件画布未绑定组织部门数据集，禁止误选后台无关数据集。请改按当前文件的实际字段提问，例如「按维度名统计数量并画柱状图」。',
      )
      return
    }
    if (!target && !isManualMode && wantsProposal && hasNodes && !dataset && !pureFileSource) {
      clearError()
      setFailure('当前画布未绑定可用数据库数据集或本地文件列结构，暂不能发起改图提案，请在画布中先配置输入节点。')
      return
    }
    if (!target && !isManualMode && dataset && !hasDepartmentDimension && isDepartmentProposalQuestion(text)) {
      clearError()
      setFailure(
        '当前数据集没有可确认的部门维度，请改在画布中按实际业务维度手动添加分组汇总，或选择包含部门维度的数据集。',
      )
      return
    }
    setPending(true)
    setFailure('')
    setClarification(undefined)
    setPendingPlan(undefined)
    setAnswerMeta(undefined)
    clearError()
    lastQuestion.current = text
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
      const canCaptureProposal =
        !isManualMode &&
        (wantsProposal || wantsClarification || isNodeExplain) &&
        editor &&
        (!editor.blocked || isNodeExplain) &&
        (dataset || pureFileSource)
      const proposal = canCaptureProposal ? await captureBase(editor, dataset) : undefined
      if (controller.current.signal.aborted) return
      if (target && proposal && dataset && editor) {
        const snapshot = target.snapshot()
        const selectedNode = snapshot.plan.nodes.find((n) => n.id === snapshot.selected)
        const firstOutput = selectedNode ? editor.specs[selectedNode.type]?.outputs[0]?.name : undefined
        proposal.anchor = snapshot.selected
        proposal.anchor_port = (firstOutput ?? snapshot.port ?? 'output') as ProposalBase['anchor_port']
        proposal.draft = contentOf(snapshot, proposal.draft.dataset_versions, editor.store.getState().saved)
        if (nodeAction === 'fix') {
          proposal.diagnostic_error_code = sendOptions?.diagnosticErrorCode ?? diagnosticCode
        }
        setTicket(undefined)
      }
      if (!target) {
        const latest = analysisBinding.getState()
        if (latest.evidence !== evidence || latest.context?.title !== context?.title || latest.canvasId !== canvasId) {
          setFailure('当前节点或汇总依据已变化，请核对后重新发送。')
          return
        }
      }
      if (isManualMode) {
        const latestDraft = editor?.store.getState().current ?? currentDraft
        const selectedId = latestDraft.selected.trim()
        const selectedNode = selectedId ? latestDraft.plan.nodes.find((n) => n.id === selectedId) : undefined
        manualSelectedNodeAtSend.current = selectedNode
          ? { id: selectedNode.id, label: selectedNode.label?.trim() || undefined }
          : null
      } else {
        manualSelectedNodeAtSend.current = null
      }
      answers.begin()
      received.current = false
      answered.current = false
      clarified.current = false
      planned.current = false
      confirmingPlanId.current = undefined
      sending.current =
        !isManualMode && proposal && wantsProposal && editor
          ? {
              base: proposal,
              conversation: conversationId,
              decision: crypto.randomUUID(),
              capturedSourceVersions: captureSourceVersions(editor, proposal),
            }
          : undefined
      setInput('')
      await sendMessage(
        { text },
        {
          body: {
            conversationId,
            workMode: isManualMode ? 'manual' : 'collaborative',
            evidence,
            proposal,
          },
        },
      )
    } catch (err) {
      setFailure(err instanceof ApiError ? failureMessage(err) : '未能发送问题，请检查草稿同步状态后重试。')
    } finally {
      setPending(false)
    }
  }

  async function confirmPlan(plan: PendingPlanState) {
    if (
      isManualMode ||
      workModeRef.current === 'manual' ||
      !editor ||
      pending ||
      streaming ||
      planBusy ||
      plan.status !== 'pending'
    )
      return
    if (editor.blocked) {
      setFailure('草稿同步未完成或页面正在处理操作，暂不能确认分析方案。')
      return
    }
    const deadline = Date.parse(plan.outline.expires_at)
    if (Number.isFinite(deadline) && Date.now() >= deadline) {
      const msg = '待确认分析方案已超时过期，请重新规划。'
      setPendingPlan({ ...plan, status: 'expired', conflictMessage: msg })
      setFailure(msg)
      return
    }
    const staleReason = getProposalStaleReason(editor, plan.base, plan.outline.source_versions)
    if (staleReason) {
      setPendingPlan({ ...plan, status: 'expired', conflictMessage: staleReason })
      setFailure(staleReason)
      return
    }
    setPending(true)
    setPlanBusy(true)
    setFailure('')
    setClarification(undefined)
    setTicket(undefined)
    clearError()
    try {
      const targetDataset = plan.base.dataset_id
        ? (editor.datasets.find((d) => d.id === plan.base.dataset_id) ?? dataset)
        : undefined
      const proposal = await captureBase(editor, targetDataset)
      if (controller.current.signal.aborted || isCurrentlyManual()) return
      if (proposal.revision !== plan.base.revision || proposal.workspace_id !== plan.base.workspace_id) {
        const msg = '画布草稿或工作区已变更，待确认分析方案已失效，请重新规划。'
        setPendingPlan({ ...plan, status: 'expired', conflictMessage: msg })
        setFailure(msg)
        return
      }
      manualSelectedNodeAtSend.current = null
      answers.begin()
      received.current = false
      answered.current = false
      clarified.current = false
      planned.current = false
      confirmingPlanId.current = plan.outline.plan_id
      sending.current = {
        base: proposal,
        conversation: plan.conversationId,
        decision: crypto.randomUUID(),
        capturedSourceVersions: captureSourceVersions(editor, proposal),
      }
      await sendMessage(
        { text: '确认分析方案并生成提案' },
        {
          body: {
            conversationId: plan.conversationId,
            evidence: null,
            proposal,
            confirmedPlanId: plan.outline.plan_id,
          },
        },
      )
    } catch (err) {
      confirmingPlanId.current = undefined
      const msg = err instanceof ApiError ? failureMessage(err) : '未能确认分析方案，请检查草稿状态后重试。'
      setPendingPlan({ ...plan, status: 'expired', conflictMessage: msg })
      setFailure(msg)
    } finally {
      setPlanBusy(false)
      setPending(false)
    }
  }

  async function cancelPlan(plan: PendingPlanState) {
    if (pending || streaming || planBusy || plan.status !== 'pending') return
    setPlanBusy(true)
    setFailure('')
    clearError()
    try {
      const response = await cancelAnalysisPlan(plan.conversationId, plan.outline.plan_id, {
        signal: controller.current.signal,
      })
      if (controller.current.signal.aborted) return
      if (response.status === 200) {
        const nextStatus = response.data.state === 'expired' ? 'expired' : 'cancelled'
        setPendingPlan({
          ...plan,
          status: nextStatus,
          conflictMessage: nextStatus === 'expired' ? '待确认分析方案已过期，请重新规划。' : undefined,
        })
      }
    } catch (err) {
      if (controller.current.signal.aborted) return
      const msg = err instanceof ApiError ? failureMessage(err) : '未能取消分析方案，请稍后重试。'
      setPendingPlan({ ...plan, status: 'expired', conflictMessage: msg })
      setFailure(msg)
    } finally {
      setPlanBusy(false)
    }
  }

  async function revisePlan(plan: PendingPlanState) {
    if (pending || streaming || planBusy) return
    if (plan.status === 'pending') {
      await cancelPlan(plan)
    }
    setInput(plan.originalQuestion)
    const senderBox = log.current?.parentElement?.querySelector<HTMLTextAreaElement>('textarea')
    senderBox?.focus()
  }

  if (target && editor) {
    const canModifyCode = !target.readOnly
    const hasExistingCode = Boolean(target.hasExistingCode)
    const latestAssistantText = (() => {
      for (let i = messages.length - 1; i >= 0; i -= 1) {
        const msg = messages[i]
        if (msg?.role !== 'assistant') continue
        const joined = msg.parts
          .filter((part): part is { type: 'text'; text: string } => part.type === 'text')
          .map((part) => part.text)
          .join('\n')
          .trim()
        if (joined) return joined
      }
      return ''
    })()
    const diagOptions = DIAGNOSTIC_CODE_OPTIONS[target.kind]
    return (
      <section
        aria-label="节点助手"
        data-testid="node-code-assistant"
        className="grid min-w-0 gap-2.5 rounded-lg border border-separator bg-surface-secondary p-3 text-sm"
      >
        <p className="font-medium">节点代码助手</p>
        <p className="text-xs text-muted">
          「解释当前代码」仅在本地脱敏解析结构，不向外部模型发送原始代码或修改画布；「起草候选」与「修复报错代码」仅发送批准的封闭指令/诊断码与字段代号，生成后仍需人工核对确认。
        </p>

        {/* BL-040：只读代码解释与受控报错修复专用指令 */}
        {hasExistingCode && (
          <div className="flex flex-wrap items-center gap-2 rounded-md border border-separator bg-surface p-2">
            <Button
              size="sm"
              variant="outline"
              data-testid="node-assistant-explain-btn"
              isDisabled={pending || streaming}
              onPress={() => void send(CODE_EXPLAIN_QUESTIONS[target.kind], { nodeAction: 'explain' })}
            >
              解释当前代码（只读）
            </Button>
            {canModifyCode && (
              <>
                <div className="min-w-[180px] flex-1">
                  <ProSelect
                    size="sm"
                    aria-label="选择封闭报错诊断类型"
                    data-testid="node-assistant-diagnostic-select"
                    searchable={false}
                    disabled={pending || streaming || editor.blocked}
                    value={diagnosticCode}
                    options={diagOptions}
                    onChange={(next) => {
                      if (diagOptions.some((opt) => opt.value === next)) {
                        setDiagnosticCode(next as DiagnosticErrorCode)
                      }
                    }}
                  />
                </div>
                <Button
                  size="sm"
                  variant="secondary"
                  data-testid="node-assistant-fix-btn"
                  isDisabled={pending || streaming || editor.blocked}
                  onPress={() =>
                    void send(CODE_FIX_QUESTIONS[target.kind], {
                      nodeAction: 'fix',
                      diagnosticErrorCode: diagnosticCode,
                    })
                  }
                >
                  修复报错代码
                </Button>
              </>
            )}
          </div>
        )}

        {canModifyCode && (
          <>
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
                onPress={() =>
                  void send(`起草${target.kind === 'formula' ? '公式' : target.kind}${input.trim()}`, {
                    nodeAction: 'draft',
                  })
                }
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
                  onPress={() =>
                    void send(`起草${target.kind === 'formula' ? '公式' : target.kind}${label}`, {
                      nodeAction: 'draft',
                    })
                  }
                >
                  {label}
                </Button>
              ))}
            </div>
          </>
        )}

        {streaming && <p role="status">正在处理节点代码请求…</p>}
        {(error || failure) && (
          <p role="alert" className="text-danger">
            {failure || failureMessage(error)}
          </p>
        )}
        {ticket && <ProposalCard key={ticket.base.turn_id} editor={editor} ticket={ticket} nodeTarget={target} />}
        {!streaming && !pending && !ticket && latestAssistantText && !error && (
          <div
            role="status"
            data-testid="node-assistant-explanation"
            className="rounded-md border border-separator bg-surface p-2.5 text-xs text-foreground"
          >
            <AiMarkdown>{latestAssistantText}</AiMarkdown>
          </div>
        )}
        {!streaming && !pending && !ticket && !latestAssistantText && messages.length > 0 && !error && (
          <p role="status">请检查输入列是否支持这项运算。</p>
        )}
      </section>
    )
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
        {canvasId && onOpenModelAccessRecords && (
          <Button
            size="sm"
            variant="ghost"
            isIconOnly
            aria-label="查看模型访问记录"
            data-testid="chat-open-model-access-records-btn"
            onPress={() => {
              onOpenModelAccessRecords({ conversationId: id || undefined })
            }}
          >
            <ShieldCheck className="size-3.5" aria-hidden="true" />
          </Button>
        )}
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
      <div
        role="group"
        aria-label="分析工作模式"
        data-testid="ai-work-mode-switcher"
        className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary/50 px-2 py-1 text-xs"
      >
        <span className="shrink-0 font-medium text-muted">工作模式</span>
        <div className="grid grid-cols-3 gap-1 rounded-sm border border-separator bg-surface p-0.5">
          <Button
            size="sm"
            variant={isManualMode ? 'secondary' : 'ghost'}
            data-testid="ai-mode-manual"
            aria-pressed={isManualMode}
            isDisabled={pending || streaming || planBusy}
            className="h-6 min-w-0 px-2 text-xs"
            onPress={() => {
              setWorkMode('manual')
            }}
          >
            手动
          </Button>
          <Button
            size="sm"
            variant={!isManualMode ? 'secondary' : 'ghost'}
            data-testid="ai-mode-collaborative"
            aria-pressed={!isManualMode}
            isDisabled={pending || streaming || planBusy}
            className="h-6 min-w-0 px-2 text-xs"
            onPress={() => {
              setWorkMode('collaborative')
            }}
          >
            协作
          </Button>
          <Button
            size="sm"
            variant="ghost"
            data-testid="ai-mode-autonomous"
            aria-pressed={false}
            isDisabled={!onSwitchToAutonomous || pending || streaming || planBusy}
            className="h-6 min-w-0 px-2 text-xs"
            onPress={() => {
              onSwitchToAutonomous?.()
            }}
          >
            自主
          </Button>
        </div>
      </div>
      <p className="text-xs leading-relaxed text-muted" data-testid="ai-work-mode-hint">
        {isManualMode
          ? '手动模式（仅建议）：仅输出只读问答、分析步骤建议与节点定位，绝不生成改图提案或自动修改画布。'
          : editor
            ? pureFileSource
              ? '纯文件协作模式：仅使用当前本地文件已批准的列结构，不触碰后台无关库表。可预览差异并撤销。'
              : '先预览差异，再应用到工作副本。可一键撤销，绝不自动覆盖正式版。'
            : canvasId
              ? '只读已保存的画布。'
              : '打开或保存画布后可询问结构。'}
        模型仅在已授权档位内按最小必要原则访问数据。
      </p>
      {editor && !hasNodes && !editor.dataset && editor.datasets.length > 1 && (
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
      {analysisContext &&
        ((analysisContext.active_summary?.length ?? 0) > 0 ||
          analysisContext.pending_clarification_reason ||
          analysisContext.context_invalidated_reason) && (
          <section
            aria-label="多轮分析上下文"
            className="flex flex-col gap-1.5 rounded-lg border border-separator bg-surface-secondary px-2.5 py-2 text-xs"
          >
            <div className="flex flex-wrap items-center justify-between gap-1.5">
              <span className="font-medium text-foreground">
                多轮分析上下文
                {analysisContext.turn_count > 0 && (
                  <span className="ml-1.5 font-normal text-muted tabular-nums">
                    第 {formatNumber(analysisContext.turn_count)} 轮
                  </span>
                )}
              </span>
              <div className="flex flex-wrap items-center gap-1">
                {analysisContext.context_invalidated_reason ? (
                  <span className="rounded-sm border border-warning-border bg-warning-soft px-1.5 py-0.5 text-[11px] text-warning-soft-foreground">
                    上下文已失效
                  </span>
                ) : analysisContext.pending_clarification_reason ? (
                  <span className="rounded-sm border border-warning-border bg-warning-soft px-1.5 py-0.5 text-[11px] text-warning-soft-foreground">
                    待补充口径
                  </span>
                ) : analysisContext.inherited_from_previous ? (
                  <span className="rounded-sm border border-accent-border bg-accent-soft px-1.5 py-0.5 text-[11px] text-accent-soft-foreground">
                    已承接上轮
                  </span>
                ) : null}
              </div>
            </div>
            {analysisContext.context_invalidated_reason ? (
              <p className="text-[11px] leading-relaxed text-warning-soft-foreground">
                {CONTEXT_INVALIDATED_LABELS[analysisContext.context_invalidated_reason] ??
                  '上下文基线已变更，请重新发起完整提问。'}
              </p>
            ) : (
              (analysisContext.active_summary?.length ?? 0) > 0 && (
                <div className="flex flex-wrap gap-1">
                  {analysisContext.active_summary?.map((tag) => (
                    <span
                      key={tag}
                      className="rounded-sm border border-separator bg-surface px-1.5 py-0.5 text-[11px] text-foreground"
                    >
                      {tag}
                    </span>
                  ))}
                </div>
              )
            )}
          </section>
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
            locateNode={locateNode}
            canAsk={Boolean(evidence && context.approved)}
            disabled={pending || streaming}
            choose={setInput}
          />
        )}
        {!messages.length && (
          <div className="flex flex-col items-start gap-2">
            {[
              ...(!isManualMode && dataset && hasDepartmentDimension && !context
                ? [dataset.person_related ? '按部门统计人数并画柱状图' : '按部门统计数量并画柱状图']
                : []),
              ...(!isManualMode && firstBusinessDim && !context
                ? [
                    firstBusinessMeasure
                      ? `按 ${firstBusinessDim} 统计 ${firstBusinessMeasure} 平均值并画柱状图`
                      : `按 ${firstBusinessDim} 统计数量并画柱状图`,
                  ]
                : []),
              ...(!isManualMode && editor?.dataset
                ? ['起草 SQL 按维度统计数量', ...(editor.specs.python?.can_add ? ['起草 Python 将度量乘以二'] : [])]
                : []),
              '有哪些可用字段',
              '支持哪些节点类型',
              ...(canvasId ? ['解释当前画布结构'] : []),
              ...(isManualMode ? ['如何按维度汇总并排查异常'] : []),
              ...(evidence && context?.rowEvidenceApproved ? ['抽样检查异常记录和脏值', '核对明细分片记录'] : []),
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
        {(() => {
          const visibleMessages = messages.filter((message) => answers.visible(message))
          return visibleMessages.map((message, index) => {
            const text = message.parts.map((part) => (part.type === 'text' ? part.text : '')).join('')
            if (message.role === 'user') {
              return (
                <div
                  key={message.id}
                  className="max-w-[88%] self-end rounded-lg border border-ai-user-border bg-ai-user px-3 py-2 text-xs leading-relaxed break-words whitespace-pre-wrap text-foreground"
                >
                  {text}
                </div>
              )
            }
            return (
              <div key={message.id} className="min-w-0 text-xs leading-relaxed text-foreground">
                <AiMarkdown isStreaming={streaming && index === visibleMessages.length - 1}>{text}</AiMarkdown>
              </div>
            )
          })
        })()}
        {visibleClarification && (
          <section
            aria-label="口径澄清"
            className="flex flex-col gap-2 rounded-lg border border-separator bg-surface-secondary p-3 text-xs leading-relaxed"
          >
            <div className="flex items-center justify-between gap-2">
              <h3 className="font-semibold text-foreground">需要澄清分析口径</h3>
              <span className="rounded-sm bg-surface px-1.5 py-0.5 text-[11px] text-muted">未猜测字段</span>
            </div>
            <ol className="list-decimal space-y-1 pl-4 text-foreground">
              {visibleClarification.clarification_questions.map((item) => (
                <li key={item}>{item}</li>
              ))}
            </ol>
            {visibleClarification.missing_items.length > 0 && (
              <p className="text-[11px] text-muted">
                待确认项：{visibleClarification.missing_items.join('、')}
                。可直接回复补充缺失口径，本会话将自动承接上轮问题继续规划。
              </p>
            )}
            {visibleClarification.available_dimensions.length > 0 && (
              <div className="flex flex-wrap items-center gap-1 pt-1">
                <span className="text-muted">可选维度：</span>
                {visibleClarification.available_dimensions.map((dim) => (
                  <Button
                    key={`${dim.source_node_id ?? dim.dataset_id ?? ''}-${dim.field_id}`}
                    size="sm"
                    variant="outline"
                    onPress={() => {
                      if (
                        visibleClarification.reason_code === 'missing_denominator' &&
                        visibleClarification.available_measures.length > 0
                      ) {
                        setInput((prev) => {
                          const trimmed = prev.trim()
                          if (trimmed.includes('分母用')) {
                            return `按 ${dim.column} 统计，${trimmed.replace(/^按\s*\S+\s*统计[，,]?\s*/, '')}`
                          }
                          return `按 ${dim.column} 统计`
                        })
                        return
                      }
                      setInput(`按 ${dim.column} 统计数量并画柱状图`)
                    }}
                  >
                    {dim.label}
                  </Button>
                ))}
              </div>
            )}
            {visibleClarification.available_measures.length > 0 && (
              <div className="flex flex-wrap items-center gap-1 pt-1">
                <span className="text-muted">
                  {visibleClarification.reason_code === 'missing_denominator' ? '可选分母度量：' : '可选度量：'}
                </span>
                {visibleClarification.available_measures.map((measure) => (
                  <Button
                    key={`${measure.source_node_id ?? measure.dataset_id ?? ''}-${measure.field_id}`}
                    size="sm"
                    variant="outline"
                    onPress={() => {
                      if (visibleClarification.reason_code === 'missing_denominator') {
                        setInput((prev) => {
                          const trimmed = prev.trim()
                          if (!trimmed) return `分母用 ${measure.column}`
                          if (trimmed.includes('分母用')) {
                            return trimmed.replace(/分母用\s*\S+/, `分母用 ${measure.column}`)
                          }
                          return `${trimmed}，分母用 ${measure.column}`
                        })
                        return
                      }
                      setInput(`统计 ${measure.column} 平均值`)
                    }}
                  >
                    {measure.label}
                  </Button>
                ))}
              </div>
            )}
          </section>
        )}
        {answerMeta && !visibleClarification && !visiblePendingPlan && (
          <section
            aria-label="回答依据与模型档位"
            className="grid gap-1.5 rounded-md border border-separator bg-surface-secondary/70 p-2 text-xs text-muted"
          >
            <div className="flex flex-wrap items-center gap-1.5">
              {answerMeta.accessLevel && (
                <p className="text-foreground">本次模型数据访问档位：{modelAccessLevelLabel(answerMeta.accessLevel)}</p>
              )}
              {answerMeta.dataScopeKind && (
                <span
                  data-testid="analysis-answer-scope-badge"
                  className={
                    answerMeta.dataScopeKind === 'sample' || answerMeta.dataScopeKind === 'detail_slice'
                      ? 'rounded-sm border border-warning-border bg-warning-soft px-1.5 py-0.5 text-[11px] text-warning-soft-foreground'
                      : 'rounded-sm border border-separator bg-surface px-1.5 py-0.5 text-[11px] text-muted'
                  }
                >
                  数据范围：{dataScopeKindLabel(answerMeta.dataScopeKind)}
                </span>
              )}
            </div>
            {answerMeta.sampleLimitation && (
              <p
                data-testid="analysis-answer-sample-limitation"
                className="rounded-sm border border-warning-border bg-warning-soft/70 px-2 py-1 text-[11px] leading-relaxed text-warning-soft-foreground"
              >
                范围局限：{answerMeta.sampleLimitation}
              </p>
            )}
            {answerMeta.citations.length > 0 && (
              <ul className="grid gap-0.5">
                {answerMeta.citations.slice(0, 6).map((c, idx) => (
                  <li key={`${c.node_code}-${c.group_label}-${c.metric_label}-${String(idx)}`}>
                    {c.group_label} · {c.metric_label}：{c.value}
                    {c.unit ?? ''}
                    {c.numerator && c.denominator ? `（分子：${c.numerator} / 分母：${c.denominator}）` : ''}
                  </li>
                ))}
              </ul>
            )}
            {answerMeta.nodeId &&
              !answerMeta.calculationEvidence &&
              locateNode &&
              (!canvasNodeIds || canvasNodeIds.has(answerMeta.nodeId)) && (
                <div className="flex flex-wrap items-center justify-between gap-1.5">
                  <span className="min-w-0 text-[11px] break-words text-foreground" data-testid="chat-answer-node-hint">
                    {answerMeta.nodeSource === 'selected'
                      ? `参考节点（提问时选中）：${answerMeta.nodeLabel || answerMeta.nodeId}`
                      : `建议起点（未选中目标节点）：${answerMeta.nodeLabel || answerMeta.nodeId}`}
                  </span>
                  <Button
                    size="sm"
                    variant="outline"
                    data-testid="chat-answer-locate-node-btn"
                    onPress={() => {
                      if (answerMeta.nodeId) locateNode(answerMeta.nodeId)
                    }}
                  >
                    <Crosshair className="size-3.5" aria-hidden="true" />
                    {answerMeta.nodeSource === 'selected' ? '定位选中节点' : '定位建议起点'}
                  </Button>
                </div>
              )}
            {answerMeta.calculationEvidence && (
              <CalculationEvidenceDetail
                evidence={answerMeta.calculationEvidence}
                onLocateNode={locateNode}
                currentPlanDigest={currentPlanDigest}
                savedCanvasVersion={savedCanvasVersion}
                isDraftDirty={isDraftDirty}
                canvasNodeIds={canvasNodeIds}
                testIdPrefix="chat-calc-evidence"
              />
            )}
          </section>
        )}
        {visiblePendingPlan && editor && (
          <AnalysisPlanOutlineCard
            key={visiblePendingPlan.outline.plan_id}
            plan={visiblePendingPlan}
            editor={editor}
            busy={planBusy || pending}
            streaming={streaming}
            onConfirm={(plan) => {
              void confirmPlan(plan)
            }}
            onRevise={(plan) => {
              void revisePlan(plan)
            }}
            onCancel={(plan) => {
              void cancelPlan(plan)
            }}
          />
        )}
        {visibleTicket && editor && (
          <ProposalCard key={visibleTicket.base.turn_id} ticket={visibleTicket} editor={editor} />
        )}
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
            ? context?.rowEvidenceApproved
              ? `已就绪 ${context.title} 的脱敏行切片依据，可在已授权档位内发起抽样诊断或明细分片核对。`
              : `仅依据${context ? ` ${context.title} ` : ''}本次运行的可见汇总。`
            : '运行并选中分组汇总节点后，可询问结果。'}
        </p>
      )}
      {slashQuery !== null && !streaming && (
        <div
          role="listbox"
          aria-label="快捷分析指令"
          className="grid max-h-44 gap-0.5 overflow-y-auto overscroll-contain rounded-md border border-separator bg-overlay p-1 shadow-overlay"
        >
          {matchingSlashCommands.length > 0 ? (
            matchingSlashCommands.map((item) => (
              <button
                key={item.command}
                type="button"
                role="option"
                aria-selected={false}
                onClick={() => {
                  setInput(item.prompt)
                }}
                className="flex items-center justify-between gap-2 rounded-sm px-2 py-1.5 text-start text-xs hover:bg-surface-secondary"
              >
                <span className="shrink-0 font-mono font-medium text-accent">{item.command}</span>
                <span className="min-w-0 truncate text-muted">{item.label}</span>
              </button>
            ))
          ) : (
            <p className="px-2 py-1.5 text-xs text-muted">没有匹配的快捷指令，可直接输入受控句式。</p>
          )}
        </div>
      )}
      <div className={embedded ? '-mx-3 -mb-3' : '-mx-4 -mb-4'}>
        <AiSender
          value={input}
          onChange={setInput}
          placeholder="输入问题，或输入 / 选择快捷指令…"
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
