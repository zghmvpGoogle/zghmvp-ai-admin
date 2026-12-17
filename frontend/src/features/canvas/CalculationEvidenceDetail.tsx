/**
 * 计算证据全链路追溯明细与防误定位门禁（Q2-10 / #385）。
 *
 * 严格绑定当次已执行结果签发的不可伪造 CalculationEvidenceRef：
 * - 不从当前画布重算历史口径、来源版本或规则版本；
 * - 定位正式画布节点前核验结构摘要（plan_digest）、画布版本与草稿脏态；
 * - 定位自主探索工作副本节点前核验当前预览所属任务、步骤未撤销状态以及该节点及其完整上游子图摘要，
 *   防止同一画布不同任务/分支或撤销重做后的同名节点误定位。
 */

import { Button, Chip } from '@heroui/react'
import { AlertTriangle, ChevronDown, ChevronUp, Crosshair, Database, FileCode2, Scale, ShieldAlert } from 'lucide-react'
import { useState } from 'react'

import type { CalculationEvidenceRef, CalculationSourceVersionRefKind } from '@/api/generated/model'
import { formatNumber } from '@/lib/format'
import { dataScopeKindLabel } from './assistant'

const SOURCE_KIND_LABELS: Readonly<Record<CalculationSourceVersionRefKind, string>> = {
  employees: '员工组织视图',
  departments: '部门组织视图',
  external: '实时只读外部库表',
  file: '持久文件数据集',
  derived: '显式派生数据集',
  excel: '临时本地表格',
}

interface RawPlanNode {
  id: string
  type?: unknown
  config_version?: unknown
  config?: unknown
}

interface RawPlanEdge {
  id?: unknown
  source: string
  source_port?: unknown
  target: string
  target_port?: unknown
  ordinal?: unknown
}

function canonicalizeValue(value: unknown): unknown {
  if (Array.isArray(value)) {
    return value.map(canonicalizeValue)
  }
  if (value && typeof value === 'object') {
    const record = value as Record<string, unknown>
    const sorted: Record<string, unknown> = {}
    for (const key of Object.keys(record).sort()) {
      const item = record[key]
      if (item !== undefined) {
        sorted[key] = canonicalizeValue(item)
      }
    }
    return sorted
  }
  return value
}

/**
 * 计算目标节点及其全部可达上游祖先与入边的确定性规范签名。
 * 同一工作副本后续仅追加下游节点时，已执行节点及其上游签名保持不变；
 * 一旦经撤销重做、分支切换或修改上游任一节点/连线，签名立即改变并阻断误定位。
 */
export function computeNodeSubgraphSignature(planJson: unknown, nodeId: string): string | null {
  if (!planJson || typeof planJson !== 'object' || !nodeId) return null
  const planObj = planJson as { nodes?: unknown; edges?: unknown }
  if (!Array.isArray(planObj.nodes)) return null

  const nodeMap = new Map<string, RawPlanNode>()
  for (const item of planObj.nodes) {
    if (item && typeof item === 'object' && typeof (item as { id?: unknown }).id === 'string') {
      const node = item as RawPlanNode
      nodeMap.set(node.id, node)
    }
  }
  if (!nodeMap.has(nodeId)) return null

  const rawEdges: RawPlanEdge[] = []
  if (Array.isArray(planObj.edges)) {
    for (const item of planObj.edges) {
      if (
        item &&
        typeof item === 'object' &&
        typeof (item as { source?: unknown }).source === 'string' &&
        typeof (item as { target?: unknown }).target === 'string'
      ) {
        rawEdges.push(item as RawPlanEdge)
      }
    }
  }

  const incomingByTarget = new Map<string, RawPlanEdge[]>()
  for (const edge of rawEdges) {
    const list = incomingByTarget.get(edge.target)
    if (list) {
      list.push(edge)
    } else {
      incomingByTarget.set(edge.target, [edge])
    }
  }

  const visited = new Set<string>()
  const stack = [nodeId]
  const subgraphEdges: RawPlanEdge[] = []
  while (stack.length > 0) {
    const current = stack.pop()
    if (!current || visited.has(current)) continue
    visited.add(current)
    for (const edge of incomingByTarget.get(current) ?? []) {
      subgraphEdges.push(edge)
      if (!visited.has(edge.source) && nodeMap.has(edge.source)) {
        stack.push(edge.source)
      }
    }
  }

  const sortedNodes = [...visited].sort().map((id) => {
    const n = nodeMap.get(id)
    return canonicalizeValue({
      id,
      type: n?.type ?? null,
      config_version: n?.config_version ?? null,
      config: n?.config ?? null,
    })
  })

  const sortedEdges = subgraphEdges
    .map((e) => ({
      source: e.source,
      source_port: typeof e.source_port === 'string' ? e.source_port : '',
      target: e.target,
      target_port: typeof e.target_port === 'string' ? e.target_port : '',
      ordinal: typeof e.ordinal === 'number' ? e.ordinal : 0,
    }))
    .sort(
      (a, b) =>
        a.source.localeCompare(b.source) ||
        a.source_port.localeCompare(b.source_port) ||
        a.target.localeCompare(b.target) ||
        a.target_port.localeCompare(b.target_port) ||
        a.ordinal - b.ordinal,
    )

  return JSON.stringify({ target: nodeId, nodes: sortedNodes, edges: sortedEdges })
}

