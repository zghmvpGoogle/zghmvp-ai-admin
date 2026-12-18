/**
 * 画布实时 CRDT 协同与多光标状态的纯类型定义（零第三方运行时依赖）。
 *
 * 拆出本文件以确保 CanvasPage、CanvasGraph、CollabPresenceBar 等模块引用类型时，
 * 不会把 yjs / y-protocols 打包进同步或主画布 chunk，保持按需懒加载与首屏 0 kB 增量。
 */

import type { Parameter, Plan } from '@/api/generated/model'

export type CrdtConnectionStatus = 'idle' | 'connecting' | 'connected' | 'reconnecting' | 'revoked' | 'error'

export interface CrdtCursorPoint {
  x: number
  y: number
}

export interface CrdtRemotePeer {
  connectionId: string
  employeeId: string
  displayName: string
  color: string
  /** 映射到主题语义色板（var(--chart-1) .. var(--chart-8)），兼顾亮暗模式可读性 */
  tokenVar: string
  canEdit: boolean
  isSelf: boolean
  cursor: CrdtCursorPoint | null
  selectedNodeId: string | null
  draggingNodeId: string | null
}

export interface CrdtDraftSnapshot {
  plan: Plan
  parameters: Parameter[]
  canvasName?: string
}

export interface CrdtAwarenessInput {
  cursor?: CrdtCursorPoint | null
  selectedNodeId?: string | null
  draggingNodeId?: string | null
}

export interface CrdtSessionState {
  status: CrdtConnectionStatus
  canEdit: boolean
  baseVersion: number | null
  serverEpoch: number | null
  seq: number
  lastSyncMode: 'snapshot' | 'diff' | null
  peers: CrdtRemotePeer[]
  pendingOfflineEdits: boolean
  revokedReason: string | null
  baselineConflictVersion: number | null
  notice: string | null
}

export const INITIAL_CRDT_SESSION_STATE: CrdtSessionState = {
  status: 'idle',
  canEdit: false,
  baseVersion: null,
  serverEpoch: null,
  seq: 0,
  lastSyncMode: null,
  peers: [],
  pendingOfflineEdits: false,
  revokedReason: null,
  baselineConflictVersion: null,
  notice: null,
}

export interface CrdtSessionHandle {
  /** 推送本地草稿变更（在线时经防抖单飞增量同步；离线时暂存至本地 Y.Doc 待重连合并）。 */
  pushLocalDraft: (draft: CrdtDraftSnapshot) => void
  /** 更新本端多光标与节点选中/拖拽状态（仅传受控坐标与节点标识，身份由服务端绑定）。 */
  updateAwareness: (patch: CrdtAwarenessInput) => void
  /** 主动重连（仅在非撤权状态下有效）。 */
  reconnect: () => void
  /** 立即销毁 WS、Awareness 与全部 Y.Doc 实例并清空定时器（切换画布/租户/卸载必调）。 */
  destroy: () => void
  /** 读取当前协同会话状态快照。 */
  getState: () => CrdtSessionState
}

const PEER_CHART_VARS = [
  'var(--chart-1)',
  'var(--chart-2)',
  'var(--chart-3)',
  'var(--chart-4)',
  'var(--chart-5)',
  'var(--chart-6)',
  'var(--chart-7)',
  'var(--chart-8)',
] as const

/** 将服务端下发的协作者标识稳定映射到主题语义调色板（避免前端写死颜色字面量）。 */
export function resolvePeerTokenVar(employeeId: string): string {
  let hash = 2166136261
  for (let i = 0; i < employeeId.length; i += 1) {
    hash ^= employeeId.charCodeAt(i)
    hash = Math.imul(hash, 16777619)
  }
  const index = (hash >>> 0) % PEER_CHART_VARS.length
  return PEER_CHART_VARS[index] ?? 'var(--chart-1)'
}
