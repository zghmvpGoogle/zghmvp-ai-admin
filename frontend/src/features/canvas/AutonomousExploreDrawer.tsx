/**
 * 有界自主 AI 探索工作台与可关闭主动洞察弹窗（P3-06 / #353，ADR 0024 Q25/Q44/Q54）。
 *
 * 按需懒加载（React.lazy），严格遵循 DESIGN.md §6.4 居中弹窗与语义令牌规范：
 * - 自主探索：顶部展示步数 / Token / 预估成本预算条，明确声明「仅在隔离工作副本中探索，绝不直接改动正式画布」；
 *   支持输入目标启动任务、按动作步进推进、暂停、恢复、终止、确定性单步撤销（不退还预算）以及「应用到个人草稿」；
 *   展示步骤轨迹与认识论五类分级发现卡片（fact / statistical_finding / hypothesis / recommendation / limitation）。
 * - 主动洞察：租户关闭时展示受控空态「当前租户已关闭主动洞察功能」并禁用生成按钮；启用时支持一键生成并按认识论五类分级展示。
 */

import { Alert, Button, Chip, Input, Modal, Spinner, Tabs, TextArea } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle,
  BarChart3,
  CheckCircle2,
  Compass,
  FileCheck2,
  FilePlus2,
  GitBranch,
  HelpCircle,
  Lightbulb,
  Lock,
  Pause,
  Play,
  Radio,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Square,
  StepForward,
  X,
} from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'

import {
  ErrorCode,
  type ApplyAutonomousDraftResponse,
  type AutonomousFindingItem,
  type AutonomousFindingItemCategory,
  type AutonomousFindingItemConfidence,
  type AutonomousStepItemStatus,
  type AutonomousTaskItem,
  type AutonomousTaskItemStatus,
  type DatasetModelAccessLevel,
  type StepAutonomousTaskRequestActionKind,
} from '@/api/generated/model'
import {
  getGetAnalysisAutonomousBudgetQueryKey,
  getGetAnalysisAutonomousTaskQueryKey,
  getGetAnalysisProactiveInsightsQueryKey,
  getListAnalysisAutonomousTasksQueryKey,
  useApplyAnalysisAutonomousDraft,
  useGenerateAnalysisProactiveInsights,
  useGetAnalysisAutonomousBudget,
  useGetAnalysisAutonomousTask,
  useGetAnalysisProactiveInsights,
  useListAnalysisAutonomousTasks,
  usePauseAnalysisAutonomousTask,
  useResumeAnalysisAutonomousTask,
  useStartAnalysisAutonomousTask,
  useStepAnalysisAutonomousTask,
  useStopAnalysisAutonomousTask,
  useUndoAnalysisAutonomousStep,
} from '@/api/generated/react-query/analysis/analysis'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect } from '@/components/common/ProSelect'
import {
  AppendFindingToReportModal,
  BranchFromFindingModal,
  type AppendFindingTarget,
  type BranchFromFindingTarget,
} from '@/features/canvas/FindingActionsModals'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatDateTimeMinute, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import type { sessionManager } from '@/lib/session-manager'
import { dataScopeKindLabel } from './assistant'
import { CalculationEvidenceDetail, computeNodeSubgraphSignature } from './CalculationEvidenceDetail'
import {
  AutonomousStreamTruncatedError,
  STREAM_STOP_REASON_LABELS,
  streamAutonomousTaskSteps,
  type AutonomousLivePreviewControls,
  type AutonomousLivePreviewState,
  type AutonomousStreamStopReason,
} from './autonomousStream'

export interface AutonomousExploreDrawerProps {
  isOpen: boolean
  onClose: () => void
  canvasId: string
  canvasName?: string
  projectId?: string | null
  tenant: string | null
  canExecute: boolean
  canApplyDraft: boolean
  initialTab?: 'autonomous' | 'proactive'
  presentation?: 'modal' | 'side'
  streamFetcher?: typeof sessionManager.apiStreamFetch
  onPreviewStateChange?: (state: AutonomousLivePreviewState | null) => void
  onAppliedDraft?: (result: ApplyAutonomousDraftResponse) => void | Promise<void>
  onLocateNode?: (nodeId: string) => void
  currentPlanDigest?: string | null
  savedCanvasVersion?: number | null
  isDraftDirty?: boolean
  canvasNodeIds?: ReadonlySet<string>
  isWorkingPlanPreview?: boolean
  previewTaskId?: string | null
  previewWorkingPlanJson?: unknown
  onOpenModelAccessRecords?: (opts?: { taskId?: string }) => void
  onSwitchToChatMode?: (mode: 'manual' | 'collaborative') => void
  panelWidth?: number
}

export const EPISTEMIC_CATEGORY_META: Readonly<
  Record<
    AutonomousFindingItemCategory,
    {
      label: string
      chipColor: 'success' | 'accent' | 'warning' | 'default' | 'danger'
      cardClass: string
      iconName: 'fact' | 'statistical_finding' | 'hypothesis' | 'recommendation' | 'limitation'
    }
  >
> = {
  fact: {
    label: '客观事实',
    chipColor: 'success',
    cardClass: 'border-success-border bg-success-soft/35',
    iconName: 'fact',
  },
  statistical_finding: {
    label: '统计发现',
    chipColor: 'accent',
    cardClass: 'border-accent-border bg-accent-soft/35',
    iconName: 'statistical_finding',
  },
  hypothesis: {
    label: '待验假设',
    chipColor: 'warning',
    cardClass: 'border-warning-border bg-warning-soft/35',
    iconName: 'hypothesis',
  },
  recommendation: {
    label: '行动建议',
    chipColor: 'default',
    cardClass: 'border-accent-border bg-surface',
    iconName: 'recommendation',
  },
  limitation: {
    label: '方法局限',
    chipColor: 'danger',
    cardClass: 'border-danger-border bg-danger-soft/35',
    iconName: 'limitation',
  },
}

const CONFIDENCE_LABELS: Readonly<Record<AutonomousFindingItemConfidence, string>> = {
  high: '高可信',
  medium: '中可信',
  low: '低可信',
}

const TASK_STATUS_META: Readonly<
  Record<AutonomousTaskItemStatus, { label: string; color: 'accent' | 'warning' | 'success' | 'default' | 'danger' }>
> = {
  running: { label: '探索中', color: 'accent' },
  paused: { label: '已暂停', color: 'warning' },
  completed: { label: '已完成', color: 'success' },
  stopped: { label: '已终止', color: 'default' },
  budget_exhausted: { label: '预算已耗尽', color: 'warning' },
  failed: { label: '失败', color: 'danger' },
}

const STEP_STATUS_META: Readonly<
  Record<AutonomousStepItemStatus, { label: string; color: 'success' | 'default' | 'warning' | 'danger' }>
> = {
  completed: { label: '已完成', color: 'success' },
  undone: { label: '已撤销', color: 'default' },
  blocked: { label: '已拦截', color: 'warning' },
  failed: { label: '失败', color: 'danger' },
}

const MODEL_ACCESS_LABELS: Readonly<Record<DatasetModelAccessLevel, string>> = {
  none: '禁止外发（none）',
  schema: '仅列结构（schema）',
  summary: '受控汇总（summary）',
  sample: '脱敏样本（sample）',
  detail: '获批明细（detail）',
}

const ACTION_KIND_LABELS: Record<string, string> = {
  profile_schema: '结构与质量探查',
  add_filter: '追加条件筛选',
  add_deduplicate: '追加去重节点',
  add_summary: '追加分组汇总',
  add_anomaly_check: '追加异常检测',
  add_forecast: '追加时间序列预测',
  synthesize_findings: '综合归纳发现',
  complete: '结束本轮探索',
}

const STEP_ACTION_OPTIONS: ReadonlyArray<{ value: string; label: string }> = [
  { value: '', label: '核准模型自主决策（自动选择下一步）' },
  { value: 'profile_schema', label: '结构与质量探查（profile_schema）' },
  { value: 'add_filter', label: '追加条件筛选节点（add_filter）' },
  { value: 'add_deduplicate', label: '追加去重节点（add_deduplicate）' },
  { value: 'add_summary', label: '追加分组汇总节点（add_summary）' },
  { value: 'add_anomaly_check', label: '追加异常检测节点（add_anomaly_check）' },
  { value: 'add_forecast', label: '追加时间序列预测（add_forecast）' },
  { value: 'synthesize_findings', label: '综合归纳认识论发现（synthesize_findings）' },
  { value: 'complete', label: '结束本轮探索（complete）' },
]

export function formatMicroUsd(microUsd: number | null | undefined): string {
  if (microUsd == null || !Number.isFinite(microUsd)) return EMPTY_DISPLAY
  const usd = microUsd / 1_000_000
  if (usd > 0 && usd < 0.0001) return '< $0.0001'
  return `$${formatNumber(usd, { minimumFractionDigits: 4, maximumFractionDigits: 6 })}`
}

export function formatCnyCost(costCny: string | null | undefined): string {
  if (costCny == null || costCny.trim() === '') return EMPTY_DISPLAY
  const num = Number(costCny)
  if (!Number.isFinite(num) || num < 0) return EMPTY_DISPLAY
  if (num > 0 && num < 0.0001) return '< ¥0.0001'
  return `¥${formatNumber(num, { minimumFractionDigits: 4, maximumFractionDigits: 6 })}`
}