export type LocateGuardResult =
  | { allowed: true; mode: 'canvas' | 'working_plan'; label: string }
  | {
      allowed: false
      reason:
        | 'missing_node'
        | 'task_mismatch'
        | 'step_undone'
        | 'draft_dirty'
        | 'version_mismatch'
        | 'digest_mismatch'
        | 'unverified_digest'
      message: string
    }

export interface EvidenceLocateGuardInput {
  evidence: CalculationEvidenceRef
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
}

export function evaluateEvidenceLocateGuard({
  evidence,
  isWorkingPlanPreview = false,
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
  isDraftDirty = false,
}: EvidenceLocateGuardInput): LocateGuardResult {
  if (isWorkingPlanPreview) {
    if (!previewTaskId || !evidenceTaskId || previewTaskId !== evidenceTaskId) {
      return {
        allowed: false,
        reason: 'task_mismatch',
        message: '当前画布预览的探索任务与该证据所属任务不一致，已阻止误定位同名节点',
      }
    }
    if (evidenceStepStatus && evidenceStepStatus !== 'completed') {
      return {
        allowed: false,
        reason: 'step_undone',
        message: '该证据对应的探索步骤已撤销或未完成，已阻止误定位后续同名节点',
      }
    }
    if (
      workingPlanBaseVersion != null &&
      evidence.canvas_version != null &&
      workingPlanBaseVersion !== evidence.canvas_version
    ) {
      return {
        allowed: false,
        reason: 'version_mismatch',
        message: `当前工作副本基线为 v${formatNumber(workingPlanBaseVersion)}，与证据基线 v${formatNumber(evidence.canvas_version)} 不一致`,
      }
    }
    if (!workingPlanNodeIds?.has(evidence.node_id)) {
      return {
        allowed: false,
        reason: 'missing_node',
        message: '当前探索工作副本预览中不包含该历史步骤节点',
      }
    }
    if (!expectedNodeSubgraphSig || !previewNodeSubgraphSig) {
      return {
        allowed: false,
        reason: 'unverified_digest',
        message: '缺少该步骤执行时的节点与上游输入快照，无法核验摘要一致性，已阻止定位',
      }
    }
    if (expectedNodeSubgraphSig !== previewNodeSubgraphSig) {
      return {
        allowed: false,
        reason: 'digest_mismatch',
        message:
          '工作副本中该节点或其上游输入已变更（可能经撤销重做或分支改写），与执行时口径不一致，已阻止误定位同名节点',
      }
    }
    return { allowed: true, mode: 'working_plan', label: `定位工作副本节点 ${evidence.node_id}` }
  }

  if (canvasNodeIds && !canvasNodeIds.has(evidence.node_id)) {
    return {
      allowed: false,
      reason: 'missing_node',
      message: '当前画布不包含该证据节点（可能来自历史版本或隔离探索工作副本）',
    }
  }
  if (isDraftDirty) {
    return {
      allowed: false,
      reason: 'draft_dirty',
      message: `当前草稿有未保存修改，与证据摘要（${evidence.plan_digest.slice(0, 8)}…）可能不一致，已阻止误定位同名节点`,
    }
  }
  if (savedCanvasVersion != null && evidence.canvas_version != null && savedCanvasVersion !== evidence.canvas_version) {
    return {
      allowed: false,
      reason: 'version_mismatch',
      message: `当前画布为 v${formatNumber(savedCanvasVersion)}，与证据记录版本 v${formatNumber(evidence.canvas_version)} 不一致，已阻止误定位同名节点`,
    }
  }
  if (currentPlanDigest != null) {
    if (currentPlanDigest !== evidence.plan_digest) {
      return {
        allowed: false,
        reason: 'digest_mismatch',
        message: `当前画布结构摘要与证据摘要（${evidence.plan_digest.slice(0, 8)}…）不一致，已阻止误定位同名节点`,
      }
    }
    return { allowed: true, mode: 'canvas', label: `定位画布节点 ${evidence.node_id}` }
  }
  return {
    allowed: false,
    reason: 'unverified_digest',
    message: '尚未校验当前画布与该历史证据的结构摘要一致，请先运行正式画布后再定位节点',
  }
}

