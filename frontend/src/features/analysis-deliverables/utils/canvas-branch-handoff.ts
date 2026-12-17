import type { CurrentSessionResponse, Scalar } from '@/api/generated/model'
import type { ChartSelectionPredicate } from '@/components/charts/chart-interactions'

const HANDOFF_TTL_MS = 60_000

export interface PendingCanvasBranchHandoff {
  readonly tenantId: string
  readonly actorKey: string
  readonly canvasId: string
  readonly expectedCanvasVersion: number | null
  readonly sourceNodeId: string
  readonly sourcePort: string
  readonly predicates: ReadonlyArray<ChartSelectionPredicate>
  readonly createdAtMs: number
}

export type ConsumeCanvasBranchHandoffResult =
  | { readonly ok: true; readonly handoff: PendingCanvasBranchHandoff }
  | {
      readonly ok: false
      readonly reason:
        | 'empty'
        | 'expired'
        | 'session_mismatch'
        | 'canvas_mismatch'
        | 'version_mismatch'
        | 'node_missing'
        | 'port_mismatch'
        | 'result_stale'
        | 'protected_result'
        | 'invalid_predicates'
    }

let pendingHandoff: PendingCanvasBranchHandoff | null = null

/** 构造租户会话身份隔离键（accountId:employeeId:sessionVersion），切换租户或账号后立即失效。 */
export function buildSessionActorKey(session: CurrentSessionResponse | null | undefined): string {
  if (!session) return ''
  const accountId = session.account.account_id
  const employeeId = session.employee?.employee_id ?? 'none'
  const sessionVer = session.session_version
  return `${accountId}:${employeeId}:${String(sessionVer)}`
}

/** 写入一次性内存选区分叉交接记录（严禁写入 URL、localStorage 或 sessionStorage）。 */
export function stashPendingCanvasBranchHandoff(
  entry: Omit<PendingCanvasBranchHandoff, 'createdAtMs'>,
  nowMs: number = Date.now(),
): void {
  const sanitizedPredicates: ChartSelectionPredicate[] = entry.predicates
    .map((p) => ({
      field: p.field.trim(),
      values: p.values.filter(
        (v): v is Scalar => typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean',
      ),
    }))
    .filter((p) => p.field.length > 0 && p.values.length > 0)

  if (
    !entry.tenantId ||
    !entry.actorKey ||
    !entry.canvasId ||
    !entry.sourceNodeId ||
    sanitizedPredicates.length === 0
  ) {
    pendingHandoff = null
    return
  }
  pendingHandoff = {
    tenantId: entry.tenantId,
    actorKey: entry.actorKey,
    canvasId: entry.canvasId,
    expectedCanvasVersion: entry.expectedCanvasVersion,
    sourceNodeId: entry.sourceNodeId,
    sourcePort: entry.sourcePort.trim() || 'output',
    predicates: sanitizedPredicates,
    createdAtMs: nowMs,
  }
}

/** 主动清空一次性交接记录（切换租户、退出登录或离开工作区时调用）。 */
export function clearPendingCanvasBranchHandoff(): void {
  pendingHandoff = null
}

/**
 * 一次性读取并严格核验内存选区分叉交接记录：
 * 无论成功或因会话/画布/版本/节点/端口/过期/受保护不匹配而拒绝，均立即消费清除，严禁重放或越权注入。
 */
export function consumePendingCanvasBranchHandoff(ctx: {
  tenantId: string | null
  actorKey: string
  canvasId: string | null
  currentCanvasVersion: number | null
  availableNodeIds: ReadonlySet<string>
  allowedPortsByNode?: ReadonlyMap<string, ReadonlySet<string>>
  staleNodeIds?: ReadonlySet<string>
  hasUnsavedDraft?: boolean
  isNodeStale?: boolean
  isNodeProtected?: boolean
  nowMs?: number
}): ConsumeCanvasBranchHandoffResult {
  const entry = pendingHandoff
  if (!entry) {
    return { ok: false, reason: 'empty' }
  }
  // 一次性消费：任何读取或失效校验后立即清除内存槽位
  pendingHandoff = null

  const now = ctx.nowMs ?? Date.now()
  if (now - entry.createdAtMs > HANDOFF_TTL_MS || now < entry.createdAtMs) {
    return { ok: false, reason: 'expired' }
  }
  if (!ctx.tenantId || entry.tenantId !== ctx.tenantId || !ctx.actorKey || entry.actorKey !== ctx.actorKey) {
    return { ok: false, reason: 'session_mismatch' }
  }
  if (!ctx.canvasId || entry.canvasId !== ctx.canvasId) {
    return { ok: false, reason: 'canvas_mismatch' }
  }
  if (entry.expectedCanvasVersion !== null && ctx.currentCanvasVersion !== entry.expectedCanvasVersion) {
    return { ok: false, reason: 'version_mismatch' }
  }
  if (!ctx.availableNodeIds.has(entry.sourceNodeId)) {
    return { ok: false, reason: 'node_missing' }
  }
  if (ctx.allowedPortsByNode) {
    const validPorts = ctx.allowedPortsByNode.get(entry.sourceNodeId)
    if (!validPorts || !validPorts.has(entry.sourcePort)) {
      return { ok: false, reason: 'port_mismatch' }
    }
  }
  if (ctx.isNodeStale || ctx.hasUnsavedDraft || ctx.staleNodeIds?.has(entry.sourceNodeId)) {
    return { ok: false, reason: 'result_stale' }
  }
  if (ctx.isNodeProtected) {
    return { ok: false, reason: 'protected_result' }
  }
  if (entry.predicates.length === 0) {
    return { ok: false, reason: 'invalid_predicates' }
  }
  return { ok: true, handoff: entry }
}