function resolveAutonomousError(error: unknown): string | null {
  if (isGloballyHandledClientError(error)) return null
  if (error instanceof ApiError) {
    const detail = error.detail && typeof error.detail === 'object' ? (error.detail as Record<string, unknown>) : null
    const reason = typeof detail?.reason === 'string' ? detail.reason : null
    const deniedReason = typeof detail?.denied_reason === 'string' ? detail.denied_reason : null
    switch (error.code) {
      case ErrorCode.PERMISSION_DENIED:
        if (reason === 'fallback_model_tier_insufficient' || reason === 'fallback_model_not_authorized') {
          return '备选模型未获得所需数据访问档位授权，已按安全策略停止切换并保留当前工作副本。'
        }
        if (reason === 'working_plan_field_revoked') {
          return '工作副本依赖的部分字段权限已被收回或隐藏，旧探索任务已失效，请基于当前可见字段重新探索。'
        }
        if (reason === 'autonomous_authorization_changed' || reason === 'autonomous_execute_permission_revoked') {
          return '数据访问权限、字段策略或模型授权范围已变更，旧探索任务已失效，请重新发起探索。'
        }
        if (deniedReason === 'used_model_revoked' || deniedReason === 'invalid_step_model_metadata') {
          return '任务历史步骤使用的模型授权已被收回、降权或停用，已停止继续执行，请重新发起探索。'
        }
        if (reason === 'model_not_authorized' || reason === 'model_access_denied') {
          return '当前租户尚未为分析模型授予所需数据访问档位（默认禁止外发），请先在权限与模型配置中完成逐模型授权。'
        }
        return '当前账号无权执行该操作，或当前租户已关闭主动洞察功能。'
      case ErrorCode.VALIDATION_FAILED:
        if (reason === 'autonomous_field_clarification_required') {
          const question =
            typeof detail?.clarification_question === 'string' && detail.clarification_question.trim()
              ? detail.clarification_question.trim()
              : null
          const dims = Array.isArray(detail?.available_dimensions)
            ? (detail.available_dimensions as unknown[]).filter((x): x is string => typeof x === 'string')
            : []
          const measures = Array.isArray(detail?.available_measures)
            ? (detail.available_measures as unknown[]).filter((x): x is string => typeof x === 'string')
            : []
          const hints: string[] = []
          if (dims.length > 0) hints.push(`可选维度：${dims.join('、')}`)
          if (measures.length > 0) hints.push(`可选度量：${measures.join('、')}`)
          if (question) {
            return hints.length > 0 ? `${question}（${hints.join('；')}）` : question
          }
          return hints.length > 0
            ? `请明确指定要分析的列名（${hints.join('；')}），系统不会自动代选首个字段。`
            : '请明确指定要分析的维度列或度量列名称，系统不会自动代选首个字段。'
        }
        if (reason === 'autonomous_field_not_found') {
          return '步骤指令中指定的字段不在当前画布可见列中，请核对列名后重新输入。'
        }
        if (reason === 'autonomous_field_ambiguous') {
          return '步骤指令命中了多个候选字段，请仅明确指定目标字段后重试。'
        }
        if (reason === 'autonomous_source_ambiguous') {
          return '当前画布包含多个数据来源，请在指令中指明目标来源或唯一字段后重试。'
        }
        if (reason === 'autonomous_port_ambiguous' || reason === 'autonomous_port_invalid') {
          return '上游分流节点包含 matched / unmatched 两个输出分支，请在指令中明确目标分支后重试。'
        }
        if (reason === 'autonomous_forecast_horizon_out_of_range') {
          return '时间序列预测步长需在 1 至 36 期之间，请调整预测周期后重试。'
        }
        if (reason === 'person_forecast_forbidden') {
          return '涉人数据（含已保护涉人汇总）禁止执行时间序列预测，请使用非涉人业务数据源。'
        }
        if (reason === 'person_detail_forbidden') {
          return '涉人来源禁止追加行级筛选或明细去重节点，请使用受保护汇总分支。'
        }
        return '请求参数或当前任务状态不支持此操作，请核对预算上限与任务状态后重试。'
      case ErrorCode.AI_UNAVAILABLE:
        if (reason === 'route_not_configured') {
          return '当前分析对话场景尚未配置主备模型路由，请先在 AI 路由配置中完成设置。'
        }
        if (reason === 'primary_model_unavailable') {
          return '当前分析场景主模型不可用，已按安全策略暂停执行。'
        }
        if (reason === 'autonomous_action_mismatch') {
          return '核准模型返回的动作与请求动作不一致，已安全拦截，请重试。'
        }
        return 'AI 模型服务或租户自主探索预算策略暂不可用，已安全暂停执行。'
      case ErrorCode.ANALYSIS_LIMIT:
        return '已达到任务步数或 Token 预算上限，无法继续推进。'
      case ErrorCode.PLAN_LIMIT_EXCEEDED:
        return '平台本月 AI 额度已耗尽，无法继续执行自主探索，请联系管理员扩容或配置租户自有密钥。'
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        if (reason === 'autonomous_canvas_version_stale') {
          return '正式画布已升级新版本，当前探索任务基于旧版创建，已阻止过期工作副本覆盖个人草稿；请基于最新画布重新启动探索。'
        }
        if (reason === 'autonomous_source_version_stale' || reason === 'execution_context_stale') {
          return '上游数据源版本、文件批次或中间实测范围已变更，旧探索结果已过期，请基于最新数据重试。'
        }
        if (reason === 'stream_already_active') {
          return '该自主探索任务已有实时推进流正在执行，请勿并发重复操作。'
        }
        if (reason === 'stream_lease_lost') {
          return '自主探索实时流租约已过期或被新流接管，已停止当前流推进，请刷新任务状态。'
        }
        if (reason === 'draft_revision_conflict') {
          return '个人草稿已在其他窗口更新，请刷新最新状态后再确认覆写。'
        }
        return '任务状态或画布草稿已发生并发更新，请刷新后重试。'
      case ErrorCode.NOT_FOUND:
        return '目标画布或自主探索任务不存在或无权访问。'
      case ErrorCode.RATE_LIMITED:
        return '操作过于频繁，请稍后重试。'
      default:
        return '操作未完成，请稍后重试。'
    }
  }
  if (error instanceof AutonomousStreamTruncatedError) {
    return error.message
  }
  return '网络异常或服务暂不可用，请稍后重试。'
}

function EpistemicCategoryIcon({ category }: { category: AutonomousFindingItemCategory }) {
  switch (category) {
    case 'fact':
      return <CheckCircle2 className="size-3.5 shrink-0 text-success-soft-foreground" aria-hidden="true" />
    case 'statistical_finding':
      return <BarChart3 className="size-3.5 shrink-0 text-accent-soft-foreground" aria-hidden="true" />
    case 'hypothesis':
      return <HelpCircle className="size-3.5 shrink-0 text-warning-soft-foreground" aria-hidden="true" />
    case 'recommendation':
      return <Lightbulb className="size-3.5 shrink-0 text-link" aria-hidden="true" />
    case 'limitation':
      return <AlertTriangle className="size-3.5 shrink-0 text-danger-soft-foreground" aria-hidden="true" />
  }
}

export interface EpistemicFindingCardProps {
  finding: AutonomousFindingItem
  index: number
  onLocateNode?: (nodeId: string) => void
  isWorkingPlanPreview?: boolean
  previewTaskId?: string | null
  evidenceTaskId?: string | null
  evidenceStepStatus?: string | null
  expectedNodeSubgraphSig?: string | null
  previewNodeSubgraphSig?: string | null
  workingPlanNodeIds?: ReadonlySet<string>
  workingPlanBaseVersion?: number | null
  canvasNodeIds?: ReadonlySet<string>
  currentPlanDigest?: string | null
  savedCanvasVersion?: number | null
  isDraftDirty?: boolean
  canContinueBranch?: boolean
  onContinueBranch?: (finding: AutonomousFindingItem, index: number, anchorNodeId: string, anchorPort: string) => void
  canAppendToReport?: boolean
  onAppendToReport?: (finding: AutonomousFindingItem, index: number, isWorkingCopyOnly: boolean) => void
  actionPrefix?: string
}