export interface CalculationEvidenceDetailProps {
  evidence: CalculationEvidenceRef
  defaultExpanded?: boolean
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
  testIdPrefix?: string
}

export function CalculationEvidenceDetail({
  evidence,
  defaultExpanded = false,
  onLocateNode,
  isWorkingPlanPreview = false,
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
  isDraftDirty = false,
  testIdPrefix = 'calc-evidence',
}: CalculationEvidenceDetailProps) {
  const [expanded, setExpanded] = useState(defaultExpanded)
  const sources = evidence.source_versions ?? []
  const ruleEntries = Object.entries(evidence.rule_versions ?? {})
  const caliberLines = evidence.caliber_summary ?? []
  const scopeKind = evidence.scope_kind ?? 'full'
  const isSampleLike = scopeKind === 'sample' || scopeKind === 'detail_slice'
  const hasSuppression = Boolean(evidence.suppressed || (evidence.small_groups ?? 0) > 0 || evidence.suppression_notice)
  const locateGuard = onLocateNode
    ? evaluateEvidenceLocateGuard({
        evidence,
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
      })
    : null

  return (
    <section
      aria-label="计算证据追溯"
      data-testid={`${testIdPrefix}-box`}
      className="grid gap-1.5 rounded-md border border-separator bg-surface/90 p-2 text-xs"
    >
      <div className="flex flex-wrap items-center gap-1.5">
        <Chip
          size="sm"
          variant="soft"
          color={isSampleLike ? 'warning' : 'success'}
          data-testid={`${testIdPrefix}-scope`}
          className="h-5 text-[11px]"
        >
          {dataScopeKindLabel(scopeKind)}
        </Chip>
        {hasSuppression && (
          <Chip
            size="sm"
            variant="soft"
            color="warning"
            data-testid={`${testIdPrefix}-suppressed`}
            className="h-5 gap-1 text-[11px]"
          >
            <ShieldAlert className="size-3" aria-hidden="true" />
            小样本保护
          </Chip>
        )}
        {evidence.canvas_version != null && (
          <Chip size="sm" variant="soft" color="default" className="h-5 font-mono text-[11px] tabular-nums">
            画布 v{formatNumber(evidence.canvas_version)}
          </Chip>
        )}
        <span className="font-mono text-[11px] text-muted" title={`完整计划摘要：${evidence.plan_digest}`}>
          {evidence.node_id}:{evidence.port ?? 'output'} · #{evidence.plan_digest.slice(0, 8)}
        </span>

        <div className="ms-auto flex flex-wrap items-center gap-1">
          {onLocateNode && locateGuard && (
            <Button
              size="sm"
              variant={locateGuard.allowed ? 'secondary' : 'outline'}
              className="h-6 px-2 text-[11px]"
              data-testid={`${testIdPrefix}-locate-btn`}
              isDisabled={!locateGuard.allowed}
              aria-label={locateGuard.allowed ? locateGuard.label : locateGuard.message}
              onPress={() => {
                if (locateGuard.allowed) onLocateNode(evidence.node_id)
              }}
            >
              <Crosshair className="size-3" aria-hidden="true" />
              {locateGuard.allowed ? '定位节点' : '摘要不匹配'}
            </Button>
          )}
          <Button
            size="sm"
            variant="ghost"
            className="h-6 px-2 text-[11px]"
            data-testid={`${testIdPrefix}-toggle-btn`}
            aria-expanded={expanded}
            onPress={() => {
              setExpanded((prev) => !prev)
            }}
          >
            {expanded ? '收起证据' : '计算证据'}
            {expanded ? (
              <ChevronUp className="size-3" aria-hidden="true" />
            ) : (
              <ChevronDown className="size-3" aria-hidden="true" />
            )}
          </Button>
        </div>
      </div>

      {locateGuard && !locateGuard.allowed && locateGuard.reason !== 'missing_node' && (
        <p
          role="note"
          data-testid={`${testIdPrefix}-locate-warning`}
          className="flex items-start gap-1.5 rounded-sm border border-warning-border bg-warning-soft/70 px-2 py-1 text-[11px] leading-snug text-warning-soft-foreground"
        >
          <AlertTriangle className="mt-0.5 size-3 shrink-0" aria-hidden="true" />
          <span>{locateGuard.message}</span>
        </p>
      )}

      {evidence.suppression_notice && (
        <p
          role="note"
          data-testid={`${testIdPrefix}-suppression-notice`}
          className="rounded-sm border border-warning-border bg-warning-soft/70 px-2 py-1 text-[11px] leading-snug text-warning-soft-foreground"
        >
          {evidence.suppression_notice}
        </p>
      )}

      {evidence.sample_limitation && (
        <p
          role="note"
          data-testid={`${testIdPrefix}-sample-limitation`}
          className="rounded-sm border border-warning-border bg-warning-soft/60 px-2 py-1 text-[11px] leading-snug text-warning-soft-foreground"
        >
          范围局限：{evidence.sample_limitation}
        </p>
      )}

      {expanded && (
        <div
          data-testid={`${testIdPrefix}-details`}
          className="grid gap-2 border-t border-separator pt-2 text-[11px] text-foreground"
        >
          {(evidence.numerator || evidence.denominator || evidence.unit) && (
            <div className="flex flex-wrap items-center gap-2 rounded-sm bg-surface-secondary px-2 py-1 text-foreground">
              <Scale className="size-3 shrink-0 text-muted" aria-hidden="true" />
              {evidence.numerator && <span>分子：{evidence.numerator}</span>}
              {evidence.denominator && <span>分母：{evidence.denominator}</span>}
              {evidence.unit && <span>单位：{evidence.unit}</span>}
            </div>
          )}

          {sources.length > 0 && (
            <div className="grid gap-1">
              <div className="flex items-center gap-1 font-medium text-muted">
                <Database className="size-3" aria-hidden="true" />
                <span>数据来源与版本（共 {formatNumber(sources.length)} 项）</span>
              </div>
              <ul className="grid gap-1">
                {sources.map((src, idx) => (
                  <li
                    key={`${src.source_id ?? src.name}-${String(src.version ?? '')}-${String(src.input_version ?? '')}-${String(idx)}`}
                    className="flex flex-wrap items-center gap-1.5 rounded-sm border border-separator/80 bg-surface-secondary/50 px-2 py-1"
                  >
                    <span className="font-medium text-foreground">{src.name}</span>
                    <Chip size="sm" variant="soft" color="default" className="h-4 px-1 text-[10px]">
                      {SOURCE_KIND_LABELS[src.kind]}
                    </Chip>
                    {src.version != null && (
                      <Chip size="sm" variant="soft" color="default" className="h-4 px-1 text-[10px] tabular-nums">
                        v{formatNumber(src.version)}
                      </Chip>
                    )}
                    {src.input_version != null && (
                      <Chip size="sm" variant="soft" color="accent" className="h-4 px-1 text-[10px] tabular-nums">
                        输入 v{formatNumber(src.input_version)}
                      </Chip>
                    )}
                    {src.snapshot_reproducible === false && (
                      <Chip size="sm" variant="soft" color="warning" className="h-4 px-1 text-[10px]">
                        实时来源
                      </Chip>
                    )}
                    <span className="font-mono text-[10px] text-muted">{src.source_id}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {ruleEntries.length > 0 && (
            <div className="grid gap-1" data-testid={`${testIdPrefix}-rules`}>
              <span className="font-medium text-muted">标准化规则版本</span>
              <div className="flex flex-wrap gap-1">
                {ruleEntries.map(([ruleId, vers]) => {
                  const hasUnlocked = vers.some((v) => v == null)
                  const versionLabel = vers.map((v) => (v == null ? '未锁定' : `v${formatNumber(v)}`)).join(' / ')
                  return (
                    <Chip
                      key={ruleId}
                      size="sm"
                      variant="soft"
                      color={hasUnlocked ? 'warning' : 'accent'}
                      className="h-4 font-mono text-[10px] tabular-nums"
                    >
                      规则 {ruleId.slice(0, 8)} · {versionLabel}
                    </Chip>
                  )
                })}
              </div>
            </div>
          )}

          {caliberLines.length > 0 && (
            <div className="grid gap-1">
              <div className="flex items-center gap-1 font-medium text-muted">
                <FileCode2 className="size-3" aria-hidden="true" />
                <span>上游执行口径链</span>
              </div>
              <ol className="grid list-decimal gap-0.5 pl-4 text-foreground/90">
                {caliberLines.map((line, idx) => (
                  <li key={`${String(idx)}-${line}`} className="leading-relaxed wrap-anywhere">
                    {line}
                  </li>
                ))}
              </ol>
            </div>
          )}

          <p className="font-mono text-[10px] break-all text-muted">
            运行标识：{evidence.run_id} · 节点：{evidence.node_id}（{evidence.node_type} · 端口{' '}
            {evidence.port ?? 'output'}） · 计划摘要：{evidence.plan_digest}
          </p>
        </div>
      )}
    </section>
  )
}