export function EpistemicFindingCard({
  finding,
  index,
  onLocateNode,
  isWorkingPlanPreview,
  previewTaskId,
  evidenceTaskId,
  evidenceStepStatus,
  expectedNodeSubgraphSig,
  previewNodeSubgraphSig,
  workingPlanNodeIds,
  workingPlanBaseVersion,
  canvasNodeIds,
  currentPlanDigest,
  savedCanvasVersion,
  isDraftDirty,
  canContinueBranch,
  onContinueBranch,
  canAppendToReport,
  onAppendToReport,
  actionPrefix = 'finding',
}: EpistemicFindingCardProps) {
  const isUnverifiedStat = finding.category === 'statistical_finding' && finding.execution_verified !== true
  const meta = EPISTEMIC_CATEGORY_META[finding.category]
  const badgeColor = isUnverifiedStat ? 'warning' : meta.chipColor
  const badgeLabel = isUnverifiedStat ? '待执行核验（非统计发现）' : meta.label
  // 反例 3 铁律：仅当步骤已真实执行验证且后端签发了 calculation_evidence 时才展示计算证据，未执行假设/建议绝不伪造。
  const verifiedEvidence = finding.execution_verified === true ? (finding.calculation_evidence ?? null) : null
  const anchorNodeId = verifiedEvidence?.node_id ?? finding.evidence_node_id ?? null
  const anchorPort = verifiedEvidence?.port ?? 'output'
  const isWorkingCopyOnly = Boolean(anchorNodeId && canvasNodeIds && !canvasNodeIds.has(anchorNodeId))
  const showActions = (Boolean(onContinueBranch) && Boolean(anchorNodeId)) || Boolean(onAppendToReport)
  return (
    <article
      data-testid={`epistemic-finding-${finding.category}-${String(index)}`}
      className={`grid gap-1.5 rounded-md border p-3 text-xs ${isUnverifiedStat ? 'border-warning-border bg-warning-soft/35' : meta.cardClass}`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <EpistemicCategoryIcon category={finding.category} />
          <Chip
            size="sm"
            variant="soft"
            color={badgeColor}
            data-testid={`epistemic-badge-${finding.category}`}
            className="font-medium"
          >
            {badgeLabel}
          </Chip>
          {finding.execution_verified === true ? (
            <Chip
              size="sm"
              variant="soft"
              color="success"
              data-testid={`finding-verified-badge-${String(index)}`}
              className="text-[11px]"
            >
              已执行验证
            </Chip>
          ) : (
            <Chip
              size="sm"
              variant="soft"
              color="warning"
              data-testid={`finding-unexecuted-badge-${String(index)}`}
              className="text-[11px]"
            >
              未执行验证
            </Chip>
          )}
          <span className="font-semibold text-foreground">{finding.title}</span>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          {finding.evidence_node_id && (
            <Chip size="sm" variant="soft" className="font-mono text-[11px]">
              节点：{finding.evidence_node_id}
            </Chip>
          )}
          <Chip size="sm" variant="soft" color="default" className="text-[11px]">
            {CONFIDENCE_LABELS[finding.confidence]}
          </Chip>
        </div>
      </div>
      <p className="leading-relaxed text-foreground/90">{finding.detail}</p>
      {finding.scope_summary && (
        <p
          data-testid={`finding-scope-summary-${String(index)}`}
          className="text-[11px] leading-snug text-muted tabular-nums"
        >
          口径与范围：{finding.scope_summary}
        </p>
      )}
      {verifiedEvidence && (
        <CalculationEvidenceDetail
          evidence={verifiedEvidence}
          onLocateNode={onLocateNode}
          isWorkingPlanPreview={isWorkingPlanPreview}
          previewTaskId={previewTaskId}
          evidenceTaskId={evidenceTaskId}
          evidenceStepStatus={evidenceStepStatus}
          expectedNodeSubgraphSig={expectedNodeSubgraphSig}
          previewNodeSubgraphSig={previewNodeSubgraphSig}
          workingPlanNodeIds={workingPlanNodeIds}
          workingPlanBaseVersion={workingPlanBaseVersion}
          canvasNodeIds={canvasNodeIds}
          currentPlanDigest={currentPlanDigest}
          savedCanvasVersion={savedCanvasVersion}
          isDraftDirty={isDraftDirty}
          testIdPrefix={`finding-calc-evidence-${String(index)}`}
        />
      )}
      {showActions ? (
        <div className="mt-1 flex flex-wrap items-center gap-1.5 border-t border-separator/70 pt-2">
          {onContinueBranch && anchorNodeId ? (
            <Button
              type="button"
              size="sm"
              variant="outline"
              isDisabled={!canContinueBranch}
              data-testid={`${actionPrefix}-continue-branch-${String(index)}`}
              className="h-7 px-2 text-[11px]"
              onPress={() => {
                onContinueBranch(finding, index, anchorNodeId, anchorPort)
              }}
            >
              <GitBranch className="size-3" aria-hidden="true" />
              <span>基于此发现继续分支探索</span>
            </Button>
          ) : null}
          {onAppendToReport ? (
            <Button
              type="button"
              size="sm"
              variant="outline"
              isDisabled={!canAppendToReport}
              data-testid={`${actionPrefix}-append-report-${String(index)}`}
              className="h-7 px-2 text-[11px]"
              onPress={() => {
                onAppendToReport(finding, index, isWorkingCopyOnly)
              }}
            >
              <FilePlus2 className="size-3" aria-hidden="true" />
              <span>加入分析报告草稿</span>
            </Button>
          ) : null}
        </div>
      ) : null}
    </article>
  )
}

function BudgetProgressBar({
  label,
  used,
  limit,
  unit,
  testId,
  usedLabel = '已消耗',
  badgeText,
  badgeColor = 'warning',
  badgeTestId,
}: {
  label: string
  used: number
  limit: number
  unit: string
  testId: string
  usedLabel?: string
  badgeText?: string
  badgeColor?: 'warning' | 'success' | 'default'
  badgeTestId?: string
}) {
  const safeLimit = Math.max(1, limit)
  const pct = Math.min(100, Math.round((used / safeLimit) * 100))
  const barTone = pct >= 95 ? 'bg-danger' : pct >= 75 ? 'bg-warning' : 'bg-accent'

  return (
    <div className="grid gap-1.5 rounded-lg border border-separator bg-surface p-2.5" data-testid={testId}>
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
        <span className="font-medium text-muted">{label}</span>
        <span className="font-semibold text-foreground tabular-nums">
          {formatNumber(used)} / {formatNumber(limit)} {unit}
        </span>
      </div>
      <div
        role="progressbar"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={limit}
        aria-valuenow={used}
        className="h-1.5 w-full overflow-hidden rounded-xs bg-surface-secondary"
      >
        <div className={`h-full rounded-xs ${barTone}`} style={{ width: `${String(pct)}%` }} />
      </div>
      <div className="flex flex-wrap items-center justify-between gap-1 text-[11px] text-muted tabular-nums">
        <span>
          {usedLabel} {formatNumber(pct)}%
        </span>
        {badgeText && (
          <Chip size="sm" variant="soft" color={badgeColor} data-testid={badgeTestId} className="h-4 px-1 text-[10px]">
            {badgeText}
          </Chip>
        )}
        <span>
          剩余 {formatNumber(Math.max(0, limit - used))} {unit}
        </span>
      </div>
    </div>
  )
}

export function AutonomousExploreDrawer(props: AutonomousExploreDrawerProps) {
  if (!props.isOpen) return null
  return <AutonomousExploreContent key={`${props.canvasId}:${props.tenant ?? ''}`} {...props} />
}

function AutonomousExploreContent({
  onClose,
  canvasId,
  canvasName,
  projectId,
  tenant,
  canExecute,
  canApplyDraft,
  initialTab = 'autonomous',
  presentation = 'modal',
  streamFetcher,
  onPreviewStateChange,
  onAppliedDraft,
  onLocateNode,
  currentPlanDigest,
  savedCanvasVersion,
  isDraftDirty,
  canvasNodeIds,
  isWorkingPlanPreview,
  previewTaskId,
  previewWorkingPlanJson,
  onOpenModelAccessRecords,
  onSwitchToChatMode,
  panelWidth,
}: AutonomousExploreDrawerProps) {
  const isSide = presentation === 'side'
  const queryClient = useQueryClient()
  const [activeTab, setActiveTab] = useState<'autonomous' | 'proactive'>(initialTab)
  const [selectedTaskId, setSelectedTaskId] = useState<string>('')
  const [goalInput, setGoalInput] = useState('')
  const [maxStepsInput, setMaxStepsInput] = useState<number | null>(null)
  const [tokenBudgetInput, setTokenBudgetInput] = useState<number | null>(null)
  const [actionKind, setActionKind] = useState<string>('')
  const [stepInstruction, setStepInstruction] = useState('')
  const [proactiveGoal, setProactiveGoal] = useState('')
  const [branchModalTarget, setBranchModalTarget] = useState<BranchFromFindingTarget | null>(null)
  const [branchModalError, setBranchModalError] = useState<string | null>(null)
  const [appendReportTarget, setAppendReportTarget] = useState<AppendFindingTarget | null>(null)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [successMessage, setSuccessMessage] = useState<string | null>(null)
  const [localTaskOverride, setLocalTaskOverride] = useState<AutonomousTaskItem | null>(null)
  const [isStreaming, setIsStreaming] = useState(false)
  const [activeStreamStepNo, setActiveStreamStepNo] = useState<number | null>(null)
  const [streamStopReason, setStreamStopReason] = useState<AutonomousStreamStopReason | null>(null)
  const streamAbortRef = useRef<AbortController | null>(null)
  // 单调递增流式代次：每次暂停、终止、撤销、切换任务/画布/租户或重开新流均自增，严格丢弃一切旧流迟到帧
  const streamEpochRef = useRef(0)
  const contextGuardRef = useRef({ tenant, canvasId, selectedTaskId: '' })
  const [pendingDraftOverwrite, setPendingDraftOverwrite] = useState<{
    currentDraftRevision: string
    currentCanvasVersion: number
  } | null>(null)

  const tasksParams = useMemo(() => ({ canvas_id: canvasId, mode: 'autonomous' as const, limit: 20 }), [canvasId])
  const budgetParams = useMemo(
    () => ({ canvas_id: canvasId, ...(projectId ? { project_id: projectId } : {}) }),
    [canvasId, projectId],
  )

  const tasksQueryKey = useMemo(
    () => withTenantQueryKey(getListAnalysisAutonomousTasksQueryKey(tasksParams), tenant),
    [tasksParams, tenant],
  )
  const budgetQueryKey = useMemo(
    () => withTenantQueryKey(getGetAnalysisAutonomousBudgetQueryKey(budgetParams), tenant),
    [budgetParams, tenant],
  )
  const proactiveQueryKey = useMemo(
    () => withTenantQueryKey(getGetAnalysisProactiveInsightsQueryKey(canvasId), tenant),
    [canvasId, tenant],
  )

  const tasksQuery = useListAnalysisAutonomousTasks(tasksParams, {
    query: {
      queryKey: tasksQueryKey,
      enabled: Boolean(canvasId),
    },
  })

  const budgetQuery = useGetAnalysisAutonomousBudget(budgetParams, {
    query: {
      queryKey: budgetQueryKey,
      enabled: Boolean(canvasId),
    },
  })

  const proactiveQuery = useGetAnalysisProactiveInsights(canvasId, {
    query: {
      queryKey: proactiveQueryKey,
      enabled: Boolean(canvasId),
    },
  })

  const taskItems = useMemo(
    () => (tasksQuery.data?.status === 200 ? tasksQuery.data.data.items : []),
    [tasksQuery.data],
  )

  const effectiveTaskId = selectedTaskId || localTaskOverride?.id || taskItems[0]?.id || ''

  useEffect(() => {
    contextGuardRef.current = { tenant, canvasId, selectedTaskId: effectiveTaskId }
  }, [tenant, canvasId, effectiveTaskId])

  const invalidateActiveStream = () => {
    streamEpochRef.current += 1
    streamAbortRef.current?.abort()
    streamAbortRef.current = null
    setIsStreaming(false)
    setActiveStreamStepNo(null)
  }

  const applyTaskSnapshotIfFresh = (nextTask: AutonomousTaskItem) => {
    // 版本号单调守卫：绝不让低版本旧帧倒退覆盖已暂停/已终止/已推进的高版本任务快照
    setLocalTaskOverride((prev) => {
      if (prev && prev.id === nextTask.id && nextTask.version < prev.version) {
        return prev
      }
      return nextTask
    })
    setSelectedTaskId(nextTask.id)
    const key = withTenantQueryKey(getGetAnalysisAutonomousTaskQueryKey(nextTask.id), tenant)
    queryClient.setQueryData(key, (prev: { status?: number; data?: AutonomousTaskItem } | undefined) => {
      if (prev?.status === 200 && prev.data && prev.data.id === nextTask.id && nextTask.version < prev.data.version) {
        return prev
      }
      return {
        status: 200 as const,
        data: nextTask,
        headers: new Headers(),
      }
    })
  }

  const detailQueryKey = useMemo(
    () => withTenantQueryKey(getGetAnalysisAutonomousTaskQueryKey(effectiveTaskId), tenant),
    [effectiveTaskId, tenant],
  )

  const detailQuery = useGetAnalysisAutonomousTask(effectiveTaskId, {
    query: {
      queryKey: detailQueryKey,
      enabled: Boolean(effectiveTaskId),
    },
  })

  const activeTask: AutonomousTaskItem | null = useMemo(() => {
    const detail = detailQuery.data?.status === 200 ? detailQuery.data.data : null
    if (detail && detail.id === effectiveTaskId) {
      if (localTaskOverride && localTaskOverride.id === detail.id && localTaskOverride.version > detail.version) {
        return localTaskOverride
      }
      return detail
    }
    if (localTaskOverride && localTaskOverride.id === effectiveTaskId) {
      return localTaskOverride
    }
    return taskItems.find((item) => item.id === effectiveTaskId) ?? null
  }, [detailQuery.data, effectiveTaskId, localTaskOverride, taskItems])

  const startMutation = useStartAnalysisAutonomousTask()
  const stepMutation = useStepAnalysisAutonomousTask()
  const pauseMutation = usePauseAnalysisAutonomousTask()
  const resumeMutation = useResumeAnalysisAutonomousTask()
  const stopMutation = useStopAnalysisAutonomousTask()
  const undoMutation = useUndoAnalysisAutonomousStep()
  const applyDraftMutation = useApplyAnalysisAutonomousDraft()
  const generateProactiveMutation = useGenerateAnalysisProactiveInsights()

  const mutating =
    startMutation.isPending ||
    stepMutation.isPending ||
    pauseMutation.isPending ||
    resumeMutation.isPending ||
    stopMutation.isPending ||
    undoMutation.isPending ||
    applyDraftMutation.isPending ||
    generateProactiveMutation.isPending

  const budgetData = budgetQuery.data?.status === 200 ? budgetQuery.data.data : null
  const proactiveData = proactiveQuery.data?.status === 200 ? proactiveQuery.data.data : null
  const proactiveDisabled = Boolean(proactiveData?.disabled || budgetData?.proactive_insights_disabled)

  const syncTaskQueries = async (updatedTask?: AutonomousTaskItem) => {
    if (updatedTask) {
      applyTaskSnapshotIfFresh(updatedTask)
    }
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: tasksQueryKey }),
      queryClient.invalidateQueries({ queryKey: budgetQueryKey }),
      ...(updatedTask
        ? [
            queryClient.invalidateQueries({
              queryKey: withTenantQueryKey(getGetAnalysisAutonomousTaskQueryKey(updatedTask.id), tenant),
            }),
          ]
        : []),
    ])
  }

  const handleStartTask = async () => {
    const goal = goalInput.trim()
    if (!goal || !canExecute) return
    invalidateActiveStream()
    setStreamStopReason(null)
    setErrorMessage(null)
    setSuccessMessage(null)
    try {
      const res = await startMutation.mutateAsync({
        data: {
          canvas_id: canvasId,
          goal,
          mode: 'autonomous',
          ...(maxStepsInput != null ? { max_steps: maxStepsInput } : {}),
          ...(tokenBudgetInput != null ? { token_budget: tokenBudgetInput } : {}),
        },
      })
      if (res.status !== 200) throw new Error('启动自主探索失败')
      setGoalInput('')
      await syncTaskQueries(res.data)
      setSuccessMessage('已创建隔离工作副本探索任务（未改动正式画布）。')
    } catch (error) {
      const msg = resolveAutonomousError(error)
      if (msg) setErrorMessage(msg)
    }
  }

  const handleStepTask = async () => {
    if (!activeTask || !canExecute) return
    invalidateActiveStream()
    setStreamStopReason(null)
    setErrorMessage(null)
    setSuccessMessage(null)
    try {
      const chosenAction = (actionKind || null) as StepAutonomousTaskRequestActionKind
      const res = await stepMutation.mutateAsync({
        taskId: activeTask.id,
        data: {
          instruction: stepInstruction.trim() || null,
          action_kind: chosenAction,
        },
      })
      if (res.status !== 200) throw new Error('推进一步失败')
      setStepInstruction('')
      await syncTaskQueries(res.data)
      setSuccessMessage(`已推进至第 ${formatNumber(res.data.used_steps)} 步。`)
    } catch (error) {
      const msg = resolveAutonomousError(error)
      if (msg) setErrorMessage(msg)
    }
  }

  const handleStreamTask = async () => {
    if (!activeTask || !canExecute || isStreaming || mutating) return
    setErrorMessage(null)
    setSuccessMessage(null)
    setStreamStopReason(null)
    const epoch = ++streamEpochRef.current
    const streamTaskId = activeTask.id
    const streamTenant = tenant
    const streamCanvasId = canvasId
    const controller = new AbortController()
    streamAbortRef.current = controller
    setIsStreaming(true)
    setActiveStreamStepNo((activeTask.steps?.length ?? 0) + 1)

    const isStaleStream = () =>
      streamEpochRef.current !== epoch ||
      controller.signal.aborted ||
      contextGuardRef.current.tenant !== streamTenant ||
      contextGuardRef.current.canvasId !== streamCanvasId ||
      (contextGuardRef.current.selectedTaskId !== '' && contextGuardRef.current.selectedTaskId !== streamTaskId)

    let finalTask: AutonomousTaskItem | undefined
    try {
      const instruction = stepInstruction.trim() || null
      if (instruction) setStepInstruction('')
      await streamAutonomousTaskSteps({
        taskId: streamTaskId,
        body: instruction ? { instruction } : {},
        signal: controller.signal,
        fetchStream: streamFetcher,
        onSnapshot: (task) => {
          if (isStaleStream() || task.id !== streamTaskId) return
          finalTask = task
          applyTaskSnapshotIfFresh(task)
        },
        onStepStarted: (frame) => {
          if (isStaleStream() || frame.task_id !== streamTaskId) return
          setActiveStreamStepNo(frame.step_no)
        },
        onStepCompleted: (task, step) => {
          if (isStaleStream() || task.id !== streamTaskId) return
          finalTask = task
          applyTaskSnapshotIfFresh(task)
          setSuccessMessage(
            `已实时推进完成第 ${formatNumber(step.step_no)} 步（${ACTION_KIND_LABELS[step.action_kind] ?? step.action_kind}）。`,
          )
        },
        onDone: (stopReason, task) => {
          if (isStaleStream() || task.id !== streamTaskId) return
          finalTask = task
          setStreamStopReason(stopReason)
          setActiveStreamStepNo(null)
          applyTaskSnapshotIfFresh(task)
          if (stopReason === 'failed' || stopReason === 'conflict') {
            setErrorMessage(STREAM_STOP_REASON_LABELS[stopReason])
          } else if (stopReason !== 'clarification_required') {
            setSuccessMessage(STREAM_STOP_REASON_LABELS[stopReason])
          }
        },
        onErrorFrame: (statusCode, err, task) => {
          if (isStaleStream()) return
          if (task && task.id === streamTaskId) {
            finalTask = task
            applyTaskSnapshotIfFresh(task)
          }
          const msg = resolveAutonomousError(new ApiError(statusCode, err))
          if (msg) setErrorMessage(msg)
        },
      })
      if (!isStaleStream()) {
        await syncTaskQueries(finalTask)
      }
    } catch (error) {
      if (!isStaleStream() && !(error instanceof DOMException && error.name === 'AbortError')) {
        const msg = resolveAutonomousError(error)
        if (msg) setErrorMessage(msg)
        await syncTaskQueries(finalTask)
      }
    } finally {
      if (streamEpochRef.current === epoch) {
        if (streamAbortRef.current === controller) {
          streamAbortRef.current = null
        }
        setIsStreaming(false)
        setActiveStreamStepNo(null)
      }
    }
  }

  const handleLifecycleAction = async (kind: 'pause' | 'resume' | 'stop' | 'undo') => {
    if (!activeTask || !canExecute) return
    const targetTaskId = activeTask.id
    const prevStatus = activeTask.status
    setErrorMessage(null)
    setSuccessMessage(null)
    // 任意人工控制指令均立刻递增流代次并中止在途拉流，杜绝旧流迟到帧覆盖人工干预结果
    invalidateActiveStream()
    try {
      const res =
        kind === 'pause'
          ? await pauseMutation.mutateAsync({ taskId: targetTaskId })
          : kind === 'resume'
            ? await resumeMutation.mutateAsync({ taskId: targetTaskId })
            : kind === 'stop'
              ? await stopMutation.mutateAsync({ taskId: targetTaskId })
              : await undoMutation.mutateAsync({ taskId: targetTaskId })
      if (res.status !== 200) throw new Error('更新任务状态失败')
      setStreamStopReason(kind === 'pause' ? 'paused' : kind === 'stop' ? 'stopped' : null)
      await syncTaskQueries(res.data)
      setSuccessMessage(
        kind === 'pause'
          ? '已暂停自主探索任务，后续步骤与在途计算已停止。'
          : kind === 'resume'
            ? '已恢复自主探索任务，可继续流式或单步推进。'
            : kind === 'stop'
              ? '已终止自主探索任务，工作副本与核查轨迹已保留。'
              : prevStatus === 'completed' && res.data.status === 'paused'
                ? '已撤销完成步骤，任务已回退至暂停态，可点击「恢复」继续探索（已消耗预算不退还）。'
                : '已确定性撤销最近一步工作副本改动（已消耗预算不退还）。',
      )
    } catch (error) {
      // 若点击暂停/终止瞬间服务端已自然完成或变更状态，立即同步最新权威任务快照
      if (error instanceof ApiError && error.code === ErrorCode.OBJECT_VERSION_CONFLICT) {
        await syncTaskQueries()
      }
      const msg = resolveAutonomousError(error)
      if (msg) setErrorMessage(msg)
    }
  }

  const handleApplyDraft = async (overwriteConfirm?: {
    expectedDraftRevision: string
    expectedCanvasVersion: number
  }) => {
    if (!activeTask || !canApplyDraft) return
    setErrorMessage(null)
    setSuccessMessage(null)
    try {
      const res = await applyDraftMutation.mutateAsync({
        taskId: activeTask.id,
        data: overwriteConfirm
          ? {
              expected_canvas_version: overwriteConfirm.expectedCanvasVersion,
              expected_draft_revision: overwriteConfirm.expectedDraftRevision,
              force_overwrite_draft: false,
            }
          : {
              expected_canvas_version: activeTask.base_canvas_version,
              force_overwrite_draft: false,
            },
      })
      if (res.status !== 200) throw new Error('应用到个人草稿失败')
      setPendingDraftOverwrite(null)
      await syncTaskQueries(res.data.task)
      await onAppliedDraft?.(res.data)
      setSuccessMessage('已将工作副本写入个人草稿（正式画布未被修改），可关闭弹窗在画布中继续审阅保存。')
    } catch (error) {
      if (error instanceof ApiError && error.code === ErrorCode.OBJECT_VERSION_CONFLICT) {
        const detail =
          error.detail && typeof error.detail === 'object' ? (error.detail as Record<string, unknown>) : null
        const reason = typeof detail?.reason === 'string' ? detail.reason : null
        const currentRev = typeof detail?.current_draft_revision === 'string' ? detail.current_draft_revision : null
        const currentVer =
          typeof detail?.current_canvas_version === 'number'
            ? detail.current_canvas_version
            : activeTask.base_canvas_version
        if ((reason === 'existing_draft_confirmation_required' || reason === 'draft_revision_conflict') && currentRev) {
          setPendingDraftOverwrite({
            currentDraftRevision: currentRev,
            currentCanvasVersion: currentVer,
          })
          return
        }
      }
      setPendingDraftOverwrite(null)
      const msg = resolveAutonomousError(error)
      if (msg) setErrorMessage(msg)
    }
  }

  const handleConfirmBranchFromFinding = async (payload: {
    goal: string
    branchFromNodeId: string
    branchFromPort: string
    sourceTaskId: string
    sourceFindingIndex: number
  }) => {
    if (!canExecute) return
    invalidateActiveStream()
    setStreamStopReason(null)
    setBranchModalError(null)
    setErrorMessage(null)
    setSuccessMessage(null)
    try {
      const res = await startMutation.mutateAsync({
        data: {
          canvas_id: canvasId,
          goal: payload.goal,
          mode: 'autonomous',
          branch_from_node_id: payload.branchFromNodeId,
          branch_from_port: payload.branchFromPort,
          source_task_id: payload.sourceTaskId,
          source_finding_index: payload.sourceFindingIndex,
          ...(maxStepsInput != null ? { max_steps: maxStepsInput } : {}),
          ...(tokenBudgetInput != null ? { token_budget: tokenBudgetInput } : {}),
        },
      })
      if (res.status !== 200) throw new Error('启动基于发现的分支探索失败')
      setBranchModalTarget(null)
      setActiveTab('autonomous')
      await syncTaskQueries(res.data)
      setSuccessMessage(`已基于节点 ${payload.branchFromNodeId} 创建分支探索工作副本（保留原分支与正式画布）。`)
    } catch (error) {
      const msg = resolveAutonomousError(error)
      if (msg) setBranchModalError(msg)
    }
  }

  const handleGenerateProactive = async () => {
    if (proactiveDisabled || !canExecute) return
    setErrorMessage(null)
    setSuccessMessage(null)
    try {
      const res = await generateProactiveMutation.mutateAsync({
        canvasId,
        data: { goal: proactiveGoal.trim() || null },
      })
      if (res.status !== 200) throw new Error('生成主动洞察失败')
      queryClient.setQueryData(proactiveQueryKey, res)
      await queryClient.invalidateQueries({ queryKey: budgetQueryKey })
      setSuccessMessage(`已生成 ${formatNumber(res.data.findings?.length ?? 0)} 条认识论分级主动洞察。`)
    } catch (error) {
      const msg = resolveAutonomousError(error)
      if (msg) setErrorMessage(msg)
    }
  }

  const steps = activeTask?.steps ?? []
  const findings = activeTask?.findings ?? []
  const hasCompletedStep = steps.some((step) => step.status === 'completed')
  const previewWorkingPlanNodeIds = useMemo(() => {
    const planSource = isWorkingPlanPreview ? previewWorkingPlanJson : activeTask?.working_plan_json
    const rawNodes = (planSource as { nodes?: unknown } | undefined)?.nodes
    if (!Array.isArray(rawNodes)) return new Set<string>()
    const ids = new Set<string>()
    for (const item of rawNodes) {
      if (item && typeof item === 'object' && typeof (item as { id?: unknown }).id === 'string') {
        ids.add((item as { id: string }).id)
      }
    }
    return ids
  }, [isWorkingPlanPreview, previewWorkingPlanJson, activeTask?.working_plan_json])
  const workingPlanNodeIds = useMemo(() => {
    const rawNodes = (activeTask?.working_plan_json as { nodes?: unknown } | undefined)?.nodes
    if (!Array.isArray(rawNodes)) return new Set<string>()
    const ids = new Set<string>()
    for (const item of rawNodes) {
      if (item && typeof item === 'object' && typeof (item as { id?: unknown }).id === 'string') {
        ids.add((item as { id: string }).id)
      }
    }
    return ids
  }, [activeTask?.working_plan_json])
  const workingPlanNodes = workingPlanNodeIds.size

  const displayUsedSteps = activeTask ? activeTask.used_steps : (budgetData?.personal_used_steps ?? 0)
  const displayMaxSteps = activeTask ? activeTask.max_steps : (budgetData?.max_steps_limit ?? 10)
  const displayUsedTokens = activeTask ? activeTask.used_tokens : (budgetData?.personal_used_tokens ?? 0)
  const displayTokenBudget = activeTask ? activeTask.token_budget : (budgetData?.token_budget_limit ?? 20_000)
  const displayCostMicroUsd = activeTask
    ? activeTask.estimated_cost_micro_usd
    : (budgetData?.personal_estimated_cost_micro_usd ?? 0)
  const tokensIsEstimated = activeTask
    ? (activeTask.tokens_is_estimated ?? false)
    : (budgetData?.tokens_is_estimated ?? false)
  const displayActualCostCny = activeTask
    ? activeTask.actual_cost_cny
    : (budgetData?.personal_actual_cost_cny ?? '0.000000')

  const controlsRef = useRef<AutonomousLivePreviewControls>({
    startStream: () => undefined,
    pause: () => undefined,
    resume: () => undefined,
    stop: () => undefined,
    undo: () => undefined,
    applyDraft: () => undefined,
  })
  useEffect(() => {
    controlsRef.current = {
      startStream: () => {
        void handleStreamTask()
      },
      pause: () => {
        void handleLifecycleAction('pause')
      },
      resume: () => {
        void handleLifecycleAction('resume')
      },
      stop: () => {
        void handleLifecycleAction('stop')
      },
      undo: () => {
        void handleLifecycleAction('undo')
      },
      applyDraft: () => {
        void handleApplyDraft()
      },
    }
  })

  const stableControls = useMemo<AutonomousLivePreviewControls>(
    () => ({
      startStream: () => {
        controlsRef.current.startStream()
      },
      pause: () => {
        controlsRef.current.pause()
      },
      resume: () => {
        controlsRef.current.resume()
      },
      stop: () => {
        controlsRef.current.stop()
      },
      undo: () => {
        controlsRef.current.undo()
      },
      applyDraft: () => {
        controlsRef.current.applyDraft()
      },
    }),
    [],
  )

  // 切换画布/租户或关闭工作台时立即自增流代次、中止在途流、清空旧任务覆写并释放画布预览状态
  useEffect(() => {
    return () => {
      streamEpochRef.current += 1
      streamAbortRef.current?.abort()
      streamAbortRef.current = null
      setLocalTaskOverride(null)
      setSelectedTaskId('')
      setIsStreaming(false)
      setActiveStreamStepNo(null)
      setStreamStopReason(null)
      onPreviewStateChange?.(null)
    }
  }, [canvasId, tenant, onPreviewStateChange])

  // 将当前任务、流式执行状态与人工控制句柄实时同步给画布工作副本预览层
  useEffect(() => {
    if (!onPreviewStateChange) return
    if (!activeTask || activeTab !== 'autonomous') {
      onPreviewStateChange(null)
      return
    }
    onPreviewStateChange({
      task: activeTask,
      streaming: isStreaming,
      activeStepNo: activeStreamStepNo,
      stopReason: streamStopReason,
      mutating,
      canExecute,
      canApplyDraft,
      hasCompletedStep,
      controls: stableControls,
    })
  }, [
    activeTask,
    activeTab,
    isStreaming,
    activeStreamStepNo,
    streamStopReason,
    mutating,
    canExecute,
    canApplyDraft,
    hasCompletedStep,
    stableControls,
    onPreviewStateChange,
  ])

  // 侧边停靠模式支持 Escape 快捷关闭（流式、写操作或二级弹窗打开时不误关）
  useEffect(() => {
    if (!isSide) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !mutating && !isStreaming && !branchModalTarget && !appendReportTarget) {
        event.stopPropagation()
        onClose()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [isSide, mutating, isStreaming, branchModalTarget, appendReportTarget, onClose])

  const refreshAll = () => {
    void Promise.all([
      tasksQuery.refetch(),
      budgetQuery.refetch(),
      proactiveQuery.refetch(),
      effectiveTaskId ? detailQuery.refetch() : Promise.resolve(),
    ])
  }

  const bodyContent = (
    <div className="grid min-w-0 gap-3.5">
      <Tabs
        aria-label="探索与洞察模式"
        selectedKey={activeTab}
        onSelectionChange={(key) => {
          if (key === 'autonomous' || key === 'proactive') {
            setActiveTab(key)
            setErrorMessage(null)
            setSuccessMessage(null)
          }
        }}
      >
        <Tabs.ListContainer>
          <Tabs.List aria-label="切换自主探索或主动洞察">
            <Tabs.Tab id="autonomous" data-testid="tab-autonomous-explore" className="gap-1.5 text-xs">
              <Compass className="size-3.5" aria-hidden="true" />
              自主探索
              <Tabs.Indicator />
            </Tabs.Tab>
            <Tabs.Tab id="proactive" data-testid="tab-proactive-insights" className="gap-1.5 text-xs">
              <Sparkles className="size-3.5" aria-hidden="true" />
              主动洞察
              {proactiveDisabled && (
                <Chip size="sm" variant="soft" color="default" className="h-4 px-1 text-[10px]">
                  已关闭
                </Chip>
              )}
              <Tabs.Indicator />
            </Tabs.Tab>
          </Tabs.List>
        </Tabs.ListContainer>
      </Tabs>

      {errorMessage && (
        <Alert status="danger" role="alert" data-testid="autonomous-error-alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>操作未完成</Alert.Title>
            <Alert.Description>{errorMessage}</Alert.Description>
          </Alert.Content>
        </Alert>
      )}

      {successMessage && (
        <Alert status="success" data-testid="autonomous-success-alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>已更新</Alert.Title>
            <Alert.Description>{successMessage}</Alert.Description>
          </Alert.Content>
        </Alert>
      )}

      {activeTab === 'autonomous' ? (
        <div className="grid min-w-0 gap-4" data-testid="autonomous-explore-panel">
          <Alert status="accent" data-testid="autonomous-isolation-notice">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>仅在隔离工作副本中探索，绝不直接改动正式画布</Alert.Title>
              <Alert.Description>
                每次步进均记录工作副本前后快照并受任务预算、租户上限与平台月度额度三重约束，按网关实测 Token
                与模型单价核算；可执行工作副本节点将通过隔离分析引擎按实时权限试算并产出已验证统计发现，探索过程实时预览在左侧画布，须确认后手动「应用到个人草稿」保存。
              </Alert.Description>
            </Alert.Content>
          </Alert>

          {/* 顶部预算进度面板 */}
          <section
            aria-label="预算与成本监控"
            data-testid="autonomous-budget-panel"
            className={isSide ? 'grid grid-cols-1 gap-2' : 'grid grid-cols-1 gap-2.5 sm:grid-cols-3'}
          >
            <BudgetProgressBar
              label={activeTask ? '当前任务步数预算' : '个人已用步数 / 租户上限'}
              used={displayUsedSteps}
              limit={displayMaxSteps}
              unit="步"
              testId="budget-steps-progress"
            />
            <BudgetProgressBar
              label={
                tokensIsEstimated
                  ? activeTask
                    ? '当前任务估算 Token 预算'
                    : '个人估算 Token / 租户上限'
                  : activeTask
                    ? '当前任务真实 Token 预算'
                    : '个人已用 Token / 租户上限'
              }
              used={displayUsedTokens}
              limit={displayTokenBudget}
              unit="Token"
              testId="budget-tokens-progress"
              usedLabel={tokensIsEstimated ? '估算已用' : '已消耗'}
              badgeText={tokensIsEstimated ? '估算值（非实际消费）' : '网关真实计量'}
              badgeColor={tokensIsEstimated ? 'warning' : 'success'}
              badgeTestId={tokensIsEstimated ? 'budget-tokens-estimated-badge' : 'budget-tokens-actual-badge'}
            />
            <div
              className="grid gap-1.5 rounded-lg border border-separator bg-surface p-2.5 text-xs"
              data-testid="budget-cost-card"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="font-medium text-muted">
                  {tokensIsEstimated ? '预估成本（历史估算）' : '实际核算成本（CNY）'}
                </span>
                <span
                  className="font-semibold text-foreground tabular-nums"
                  data-testid={tokensIsEstimated ? 'budget-estimated-cost-value' : 'budget-actual-cost-value'}
                >
                  {tokensIsEstimated ? formatMicroUsd(displayCostMicroUsd) : formatCnyCost(displayActualCostCny)}
                </span>
              </div>
              <div className="text-[11px] text-muted">
                {activeTask ? (
                  <span>
                    外发上限：
                    <strong className="font-medium text-foreground">
                      {MODEL_ACCESS_LABELS[activeTask.model_access_level_ceiling]}
                    </strong>
                  </span>
                ) : budgetData ? (
                  <span className="tabular-nums">
                    {tokensIsEstimated
                      ? `租户累计 ${formatNumber(budgetData.total_tasks)} 个任务 · 估算 ${formatMicroUsd(budgetData.total_estimated_cost_micro_usd)}`
                      : `租户累计 ${formatNumber(budgetData.total_tasks)} 个任务 · 实耗 ${formatCnyCost(budgetData.total_actual_cost_cny)}`}
                  </span>
                ) : (
                  <span>等待加载预算策略…</span>
                )}
              </div>
              {budgetData && (
                <div className="text-[11px] text-muted tabular-nums">
                  单任务租户上限：{formatNumber(budgetData.max_steps_limit)} 步 /{' '}
                  {formatNumber(budgetData.token_budget_limit)} Token
                  {(budgetData.legacy_estimated_tasks ?? 0) > 0 && !tokensIsEstimated
                    ? ` · 另含 ${formatNumber(budgetData.legacy_estimated_tasks ?? 0)} 个历史估算任务`
                    : ''}
                </div>
              )}
            </div>
          </section>

          {/* 启动新探索任务表单 */}
          <section
            aria-label="发起新的自主探索任务"
            data-testid="autonomous-start-form"
            className="grid gap-2.5 rounded-lg border border-separator bg-surface-secondary/35 p-3 text-xs"
          >
            <div className="flex items-center justify-between gap-2">
              <span className="font-semibold text-foreground">启动新的有界探索任务</span>
              {!canExecute && (
                <Chip size="sm" variant="soft" color="warning">
                  仅只读查看（需执行权限）
                </Chip>
              )}
            </div>
            <TextArea
              aria-label="探索目标"
              data-testid="autonomous-goal-input"
              rows={2}
              maxLength={1000}
              disabled={!canExecute || mutating}
              placeholder="输入希望 AI 在工作副本中核查的分析目标，例如：自动排查各部门指标异常并评估未来 3 期趋势…"
              value={goalInput}
              onChange={(e) => {
                setGoalInput(e.target.value)
              }}
            />
            <div
              className={
                isSide ? 'grid grid-cols-2 gap-2' : 'grid grid-cols-1 gap-2 sm:grid-cols-[140px_180px_1fr] sm:items-end'
              }
            >
              <ProNumberInput
                label="步数上限（可选）"
                size="sm"
                min={1}
                max={budgetData?.max_steps_limit ?? 20}
                step={1}
                placeholder={budgetData ? `默认 ${formatNumber(budgetData.max_steps_limit)}` : '租户默认'}
                disabled={!canExecute || mutating || isStreaming}
                value={maxStepsInput}
                onChange={setMaxStepsInput}
              />
              <ProNumberInput
                label="Token 预算（可选）"
                size="sm"
                min={1000}
                max={budgetData?.token_budget_limit ?? 200_000}
                step={1000}
                placeholder={budgetData ? `默认 ${formatNumber(budgetData.token_budget_limit)}` : '租户默认'}
                disabled={!canExecute || mutating || isStreaming}
                value={tokenBudgetInput}
                onChange={setTokenBudgetInput}
              />
              <div className={isSide ? 'col-span-2 flex justify-end' : 'flex justify-end'}>
                <Button
                  size="sm"
                  variant="primary"
                  data-testid="start-autonomous-task-btn"
                  isDisabled={!canExecute || mutating || isStreaming || !goalInput.trim()}
                  isPending={startMutation.isPending}
                  onPress={() => {
                    void handleStartTask()
                  }}
                >
                  <Compass className="size-3.5" aria-hidden="true" />
                  启动自主探索
                </Button>
              </div>
            </div>
          </section>

          {/* 任务切换列表 */}
          {taskItems.length > 0 && (
            <section aria-label="当前画布探索任务历史" data-testid="autonomous-task-list" className="grid gap-1.5">
              <span className="text-xs font-medium text-muted">
                本画布探索任务（{formatNumber(taskItems.length)} 个）
              </span>
              <div className="flex flex-wrap gap-1.5">
                {taskItems.map((item) => {
                  const statusMeta = TASK_STATUS_META[item.status]
                  const selected = item.id === activeTask?.id
                  return (
                    <Button
                      key={item.id}
                      size="sm"
                      variant={selected ? 'secondary' : 'outline'}
                      aria-pressed={selected}
                      className="h-auto max-w-full gap-1.5 py-1 text-xs"
                      onPress={() => {
                        if (item.id !== activeTask?.id) {
                          invalidateActiveStream()
                          setStreamStopReason(null)
                          setPendingDraftOverwrite(null)
                          setErrorMessage(null)
                          setSuccessMessage(null)
                        }
                        setSelectedTaskId(item.id)
                        setLocalTaskOverride(null)
                      }}
                    >
                      <span className="max-w-[180px] truncate">{item.goal}</span>
                      <Chip size="sm" variant="soft" color={statusMeta.color} className="h-4 px-1 text-[10px]">
                        {statusMeta.label}
                      </Chip>
                      <span className="text-[11px] text-muted tabular-nums">
                        {formatNumber(item.used_steps)}/{formatNumber(item.max_steps)}
                      </span>
                    </Button>
                  )
                })}
              </div>
            </section>
          )}

          {/* 当前任务工作台 */}
          {tasksQuery.isLoading && !activeTask ? (
            <div className="flex items-center justify-center gap-2 py-8 text-xs text-muted">
              <Spinner size="sm" />
              <span>正在加载自主探索任务…</span>
            </div>
          ) : !activeTask ? (
            <div className="rounded-lg border border-separator bg-surface-secondary/30 p-6 text-center text-xs text-muted">
              当前画布尚无自主探索任务。请在上方输入分析目标启动隔离工作副本探索。
            </div>
          ) : (
            <div className="grid min-w-0 gap-3.5" data-testid="autonomous-active-task">
              <div className="grid gap-2.5 rounded-lg border border-separator bg-surface p-3 text-xs">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-semibold text-foreground">{activeTask.goal}</span>
                      <Chip
                        size="sm"
                        variant="soft"
                        color={TASK_STATUS_META[activeTask.status].color}
                        data-testid="autonomous-task-status-chip"
                      >
                        {TASK_STATUS_META[activeTask.status].label}
                      </Chip>
                      {activeTask.nodes_executed === true ? (
                        <Chip size="sm" variant="soft" color="success" data-testid="autonomous-executed-badge">
                          已隔离执行验证
                        </Chip>
                      ) : (
                        <Chip size="sm" variant="soft" color="warning" data-testid="autonomous-unexecuted-badge">
                          节点尚未执行
                        </Chip>
                      )}
                      {tokensIsEstimated ? (
                        <Chip size="sm" variant="soft" color="default" data-testid="autonomous-estimated-tokens-badge">
                          历史估算任务
                        </Chip>
                      ) : (
                        <Chip size="sm" variant="soft" color="success" data-testid="autonomous-actual-tokens-badge">
                          网关真实计量
                        </Chip>
                      )}
                      {activeTask.applied_to_draft && (
                        <Chip size="sm" variant="soft" color="success" data-testid="autonomous-applied-draft-badge">
                          已应用到个人草稿
                        </Chip>
                      )}
                    </div>
                    <p className="mt-1 text-[11px] text-muted tabular-nums">
                      基线画布 v{formatNumber(activeTask.base_canvas_version)} · 工作副本{' '}
                      {formatNumber(workingPlanNodes)} 个节点 · 更新于 {formatDateTimeMinute(activeTask.updated_at)}
                    </p>
                  </div>
                </div>

                {/* 流式推进实时状态横条 */}
                {isStreaming && (
                  <div
                    role="status"
                    aria-live="polite"
                    data-testid="autonomous-streaming-step-banner"
                    className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-accent-border bg-accent-soft/55 px-2.5 py-2 text-xs text-accent-soft-foreground"
                  >
                    <span className="flex items-center gap-1.5 font-medium tabular-nums">
                      <Spinner size="sm" />
                      正在实时流式推进第 {formatNumber(activeStreamStepNo ?? activeTask.used_steps + 1)} 步（共上限{' '}
                      {formatNumber(activeTask.max_steps)} 步）…
                    </span>
                    <span className="text-[11px] opacity-90">可随时点击下方「暂停」或「终止」即时接管</span>
                  </div>
                )}

                {/* 步进推进控制条 */}
                {activeTask.status === 'running' && (
                  <div
                    className={
                      isSide
                        ? 'grid grid-cols-1 gap-2 rounded-md border border-separator/80 bg-surface-secondary/40 p-2.5'
                        : 'grid grid-cols-1 gap-2 rounded-md border border-separator/80 bg-surface-secondary/40 p-2.5 sm:grid-cols-[200px_minmax(0,1fr)_auto] sm:items-end'
                    }
                  >
                    <ProSelect
                      label="探索动作（单步时生效）"
                      size="sm"
                      disabled={!canExecute || mutating || isStreaming}
                      value={actionKind}
                      options={STEP_ACTION_OPTIONS}
                      data-testid="autonomous-action-select"
                      onChange={setActionKind}
                    />
                    <label className="grid gap-1">
                      <span className="font-medium text-foreground">步骤补充指令（可选）</span>
                      <Input
                        aria-label="步骤补充指令"
                        maxLength={300}
                        disabled={!canExecute || mutating || isStreaming}
                        placeholder="例如：重点核查华东区域异常波动"
                        value={stepInstruction}
                        onChange={(e) => {
                          setStepInstruction(e.target.value)
                        }}
                      />
                    </label>
                    <div className="flex flex-wrap items-center justify-end gap-1.5">
                      <Button
                        size="sm"
                        variant="primary"
                        data-testid="stream-autonomous-task-btn"
                        isDisabled={!canExecute || mutating || isStreaming || activeTask.remaining_steps <= 0}
                        isPending={isStreaming}
                        onPress={() => {
                          void handleStreamTask()
                        }}
                      >
                        <Radio className="size-3.5" aria-hidden="true" />
                        流式连续探索
                      </Button>
                      <Button
                        size="sm"
                        variant="outline"
                        data-testid="step-autonomous-task-btn"
                        isDisabled={!canExecute || mutating || isStreaming || activeTask.remaining_steps <= 0}
                        isPending={stepMutation.isPending}
                        onPress={() => {
                          void handleStepTask()
                        }}
                      >
                        <StepForward className="size-3.5" aria-hidden="true" />
                        推进一步
                      </Button>
                    </div>
                  </div>
                )}

                {/* 任务生命周期控制按钮（流式推进期间暂停与终止始终保持可即时点击） */}
                <div className="flex flex-wrap items-center gap-1.5">
                  {activeTask.status === 'running' && (
                    <Button
                      size="sm"
                      variant="outline"
                      data-testid="pause-autonomous-task-btn"
                      isDisabled={!canExecute || mutating}
                      isPending={pauseMutation.isPending}
                      onPress={() => {
                        void handleLifecycleAction('pause')
                      }}
                    >
                      <Pause className="size-3.5" aria-hidden="true" />
                      暂停
                    </Button>
                  )}
                  {activeTask.status === 'paused' && (
                    <Button
                      size="sm"
                      variant="primary"
                      data-testid="resume-autonomous-task-btn"
                      isDisabled={!canExecute || mutating || isStreaming}
                      isPending={resumeMutation.isPending}
                      onPress={() => {
                        void handleLifecycleAction('resume')
                      }}
                    >
                      <Play className="size-3.5" aria-hidden="true" />
                      恢复
                    </Button>
                  )}
                  {(activeTask.status === 'running' || activeTask.status === 'paused') && (
                    <Button
                      size="sm"
                      variant="danger-soft"
                      data-testid="stop-autonomous-task-btn"
                      isDisabled={!canExecute || mutating}
                      isPending={stopMutation.isPending}
                      onPress={() => {
                        void handleLifecycleAction('stop')
                      }}
                    >
                      <Square className="size-3" aria-hidden="true" />
                      终止
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant="outline"
                    data-testid="undo-autonomous-step-btn"
                    isDisabled={!canExecute || mutating || isStreaming || !hasCompletedStep}
                    isPending={undoMutation.isPending}
                    onPress={() => {
                      void handleLifecycleAction('undo')
                    }}
                  >
                    <RotateCcw className="size-3.5" aria-hidden="true" />
                    单步撤销
                  </Button>
                  <Button
                    size="sm"
                    variant="secondary"
                    className="ms-auto"
                    data-testid="apply-autonomous-draft-btn"
                    isDisabled={!canApplyDraft || mutating || isStreaming}
                    isPending={applyDraftMutation.isPending}
                    onPress={() => {
                      void handleApplyDraft()
                    }}
                  >
                    <FileCheck2 className="size-3.5" aria-hidden="true" />
                    应用到个人草稿
                  </Button>
                </div>

                {pendingDraftOverwrite && (
                  <div
                    data-testid="confirm-overwrite-draft-banner"
                    className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-warning-border bg-warning-soft/40 p-2.5 text-xs"
                  >
                    <span className="text-foreground">
                      当前画布已存在未保存的个人草稿，确认使用本探索工作副本覆盖现有草稿吗？
                    </span>
                    <div className="flex items-center gap-1.5">
                      <Button
                        size="sm"
                        variant="ghost"
                        isDisabled={mutating}
                        onPress={() => {
                          setPendingDraftOverwrite(null)
                        }}
                      >
                        取消
                      </Button>
                      <Button
                        size="sm"
                        variant="primary"
                        data-testid="confirm-overwrite-draft-btn"
                        isDisabled={mutating}
                        isPending={applyDraftMutation.isPending}
                        onPress={() => {
                          void handleApplyDraft({
                            expectedDraftRevision: pendingDraftOverwrite.currentDraftRevision,
                            expectedCanvasVersion: pendingDraftOverwrite.currentCanvasVersion,
                          })
                        }}
                      >
                        确认覆盖个人草稿
                      </Button>
                    </div>
                  </div>
                )}

                <p className="flex items-center gap-1.5 text-[11px] text-muted" data-testid="undo-budget-notice">
                  <ShieldAlert className="size-3.5 shrink-0 text-warning-soft-foreground" aria-hidden="true" />
                  <span>确定性单步撤销将还原最近一步工作副本改动，但不会退还已消耗的步数与 Token 预算。</span>
                </p>
              </div>

              {/* 步骤轨迹 */}
              <section aria-label="探索步骤轨迹" data-testid="autonomous-steps-list" className="grid gap-2">
                <h3 className="text-xs font-semibold text-foreground">
                  步骤轨迹（共 {formatNumber(steps.length)} 步）
                </h3>
                {steps.length === 0 ? (
                  <p className="rounded-md border border-separator bg-surface-secondary/30 p-3 text-xs text-muted">
                    尚未执行步进。点击上方「推进一步」开始在隔离工作副本中演进分析流程。
                  </p>
                ) : (
                  <ol className="grid gap-1.5">
                    {steps.map((step) => {
                      const stMeta = STEP_STATUS_META[step.status]
                      const actionLabel = ACTION_KIND_LABELS[step.action_kind] ?? step.action_kind
                      return (
                        <li
                          key={step.id}
                          data-testid={`autonomous-step-item-${String(step.step_no)}`}
                          className="grid gap-1 rounded-md border border-separator bg-surface p-2.5 text-xs"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span className="font-semibold text-foreground tabular-nums">
                                第 {formatNumber(step.step_no)} 步
                              </span>
                              <Chip size="sm" variant="soft" color="accent">
                                {actionLabel}
                              </Chip>
                              <Chip size="sm" variant="soft" color={stMeta.color}>
                                {stMeta.label}
                              </Chip>
                              {step.decision_source === 'model' && (
                                <Chip
                                  size="sm"
                                  variant="soft"
                                  color="default"
                                  data-testid={`autonomous-step-model-${String(step.step_no)}`}
                                  className="font-mono text-[11px]"
                                >
                                  模型：{step.model_name ?? '核准模型'}
                                </Chip>
                              )}
                              {step.effective_model_access_level && (
                                <Chip
                                  size="sm"
                                  variant="soft"
                                  color={
                                    step.effective_model_access_level === 'sample' ||
                                    step.effective_model_access_level === 'detail'
                                      ? 'warning'
                                      : step.effective_model_access_level === 'summary'
                                        ? 'accent'
                                        : 'default'
                                  }
                                  data-testid={`autonomous-step-model-tier-${String(step.step_no)}`}
                                  className="text-[11px]"
                                >
                                  档位：{MODEL_ACCESS_LABELS[step.effective_model_access_level]}
                                  {step.data_scope_kind ? ` · ${dataScopeKindLabel(step.data_scope_kind)}` : ''}
                                </Chip>
                              )}
                              {step.nodes_executed === true ? (
                                <Chip
                                  size="sm"
                                  variant="soft"
                                  color="success"
                                  data-testid={`autonomous-step-executed-${String(step.step_no)}`}
                                >
                                  已执行验证
                                </Chip>
                              ) : (
                                <Chip
                                  size="sm"
                                  variant="soft"
                                  color={step.execution_status === 'failed' ? 'danger' : 'warning'}
                                  data-testid={`autonomous-step-unexecuted-${String(step.step_no)}`}
                                >
                                  {step.execution_status === 'failed'
                                    ? '执行失败未验证'
                                    : step.execution_status === 'cancelled'
                                      ? '执行已取消'
                                      : step.execution_status === 'skipped_temp_excel_no_runtime_input'
                                        ? '临时表未执行'
                                        : step.execution_status === 'skipped_no_execute_permission'
                                          ? '无执行权限未执行'
                                          : step.execution_status === 'skipped_unconfirmed_code'
                                            ? '未确认代码未执行'
                                            : '仅配置未执行'}
                                </Chip>
                              )}
                            </div>
                            <span
                              className="text-[11px] text-muted tabular-nums"
                              data-testid={`autonomous-step-tokens-${String(step.step_no)}`}
                            >
                              {(step.tokens_is_estimated ?? false)
                                ? `估算 ${formatNumber(step.tokens_used)} Token（历史估算）`
                                : `实际消耗 ${formatNumber(step.tokens_used)} Token（输入 ${formatNumber(step.input_tokens ?? 0)} / 输出 ${formatNumber(step.output_tokens ?? 0)}${step.actual_cost_cny != null ? ` · ${formatCnyCost(step.actual_cost_cny)}` : ''}）`}{' '}
                              · {formatDateTimeMinute(step.created_at)}
                            </span>
                          </div>
                          <p className="text-foreground/90">{step.summary}</p>
                          {step.execution_summary && (
                            <p
                              data-testid={`autonomous-step-exec-summary-${String(step.step_no)}`}
                              className="rounded-sm border border-success-border/60 bg-success-soft/25 px-2 py-1 text-[11px] leading-relaxed text-foreground/90 tabular-nums"
                            >
                              实测指标摘要：{step.execution_summary}
                            </p>
                          )}
                          {step.sample_limitation && (
                            <p
                              data-testid={`autonomous-step-sample-limitation-${String(step.step_no)}`}
                              className="rounded-sm border border-warning-border bg-warning-soft/50 px-2 py-1 text-[11px] leading-relaxed text-warning-soft-foreground"
                            >
                              采样与档位局限：{step.sample_limitation}
                            </p>
                          )}
                          {step.decision_rationale && (
                            <p
                              data-testid={`autonomous-step-rationale-${String(step.step_no)}`}
                              className="rounded-sm bg-surface-secondary/45 px-2 py-1 text-[11px] leading-relaxed text-muted"
                            >
                              决策理由：{step.decision_rationale}
                            </p>
                          )}
                        </li>
                      )
                    })}
                  </ol>
                )}
              </section>

              {/* 认识论五类分级发现卡片 */}
              <section aria-label="认识论分级发现" data-testid="autonomous-findings-list" className="grid gap-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-xs font-semibold text-foreground">
                    认识论分级发现（{formatNumber(findings.length)} 条）
                  </h3>
                  <span className="text-[11px] text-muted">
                    强制区分客观事实、统计发现、待验假设、行动建议与方法局限
                  </span>
                </div>
                {findings.length === 0 ? (
                  <p className="rounded-md border border-separator bg-surface-secondary/30 p-3 text-xs text-muted">
                    暂无分级发现，推进探索步骤后将自动沉淀结构化认识论卡片。
                  </p>
                ) : (
                  <div className="grid gap-2">
                    {findings.map((finding, idx) => {
                      const ev = finding.execution_verified === true ? finding.calculation_evidence : null
                      const matchingStep = ev
                        ? steps.find((s) => s.execution_run_id === ev.run_id && s.task_id === activeTask.id)
                        : undefined
                      const expectedSig =
                        ev && matchingStep
                          ? computeNodeSubgraphSignature(matchingStep.plan_after_json, ev.node_id)
                          : null
                      const previewSig =
                        ev && isWorkingPlanPreview
                          ? computeNodeSubgraphSignature(previewWorkingPlanJson, ev.node_id)
                          : null
                      return (
                        <EpistemicFindingCard
                          key={`${finding.category}-${finding.title}-${String(idx)}`}
                          finding={finding}
                          index={idx}
                          onLocateNode={onLocateNode}
                          isWorkingPlanPreview={isWorkingPlanPreview}
                          previewTaskId={previewTaskId}
                          evidenceTaskId={activeTask.id}
                          evidenceStepStatus={matchingStep?.status ?? null}
                          expectedNodeSubgraphSig={expectedSig}
                          previewNodeSubgraphSig={previewSig}
                          workingPlanNodeIds={previewWorkingPlanNodeIds}
                          workingPlanBaseVersion={activeTask.base_canvas_version}
                          canvasNodeIds={canvasNodeIds}
                          currentPlanDigest={currentPlanDigest}
                          savedCanvasVersion={savedCanvasVersion}
                          isDraftDirty={isDraftDirty}
                          actionPrefix="autonomous-finding"
                          canContinueBranch={canExecute && !mutating && !isStreaming}
                          onContinueBranch={(item, findingIndex, anchorNodeId, anchorPort) => {
                            setBranchModalError(null)
                            setBranchModalTarget({
                              finding: item,
                              findingIndex,
                              sourceTaskId: activeTask.id,
                              anchorNodeId,
                              anchorPort,
                            })
                          }}
                          canAppendToReport={Boolean(activeTask.id)}
                          onAppendToReport={(item, findingIndex, isWorkingCopyOnly) => {
                            setAppendReportTarget({
                              finding: item,
                              findingIndex,
                              sourceTaskId: activeTask.id,
                              isWorkingCopyOnly,
                            })
                          }}
                        />
                      )
                    })}
                  </div>
                )}
              </section>
            </div>
          )}
        </div>
      ) : (
        <div className="grid min-w-0 gap-4" data-testid="proactive-insights-panel">
          {proactiveQuery.isLoading ? (
            <div className="flex items-center justify-center gap-2 py-8 text-xs text-muted">
              <Spinner size="sm" />
              <span>正在检查租户主动洞察策略…</span>
            </div>
          ) : proactiveDisabled ? (
            <div
              data-testid="proactive-insights-disabled"
              className="grid justify-items-center gap-3 rounded-lg border border-separator bg-surface-secondary/40 px-6 py-8 text-center text-xs"
            >
              <div className="flex size-10 items-center justify-center rounded-md border border-separator bg-surface text-muted">
                <Lock className="size-5" aria-hidden="true" />
              </div>
              <div className="grid gap-1">
                <h3 className="text-sm font-semibold text-foreground">当前租户已关闭主动洞察功能</h3>
                <p className="max-w-md leading-relaxed text-muted">
                  管理员已在租户策略中关闭主动分析洞察；关闭期间不会后台消耗预算或主动推送洞察。如需开启，请联系租户管理员调整策略。
                </p>
              </div>
              <Button size="sm" variant="outline" isDisabled data-testid="generate-proactive-insights-btn">
                <Sparkles className="size-3.5" aria-hidden="true" />
                生成主动洞察（已关闭）
              </Button>
            </div>
          ) : (
            <>
              <section className="grid gap-2.5 rounded-lg border border-separator bg-surface-secondary/35 p-3 text-xs">
                <p className="text-muted">
                  基于当前已保存画布结构执行一次性受控巡检，输出严格按认识论五类分级的洞察卡片，绝不修改正式画布。
                </p>
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-end">
                  <label className="grid gap-1">
                    <span className="font-medium text-foreground">洞察关注主题（可选）</span>
                    <Input
                      aria-label="洞察关注主题"
                      maxLength={300}
                      disabled={!canExecute || mutating}
                      placeholder="留空按画布当前结构执行默认巡检…"
                      value={proactiveGoal}
                      onChange={(e) => {
                        setProactiveGoal(e.target.value)
                      }}
                    />
                  </label>
                  <Button
                    size="sm"
                    variant="primary"
                    data-testid="generate-proactive-insights-btn"
                    isDisabled={!canExecute || mutating}
                    isPending={generateProactiveMutation.isPending}
                    onPress={() => {
                      void handleGenerateProactive()
                    }}
                  >
                    <Sparkles className="size-3.5" aria-hidden="true" />
                    生成主动洞察
                  </Button>
                </div>
              </section>

              <section aria-label="主动洞察分级发现" data-testid="proactive-findings-list" className="grid gap-2">
                {(proactiveData?.findings?.length ?? 0) === 0 ? (
                  <p className="rounded-md border border-separator bg-surface-secondary/30 p-6 text-center text-xs text-muted">
                    当前画布暂无已生成的主动洞察，点击上方「生成主动洞察」即可按认识论五类生成巡检结论。
                  </p>
                ) : (
                  <div className="grid gap-2">
                    {(proactiveData?.findings ?? []).map((finding, idx) => (
                      <EpistemicFindingCard
                        key={`proactive-${finding.category}-${finding.title}-${String(idx)}`}
                        finding={finding}
                        index={idx}
                        onLocateNode={onLocateNode}
                        canvasNodeIds={canvasNodeIds}
                        currentPlanDigest={currentPlanDigest}
                        savedCanvasVersion={savedCanvasVersion}
                        isDraftDirty={isDraftDirty}
                        actionPrefix="proactive-finding"
                        canContinueBranch={canExecute && !mutating && !isStreaming && Boolean(proactiveData?.task_id)}
                        onContinueBranch={
                          proactiveData?.task_id
                            ? (item, findingIndex, anchorNodeId, anchorPort) => {
                                setBranchModalError(null)
                                setBranchModalTarget({
                                  finding: item,
                                  findingIndex,
                                  sourceTaskId: proactiveData.task_id ?? '',
                                  anchorNodeId,
                                  anchorPort,
                                })
                              }
                            : undefined
                        }
                        canAppendToReport={Boolean(proactiveData?.task_id)}
                        onAppendToReport={
                          proactiveData?.task_id
                            ? (item, findingIndex, isWorkingCopyOnly) => {
                                setAppendReportTarget({
                                  finding: item,
                                  findingIndex,
                                  sourceTaskId: proactiveData.task_id ?? '',
                                  isWorkingCopyOnly,
                                })
                              }
                            : undefined
                        }
                      />
                    ))}
                  </div>
                )}
              </section>
            </>
          )}
        </div>
      )}
    </div>
  )

  const findingActionModals = (
    <>
      <BranchFromFindingModal
        isOpen={Boolean(branchModalTarget)}
        target={branchModalTarget}
        isPending={startMutation.isPending}
        errorMessage={branchModalError}
        onClose={() => {
          setBranchModalTarget(null)
          setBranchModalError(null)
        }}
        onConfirm={(payload) => {
          void handleConfirmBranchFromFinding(payload)
        }}
      />
      <AppendFindingToReportModal
        isOpen={Boolean(appendReportTarget)}
        canvasId={canvasId}
        tenant={tenant}
        target={appendReportTarget}
        onClose={() => {
          setAppendReportTarget(null)
        }}
        onAppended={(res) => {
          setSuccessMessage(
            res.created_new
              ? `已新建分析报告「${res.report_title}」并写入该发现。`
              : `已将该发现追加至分析报告「${res.report_title}」。`,
          )
        }}
      />
    </>
  )

  if (isSide) {
    return (
      <>
        <aside
          role="dialog"
          aria-modal="false"
          aria-label={canvasName ? `${canvasName} · 有界自主探索与主动洞察` : '有界自主探索与主动洞察'}
          data-testid="autonomous-side-workbench"
          style={
            panelWidth != null
              ? ({ '--canvas-right-width': `${String(panelWidth)}px` } as React.CSSProperties)
              : undefined
          }
          // React Flow 约定类名，防止画布拦截侧栏键盘输入
          // eslint-disable-next-line better-tailwindcss/no-unknown-classes
          className="nokey flex max-h-[55dvh] min-h-0 w-full shrink-0 flex-col overflow-hidden border-t border-separator bg-surface @min-[640px]:max-h-none @min-[640px]:w-(--canvas-right-width,376px) @min-[640px]:border-s @min-[640px]:border-t-0"
        >
          <header className="flex shrink-0 items-center justify-between gap-2 border-b border-separator px-3.5 py-2.5">
            <div className="flex min-w-0 items-center gap-2">
              <Compass className="size-4 shrink-0 text-accent" aria-hidden="true" />
              <div className="min-w-0">
                <h2 className="truncate text-sm font-semibold text-foreground">
                  {canvasName ? `${canvasName} · 有界自主探索与主动洞察` : '有界自主探索与主动洞察'}
                </h2>
                <p className="truncate text-[11px] text-muted">左侧画布实时预览隔离工作副本，正式画布零改动。</p>
              </div>
            </div>
            <div className="flex shrink-0 items-center gap-1">
              {onOpenModelAccessRecords && (
                <Button
                  size="sm"
                  variant="ghost"
                  isIconOnly
                  aria-label="查看模型访问记录"
                  data-testid="autonomous-open-model-access-records-btn"
                  onPress={() => {
                    onOpenModelAccessRecords({
                      taskId: activeTab === 'autonomous' ? (activeTask?.id ?? undefined) : undefined,
                    })
                  }}
                >
                  <ShieldCheck className="size-3.5" aria-hidden="true" />
                </Button>
              )}
              <Button
                size="sm"
                variant="ghost"
                isIconOnly
                isDisabled={mutating || isStreaming}
                aria-label="刷新探索数据"
                onPress={refreshAll}
              >
                <RefreshCw className="size-3.5" aria-hidden="true" />
              </Button>
              <Button
                size="sm"
                variant="ghost"
                isIconOnly
                isDisabled={mutating || isStreaming}
                aria-label="关闭"
                onPress={onClose}
              >
                <X className="size-3.5" aria-hidden="true" />
              </Button>
            </div>
          </header>

          {onSwitchToChatMode && (
            <div
              role="group"
              aria-label="分析工作模式"
              data-testid="autonomous-work-mode-switcher"
              className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-separator bg-surface-secondary/40 px-3.5 py-1.5 text-xs"
            >
              <span className="shrink-0 font-medium text-muted">工作模式</span>
              <div className="grid grid-cols-3 gap-1 rounded-md border border-separator bg-surface p-0.5">
                <Button
                  size="sm"
                  variant="ghost"
                  data-testid="autonomous-switch-manual-btn"
                  aria-pressed={false}
                  isDisabled={mutating || isStreaming}
                  className="h-6 min-w-0 px-2 text-xs"
                  onPress={() => {
                    onSwitchToChatMode('manual')
                  }}
                >
                  手动
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  data-testid="autonomous-switch-collaborative-btn"
                  aria-pressed={false}
                  isDisabled={mutating || isStreaming}
                  className="h-6 min-w-0 px-2 text-xs"
                  onPress={() => {
                    onSwitchToChatMode('collaborative')
                  }}
                >
                  协作
                </Button>
                <Button
                  size="sm"
                  variant="secondary"
                  data-testid="autonomous-mode-active-btn"
                  aria-pressed
                  className="h-6 min-w-0 px-2 text-xs"
                >
                  自主
                </Button>
              </div>
            </div>
          )}

          <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-3.5 py-3 text-sm">{bodyContent}</div>

          <footer className="flex shrink-0 items-center justify-end gap-2 border-t border-separator px-3.5 py-2">
            <Button size="sm" variant="outline" isDisabled={mutating || isStreaming} onPress={onClose}>
              关闭
            </Button>
          </footer>
        </aside>
        {findingActionModals}
      </>
    )
  }

  return (
    <>
      <Modal.Backdrop
        isOpen
        onOpenChange={(open) => {
          if (!open && !mutating && !isStreaming) onClose()
        }}
      >
        <Modal.Container placement="center" className="p-4 sm:p-6">
          <Modal.Dialog
            // React Flow 约定类名，防止底层画布拦截弹窗键盘事件
            // eslint-disable-next-line better-tailwindcss/no-unknown-classes
            className="nokey flex max-h-[min(85dvh,840px)] w-full max-w-[880px] flex-col overflow-hidden rounded-lg"
          >
            <Modal.CloseTrigger isDisabled={mutating || isStreaming} />
            <Modal.Header className="shrink-0">
              <div className="flex items-center justify-between gap-2 pe-6">
                <div className="flex min-w-0 items-center gap-2.5">
                  <Compass className="size-5 shrink-0 text-accent" aria-hidden="true" />
                  <div className="min-w-0">
                    <Modal.Heading>
                      {canvasName ? `${canvasName} · 有界自主探索与主动洞察` : '有界自主探索与主动洞察'}
                    </Modal.Heading>
                    <p className="mt-0.5 text-xs text-muted">
                      仅在隔离工作副本中按步推进并受预算约束，绝不直接改动正式画布。
                    </p>
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-1">
                  {onOpenModelAccessRecords && (
                    <Button
                      size="sm"
                      variant="ghost"
                      aria-label="查看模型访问记录"
                      data-testid="autonomous-open-model-access-records-btn"
                      onPress={() => {
                        onOpenModelAccessRecords({
                          taskId: activeTab === 'autonomous' ? (activeTask?.id ?? undefined) : undefined,
                        })
                      }}
                    >
                      <ShieldCheck className="size-3.5" aria-hidden="true" />
                      访问记录
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant="ghost"
                    isDisabled={mutating || isStreaming}
                    aria-label="刷新探索数据"
                    onPress={refreshAll}
                  >
                    <RefreshCw className="size-3.5" aria-hidden="true" />
                    刷新
                  </Button>
                </div>
              </div>
            </Modal.Header>

            <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-sm">{bodyContent}</Modal.Body>

            <Modal.Footer className="shrink-0">
              <Button size="sm" variant="outline" isDisabled={mutating || isStreaming} onPress={onClose}>
                关闭
              </Button>
            </Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>
      {findingActionModals}
    </>
  )
}

export default AutonomousExploreDrawer
