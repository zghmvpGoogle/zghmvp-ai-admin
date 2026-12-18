/**
 * 画布实时无锁 CRDT 协同客户端引擎（BL-032C 方案 A / ADR 0026）。
 *
 * 本模块仅由 CanvasPage 在打开已保存画布时通过动态 import('./crdt-collab') 懒加载，
 * 严禁被首屏或路由入口静态导入：
 * - 基于 yjs (Y.Doc) 与 y-protocols/awareness 维护协同状态，严格限制于 6 个白名单根 Map；
 * - 对接服务端洁净室二进制帧协议（0x01 快照 / 0x02 客户端增量 / 0x03 洁净广播增量）；
 * - 发送增量时从权威 serverDoc 克隆临时 deltaDoc 生成 clock=0 增量，确保与单写者洁净室严格兼容；
 * - 离线编辑暂存至本地 offlineDoc 并支持重连同基线 CRDT 自动收敛，以及正式版本推进后的三方自动合并或冲突保留；
 * - 切画布、切租户、退出登录或组件卸载时立即调用 awareness.destroy() 与 ydoc.destroy()，杜绝跨画布状态泄漏；
 * - 收到 4403 / 4401 / access_revoked 或票据 403/404 时立即停止重连并通知界面清理状态。
 */

import * as Y from 'yjs'
import { Awareness } from 'y-protocols/awareness'

import type { CanvasCollabWsTicketResponse, Edge, NodeGroup, Parameter, Plan, Position } from '@/api/generated/model'
import { issueCanvasCollabWsTicket } from '@/api/generated/react-query/analysis/analysis'
import { ApiError } from '@/lib/api-client'
import {
  INITIAL_CRDT_SESSION_STATE,
  resolvePeerTokenVar,
  type CrdtAwarenessInput,
  type CrdtCursorPoint,
  type CrdtDraftSnapshot,
  type CrdtRemotePeer,
  type CrdtSessionHandle,
  type CrdtSessionState,
} from './crdt-collab-types'

export const WS_DIFF_SYNC_SUBPROTOCOL = 'zghmvp-crdt.diff.v1'
export const FRAME_SNAPSHOT = 0x01
export const FRAME_CLIENT_UPDATE = 0x02
export const FRAME_SERVER_UPDATE = 0x03
export const FRAME_CLIENT_SYNC_VECTOR = 0x04
export const FRAME_SYNC_DIFF = 0x05

export const ALLOWED_CRDT_ROOTS = ['nodes', 'positions', 'edges', 'groups', 'parameters', 'meta'] as const
export type CrdtRootName = (typeof ALLOWED_CRDT_ROOTS)[number]

export type CrdtRootMaps = Record<CrdtRootName, Record<string, string>>

const SNAPSHOT_HEADER_BYTES = 17
const CLIENT_UPDATE_HEADER_BYTES = 13
const SERVER_UPDATE_HEADER_BYTES = 22
const SYNC_VECTOR_HEADER_BYTES = 17
const SYNC_DIFF_HEADER_BYTES = 17
const MAX_CLIENT_UPDATE_BYTES = 256 * 1024
const MAX_STATE_VECTOR_BYTES = 64 * 1024

const FLUSH_DEBOUNCE_MS = 50
const AWARENESS_THROTTLE_MS = 50
const WS_PING_INTERVAL_MS = 25_000
const RECONNECT_DELAYS_MS = [800, 1600, 3200, 6400, 12_000] as const
const MAX_DEPENDENCY_RETRIES = 2

export type DecodedServerFrame =
  | {
      kind: 'snapshot'
      epoch: number
      baseVersion: number
      seq: number
      payload: Uint8Array
    }
  | {
      kind: 'server_update'
      epoch: number
      baseVersion: number
      seq: number
      clientTxId: number
      isSelfOrigin: boolean
      payload: Uint8Array
    }
  | {
      kind: 'sync_diff'
      epoch: number
      baseVersion: number
      seq: number
      payload: Uint8Array
    }

export interface ThreeWayMergeResult {
  merged: CrdtRootMaps
  hasConflicts: boolean
  conflictKeys: string[]
}

export interface WsTicketProviderResult {
  ticket: string
  protocol: string
  ws_path: string
  base_version: number
  server_epoch: number
  can_edit: boolean
}

export interface CreateCanvasCrdtSessionOptions {
  canvasId: string
  /** 当前画布正式版本的定义快照（用于首次连接或基线切换时三方对比） */
  formalDraft: CrdtDraftSnapshot
  /** 打开画布时本地当前草稿（可能含尚未推送的个人草稿修改） */
  initialLocalDraft: CrdtDraftSnapshot
  /** 正式画布名称（兜底写入 meta.name） */
  canvasName: string
  /** 初始是否具备编辑权限 */
  initialCanEdit: boolean
  /** 协同状态变化回调（连接态、在线成员、多光标、离线待合并提示、撤权状态等） */
  onStateChange: (state: CrdtSessionState) => void
  /** 收到远端协同草稿更新或三方自动合并结果，需同步写入本地画布 store */
  onRemoteDraft: (
    draft: CrdtDraftSnapshot,
    meta: { reason: 'snapshot' | 'update' | 'baseline_sync' | 'auto_merge' },
  ) => void
  /** 服务端正式基线推进且本地无冲突（已无缝采纳或已自动无冲突合并） */
  onBaselineSynced?: (newVersion: number, autoMergedOfflineEdits: boolean) => void
  /** 服务端正式基线推进且与本地离线修改存在实体级冲突，保留本地修改并提示合并 */
  onBaselineConflict?: (serverVersion: number, conflictKeys: string[]) => void
  /** 实时编辑能力降级或恢复（例如协作者权限被改为只读） */
  onCapabilityChanged?: (canEdit: boolean, reason: string) => void
  /** 访问权限被实时撤销或会话失效 */
  onAccessRevoked?: (reason: string, message: string) => void
  /** 可选覆盖（用于单测注入模拟票据与模拟 WebSocket） */
  fetchTicket?: (canvasId: string) => Promise<WsTicketProviderResult>
  WebSocketCtor?: typeof WebSocket
  wsBaseOrigin?: string
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function normalizeForCanonical(value: unknown): unknown {
  if (Array.isArray(value)) {
    return value.map((item) => normalizeForCanonical(item))
  }
  if (isPlainObject(value)) {
    const out: Record<string, unknown> = {}
    for (const key of Object.keys(value).sort()) {
      const next = value[key]
      if (next !== undefined) {
        out[key] = normalizeForCanonical(next)
      }
    }
    return out
  }
  return value
}

/** 确定性按键排序 JSON 序列化，与后端 `_canonical_json` 保持字段级语义一致。 */
export function canonicalJson(value: unknown): string {
  return JSON.stringify(normalizeForCanonical(value))
}

function clampPositionCoord(raw: number): number {
  if (!Number.isFinite(raw)) return 0
  return Math.max(-100_000, Math.min(100_000, Math.round(raw)))
}

function sanitizeExcelConfig(rawConfig: Record<string, unknown>): Record<string, unknown> {
  // 零落盘防线：Excel 临时输入节点仅允许同步列结构定义，严禁外发任何行数据或本地票据字段
  const cols = rawConfig.columns
  if (isPlainObject(cols)) {
    const cleanCols: Record<string, 'dimension' | 'measure'> = {}
    for (const [k, v] of Object.entries(cols)) {
      if (v === 'dimension' || v === 'measure') {
        cleanCols[k] = v
      }
    }
    return { columns: cleanCols }
  }
  return { columns: {} }
}

/** 将前端画布草稿规范化为 6 个白名单 CRDT 根 Map。 */
export function draftToCrdtMaps(draft: CrdtDraftSnapshot, fallbackName = '未命名画布'): CrdtRootMaps {
  const nodes: Record<string, string> = {}
  const liveNodeIds = new Set<string>()

  for (const step of draft.plan.nodes) {
    if (!step.id) continue
    liveNodeIds.add(step.id)
    const rawConfig = isPlainObject(step.config) ? step.config : {}
    const config = step.type === 'excel' ? sanitizeExcelConfig(rawConfig) : rawConfig
    const configVersion =
      typeof step.config_version === 'number' && Number.isInteger(step.config_version) && step.config_version >= 1
        ? step.config_version
        : 1
    const cleanNode: Record<string, unknown> = {
      id: step.id,
      type: step.type,
      config_version: configVersion,
      config,
    }
    const trimmedLabel = typeof step.label === 'string' ? step.label.trim() : ''
    if (trimmedLabel) {
      cleanNode.label = trimmedLabel
    }
    nodes[step.id] = canonicalJson(cleanNode)
  }

  const positions: Record<string, string> = {}
  const rawPositions = draft.plan.positions ?? {}
  for (const [nodeId, pos] of Object.entries(rawPositions)) {
    if (!liveNodeIds.has(nodeId) || !isPlainObject(pos)) continue
    if (typeof pos.x !== 'number' || typeof pos.y !== 'number') continue
    const cleanPos: Position = {
      x: clampPositionCoord(pos.x),
      y: clampPositionCoord(pos.y),
    }
    positions[nodeId] = canonicalJson(cleanPos)
  }

  const edges: Record<string, string> = {}
  for (const edge of draft.plan.edges) {
    if (!edge.id || !liveNodeIds.has(edge.source) || !liveNodeIds.has(edge.target)) continue
    const ordinal =
      typeof edge.ordinal === 'number' && Number.isInteger(edge.ordinal) && edge.ordinal >= 0 && edge.ordinal < 128
        ? edge.ordinal
        : 0
    const cleanEdge: Edge = {
      id: edge.id,
      source: edge.source,
      source_port: edge.source_port,
      target: edge.target,
      target_port: edge.target_port,
      ordinal,
    }
    edges[edge.id] = canonicalJson(cleanEdge)
  }

  const groups: Record<string, string> = {}
  for (const group of draft.plan.groups ?? []) {
    if (!group.id || !group.label) continue
    const cleanGroup: NodeGroup = {
      id: group.id,
      label: group.label.trim() || group.id,
      node_ids: (group.node_ids ?? []).filter((nid) => liveNodeIds.has(nid)),
      color: group.color ?? null,
      collapsed: Boolean(group.collapsed),
    }
    groups[group.id] = canonicalJson(cleanGroup)
  }

  const parameters: Record<string, string> = {}
  for (const param of draft.parameters) {
    if (!param.name) continue
    const cleanParam: Record<string, unknown> = {
      name: param.name,
      kind: param.kind,
    }
    if (param.default_value !== null && param.default_value !== undefined) {
      cleanParam.default_value = param.default_value
    }
    parameters[param.name] = canonicalJson(cleanParam)
  }

  const resolvedName = (draft.canvasName ?? fallbackName).trim() || '未命名画布'
  const meta: Record<string, string> = {
    schema_version: '2',
    name: resolvedName,
  }

  return { nodes, positions, edges, groups, parameters, meta }
}

/** 从 6 个白名单 CRDT 根 Map 还原为标准前端画布草稿。 */
export function crdtMapsToDraft(maps: CrdtRootMaps): CrdtDraftSnapshot {
  const nodes: Plan['nodes'] = []
  const liveNodeIds = new Set<string>()
  for (const key of Object.keys(maps.nodes).sort()) {
    const raw = maps.nodes[key]
    if (!raw) continue
    try {
      const parsed: unknown = JSON.parse(raw)
      if (isPlainObject(parsed) && typeof parsed.id === 'string' && typeof parsed.type === 'string') {
        nodes.push(parsed as unknown as Plan['nodes'][number])
        liveNodeIds.add(parsed.id)
      }
    } catch {
      // 跳过无效 JSON 节点项
    }
  }

  const positions: Record<string, Position> = {}
  for (const key of Object.keys(maps.positions).sort()) {
    if (!liveNodeIds.has(key)) continue
    const raw = maps.positions[key]
    if (!raw) continue
    try {
      const parsed: unknown = JSON.parse(raw)
      if (isPlainObject(parsed) && typeof parsed.x === 'number' && typeof parsed.y === 'number') {
        positions[key] = { x: Math.round(parsed.x), y: Math.round(parsed.y) }
      }
    } catch {
      // ignore
    }
  }

  const edges: Edge[] = []
  for (const key of Object.keys(maps.edges).sort()) {
    const raw = maps.edges[key]
    if (!raw) continue
    try {
      const parsed: unknown = JSON.parse(raw)
      if (
        isPlainObject(parsed) &&
        typeof parsed.source === 'string' &&
        typeof parsed.target === 'string' &&
        liveNodeIds.has(parsed.source) &&
        liveNodeIds.has(parsed.target)
      ) {
        edges.push(parsed as unknown as Edge)
      }
    } catch {
      // ignore
    }
  }
  edges.sort(
    (a, b) =>
      a.target.localeCompare(b.target) ||
      a.target_port.localeCompare(b.target_port) ||
      a.ordinal - b.ordinal ||
      a.id.localeCompare(b.id),
  )

  const groups: NodeGroup[] = []
  for (const key of Object.keys(maps.groups).sort()) {
    const raw = maps.groups[key]
    if (!raw) continue
    try {
      const parsed: unknown = JSON.parse(raw)
      if (isPlainObject(parsed) && typeof parsed.id === 'string') {
        const typed = parsed as unknown as NodeGroup
        groups.push({
          ...typed,
          node_ids: (typed.node_ids ?? []).filter((nid) => liveNodeIds.has(nid)),
        })
      }
    } catch {
      // ignore
    }
  }

  const parameters: Parameter[] = []
  for (const key of Object.keys(maps.parameters).sort()) {
    const raw = maps.parameters[key]
    if (!raw) continue
    try {
      const parsed: unknown = JSON.parse(raw)
      if (isPlainObject(parsed) && typeof parsed.name === 'string') {
        parameters.push(parsed as unknown as Parameter)
      }
    } catch {
      // ignore
    }
  }

  const plan: Plan = {
    schema_version: 2,
    nodes,
    edges,
    positions,
    groups,
  }

  return {
    plan,
    parameters,
    canvasName: maps.meta.name || undefined,
  }
}

/** 仅从 Y.Doc 的 6 个白名单根 Map 读取当前存活键值（忽略任何未授权根或历史墓碑）。 */
export function readDocCrdtMaps(doc: Y.Doc): CrdtRootMaps {
  const result: CrdtRootMaps = {
    nodes: {},
    positions: {},
    edges: {},
    groups: {},
    parameters: {},
    meta: {},
  }
  for (const rootName of ALLOWED_CRDT_ROOTS) {
    const ymap = doc.getMap<string>(rootName)
    ymap.forEach((value, key) => {
      if (typeof key === 'string' && typeof value === 'string') {
        result[rootName][key] = value
      }
    })
  }
  return result
}

export function crdtMapsEqual(a: CrdtRootMaps, b: CrdtRootMaps): boolean {
  for (const rootName of ALLOWED_CRDT_ROOTS) {
    const mapA = a[rootName]
    const mapB = b[rootName]
    const keysA = Object.keys(mapA)
    const keysB = Object.keys(mapB)
    if (keysA.length !== keysB.length) return false
    for (const key of keysA) {
      if (mapA[key] !== mapB[key]) return false
    }
  }
  return true
}

function applyMapsDiffToDoc(doc: Y.Doc, currentMaps: CrdtRootMaps, targetMaps: CrdtRootMaps): boolean {
  let changed = false
  doc.transact(() => {
    for (const rootName of ALLOWED_CRDT_ROOTS) {
      const ymap = doc.getMap<string>(rootName)
      const current = currentMaps[rootName]
      const target = targetMaps[rootName]
      for (const key of Object.keys(current)) {
        if (!Object.hasOwn(target, key)) {
          ymap.delete(key)
          changed = true
        }
      }
      for (const [key, val] of Object.entries(target)) {
        if (current[key] !== val) {
          ymap.set(key, val)
          changed = true
        }
      }
    }
  }, 'local-diff')
  return changed
}

/**
 * 基于权威 serverDoc 克隆临时 deltaDoc 生成 clock=0 客户端增量。
 *
 * 服务端洁净室以单一权威写者（0xFFFFFFFF）重编码，不保留客户端历史时钟；
 * 通过每次发送新建 ephemeral Y.Doc 并在其上应用键级差异，确保每笔增量起点均为 clock=0
 * 且全部前置依赖均指向服务端权威时钟，彻底避免连续编辑时钟错位。
 */
export function buildClockZeroDelta(serverDoc: Y.Doc, targetMaps: CrdtRootMaps): Uint8Array | null {
  const currentMaps = readDocCrdtMaps(serverDoc)
  if (crdtMapsEqual(currentMaps, targetMaps)) {
    return null
  }
  const deltaDoc = new Y.Doc()
  try {
    Y.applyUpdate(deltaDoc, Y.encodeStateAsUpdate(serverDoc))
    const baseStateVector = Y.encodeStateVector(deltaDoc)
    const changed = applyMapsDiffToDoc(deltaDoc, currentMaps, targetMaps)
    if (!changed) return null
    return Y.encodeStateAsUpdate(deltaDoc, baseStateVector)
  } finally {
    deltaDoc.destroy()
  }
}

export interface ThreeWayMergeOptions {
  /**
   * 发生实体级三方冲突时的保留倾向：
   * - `'server'`（默认，用于跨正式基线版本推进时保留服务端并交由冲突合并弹窗人工裁决）；
   * - `'local'`（用于同正式基线断线重连或并发在途融合，仅在冲突键取本端最新编辑，同时完整保留远端全部独立新增/修改的实体）。
   */
  conflictPolicy?: 'server' | 'local'
}

/**
 * 确定性 6 根三方合并（用于离线重连跨正式版本或并发在途更新合并）。
 *
 * - 双方未冲突实体自动合并（节点/连线/分组/参数各自按唯一键判定）；
 * - 仅位置冲突且节点仍存活时保留本端最新拖拽坐标，不触发阻断弹窗；
 * - 任意同一实体在服务端与本地被改向不同值时记录 conflictKeys，并按 conflictPolicy 决定合并值。
 */
export function threeWayMergeCrdtMaps(
  base: CrdtRootMaps,
  server: CrdtRootMaps,
  local: CrdtRootMaps,
  options?: ThreeWayMergeOptions,
): ThreeWayMergeResult {
  const conflictPolicy = options?.conflictPolicy ?? 'server'
  const merged: CrdtRootMaps = {
    nodes: {},
    positions: {},
    edges: {},
    groups: {},
    parameters: {},
    meta: {},
  }
  const conflictKeys: string[] = []

  for (const rootName of ALLOWED_CRDT_ROOTS) {
    const baseMap = base[rootName]
    const serverMap = server[rootName]
    const localMap = local[rootName]
    const allKeys = new Set([...Object.keys(baseMap), ...Object.keys(serverMap), ...Object.keys(localMap)])

    for (const key of [...allKeys].sort()) {
      const b = Object.hasOwn(baseMap, key) ? baseMap[key] : undefined
      const s = Object.hasOwn(serverMap, key) ? serverMap[key] : undefined
      const l = Object.hasOwn(localMap, key) ? localMap[key] : undefined

      let chosen: string | undefined
      if (l === s) {
        chosen = s
      } else if (l === b) {
        chosen = s
      } else if (s === b) {
        chosen = l
      } else if (rootName === 'positions') {
        chosen = l ?? s
      } else {
        conflictKeys.push(`${rootName}:${key}`)
        chosen = conflictPolicy === 'local' ? l : s
      }

      if (chosen !== undefined) {
        merged[rootName][key] = chosen
      }
    }
  }

  // 裁剪已删除节点残留的孤儿坐标、孤儿连线及分组引用
  const liveNodeIds = new Set(Object.keys(merged.nodes))
  merged.positions = Object.fromEntries(Object.entries(merged.positions).filter(([posKey]) => liveNodeIds.has(posKey)))
  const prunedEdges: Record<string, string> = {}
  for (const [edgeKey, rawEdge] of Object.entries(merged.edges)) {
    try {
      const edge: unknown = JSON.parse(rawEdge)
      if (
        isPlainObject(edge) &&
        typeof edge.source === 'string' &&
        typeof edge.target === 'string' &&
        liveNodeIds.has(edge.source) &&
        liveNodeIds.has(edge.target)
      ) {
        prunedEdges[edgeKey] = rawEdge
      }
    } catch {
      // skip invalid edge
    }
  }
  merged.edges = prunedEdges

  const prunedGroups: Record<string, string> = {}
  for (const [groupKey, rawGroup] of Object.entries(merged.groups)) {
    try {
      const parsed: unknown = JSON.parse(rawGroup)
      if (isPlainObject(parsed) && typeof parsed.id === 'string') {
        const group = parsed as unknown as NodeGroup
        const nextNodeIds = (group.node_ids ?? []).filter((nid) => liveNodeIds.has(nid))
        prunedGroups[groupKey] = canonicalJson({ ...group, node_ids: nextNodeIds })
      }
    } catch {
      // skip invalid group
    }
  }
  merged.groups = prunedGroups
  if (!merged.meta.schema_version) {
    merged.meta.schema_version = '2'
  }
  if (!merged.meta.name) {
    merged.meta.name = server.meta.name || local.meta.name || '未命名画布'
  }

  return {
    merged,
    hasConflicts: conflictKeys.length > 0,
    conflictKeys,
  }
}

/** 编码客户端二进制增量帧：[0x02][epoch:u32][baseVersion:u32][clientTxId:u32][rawYjsUpdate]。 */
export function encodeClientUpdateFrame(
  epoch: number,
  baseVersion: number,
  clientTxId: number,
  rawYjsUpdate: Uint8Array,
): Uint8Array<ArrayBuffer> {
  const buffer = new ArrayBuffer(CLIENT_UPDATE_HEADER_BYTES + rawYjsUpdate.byteLength)
  const frame = new Uint8Array(buffer)
  const view = new DataView(buffer)
  view.setUint8(0, FRAME_CLIENT_UPDATE)
  view.setUint32(1, epoch >>> 0, false)
  view.setUint32(5, baseVersion >>> 0, false)
  view.setUint32(9, clientTxId >>> 0, false)
  frame.set(rawYjsUpdate, CLIENT_UPDATE_HEADER_BYTES)
  return frame
}

/** 编码客户端重连状态向量帧：[0x04][epoch:u32][baseVersion:u32][seq:u64][stateVectorBytes]。 */
export function encodeClientSyncVectorFrame(
  epoch: number,
  baseVersion: number,
  seq: number,
  stateVector: Uint8Array,
): Uint8Array<ArrayBuffer> {
  const buffer = new ArrayBuffer(SYNC_VECTOR_HEADER_BYTES + stateVector.byteLength)
  const frame = new Uint8Array(buffer)
  const view = new DataView(buffer)
  view.setUint8(0, FRAME_CLIENT_SYNC_VECTOR)
  view.setUint32(1, epoch >>> 0, false)
  view.setUint32(5, baseVersion >>> 0, false)
  view.setBigUint64(9, BigInt(Math.max(0, Math.floor(seq))), false)
  frame.set(stateVector, SYNC_VECTOR_HEADER_BYTES)
  return frame
}

/** 解析服务端下发的二进制快照帧（0x01）、洁净增量广播帧（0x03）或同 epoch 差分同步帧（0x05）。 */
export function decodeServerBinaryFrame(raw: ArrayBuffer | Uint8Array): DecodedServerFrame {
  const bytes = raw instanceof Uint8Array ? raw : new Uint8Array(raw)
  if (bytes.byteLength < 1) {
    throw new Error('空二进制帧')
  }
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength)
  const tag = view.getUint8(0)
  if (tag === FRAME_SNAPSHOT) {
    if (bytes.byteLength < SNAPSHOT_HEADER_BYTES) {
      throw new Error('快照帧长度无效')
    }
    const epoch = view.getUint32(1, false)
    const baseVersion = view.getUint32(5, false)
    const seq = Number(view.getBigUint64(9, false))
    return {
      kind: 'snapshot',
      epoch,
      baseVersion,
      seq,
      payload: bytes.slice(SNAPSHOT_HEADER_BYTES),
    }
  }
  if (tag === FRAME_SYNC_DIFF) {
    if (bytes.byteLength < SYNC_DIFF_HEADER_BYTES) {
      throw new Error('差分同步帧长度无效')
    }
    const epoch = view.getUint32(1, false)
    const baseVersion = view.getUint32(5, false)
    const seq = Number(view.getBigUint64(9, false))
    return {
      kind: 'sync_diff',
      epoch,
      baseVersion,
      seq,
      payload: bytes.slice(SYNC_DIFF_HEADER_BYTES),
    }
  }
  if (tag === FRAME_SERVER_UPDATE) {
    if (bytes.byteLength < SERVER_UPDATE_HEADER_BYTES) {
      throw new Error('增量帧长度无效')
    }
    const epoch = view.getUint32(1, false)
    const baseVersion = view.getUint32(5, false)
    const seq = Number(view.getBigUint64(9, false))
    const clientTxId = view.getUint32(17, false)
    const isSelfOrigin = view.getUint8(21) === 1
    return {
      kind: 'server_update',
      epoch,
      baseVersion,
      seq,
      clientTxId,
      isSelfOrigin,
      payload: bytes.slice(SERVER_UPDATE_HEADER_BYTES),
    }
  }
  throw new Error(`未知二进制帧类型：${String(tag)}`)
}

interface RawServerPeer {
  connection_id?: unknown
  employee_id?: unknown
  display_name?: unknown
  color?: unknown
  can_edit?: unknown
  is_self?: unknown
  cursor?: unknown
  selected_node_id?: unknown
  dragging_node_id?: unknown
}

function parseServerPeers(rawList: unknown): CrdtRemotePeer[] {
  if (!Array.isArray(rawList)) return []
  const peers: CrdtRemotePeer[] = []
  for (const item of rawList) {
    if (!isPlainObject(item)) continue
    const raw = item as RawServerPeer
    if (typeof raw.connection_id !== 'string' || typeof raw.employee_id !== 'string') continue
    let cursor: CrdtCursorPoint | null = null
    if (isPlainObject(raw.cursor) && typeof raw.cursor.x === 'number' && typeof raw.cursor.y === 'number') {
      if (Number.isFinite(raw.cursor.x) && Number.isFinite(raw.cursor.y)) {
        cursor = { x: raw.cursor.x, y: raw.cursor.y }
      }
    }
    peers.push({
      connectionId: raw.connection_id,
      employeeId: raw.employee_id,
      displayName: typeof raw.display_name === 'string' && raw.display_name.trim() ? raw.display_name.trim() : '协作者',
      color: typeof raw.color === 'string' ? raw.color : '',
      tokenVar: resolvePeerTokenVar(raw.employee_id),
      canEdit: Boolean(raw.can_edit),
      isSelf: Boolean(raw.is_self),
      cursor,
      selectedNodeId: typeof raw.selected_node_id === 'string' && raw.selected_node_id ? raw.selected_node_id : null,
      draggingNodeId: typeof raw.dragging_node_id === 'string' && raw.dragging_node_id ? raw.dragging_node_id : null,
    })
  }
  return peers.sort((a, b) => {
    if (a.isSelf !== b.isSelf) return a.isSelf ? -1 : 1
    return a.displayName.localeCompare(b.displayName, 'zh-CN') || a.connectionId.localeCompare(b.connectionId)
  })
}

function resolveWebSocketUrl(wsPath: string, wsBaseOrigin?: string): string {
  const path = wsPath.startsWith('/') ? wsPath : `/${wsPath}`
  if (wsBaseOrigin) {
    return `${wsBaseOrigin.replace(/\/$/, '')}${path}`
  }
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${protocol}//${window.location.host}${path}`
}

async function defaultFetchTicket(canvasId: string): Promise<WsTicketProviderResult> {
  const response = await issueCanvasCollabWsTicket(canvasId)
  if (response.status !== 200) {
    throw new Error('获取协同连接票据失败')
  }
  const data: CanvasCollabWsTicketResponse = response.data
  return {
    ticket: data.ticket,
    protocol: data.protocol ?? 'zghmvp-crdt.v1',
    ws_path: data.ws_path,
    base_version: data.base_version,
    server_epoch: data.server_epoch,
    can_edit: data.can_edit,
  }
}

export function createCanvasCrdtSession(options: CreateCanvasCrdtSessionOptions): CrdtSessionHandle {
  const {
    canvasId,
    canvasName,
    initialCanEdit,
    onStateChange,
    onRemoteDraft,
    onBaselineSynced,
    onBaselineConflict,
    onCapabilityChanged,
    onAccessRevoked,
    fetchTicket = defaultFetchTicket,
    WebSocketCtor = globalThis.WebSocket,
    wsBaseOrigin,
  } = options

  let serverDoc = new Y.Doc()
  let offlineDoc = new Y.Doc()
  let awareness = new Awareness(serverDoc)

  let destroyed = false
  const isDestroyed = () => destroyed
  let ws: WebSocket | null = null
  let connectAttempt = 0
  let hasCompletedInitialSync = false
  let appliedBaseVersion: number | null = null
  let appliedEpoch: number | null = null
  let pausedForBaselineConflict = false
  let pendingBaselineSyncReason: string | null = null
  let dependencyRetryCount = 0

  let flushTimer: ReturnType<typeof setTimeout> | null = null
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null
  let pingTimer: ReturnType<typeof setInterval> | null = null
  let awarenessTimer: ReturnType<typeof setTimeout> | null = null
  let lastAwarenessSentAt = 0

  let inFlightTxId: number | null = null
  let nextTxId = 1

  const formalBaseMaps = draftToCrdtMaps(options.formalDraft, canvasName)
  const initialLocalMaps = draftToCrdtMaps(options.initialLocalDraft, canvasName)
  let offlineBaseMaps: CrdtRootMaps | null = formalBaseMaps
  let pendingLocalMaps: CrdtRootMaps | null = crdtMapsEqual(formalBaseMaps, initialLocalMaps) ? null : initialLocalMaps
  const localAwareness: {
    cursor: CrdtCursorPoint | null
    selectedNodeId: string | null
    draggingNodeId: string | null
  } = {
    cursor: null,
    selectedNodeId: null,
    draggingNodeId: null,
  }

  let state: CrdtSessionState = {
    ...INITIAL_CRDT_SESSION_STATE,
    status: 'connecting',
    canEdit: initialCanEdit,
  }

  const emitState = (patch: Partial<CrdtSessionState>) => {
    if (destroyed) return
    state = { ...state, ...patch }
    onStateChange(state)
  }

  const syncAwarenessLibrary = (peers: CrdtRemotePeer[]) => {
    if (destroyed) return
    const selfPeer = peers.find((p) => p.isSelf)
    awareness.setLocalState({
      canvasId,
      connectionId: selfPeer?.connectionId ?? null,
      cursor: localAwareness.cursor,
      selectedNodeId: localAwareness.selectedNodeId,
      draggingNodeId: localAwareness.draggingNodeId,
      peerCount: peers.length,
    })
  }

  const clearTimers = () => {
    if (flushTimer !== null) {
      clearTimeout(flushTimer)
      flushTimer = null
    }
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
    if (pingTimer !== null) {
      clearInterval(pingTimer)
      pingTimer = null
    }
    if (awarenessTimer !== null) {
      clearTimeout(awarenessTimer)
      awarenessTimer = null
    }
  }

  const rebuildServerDoc = (snapshotPayload: Uint8Array) => {
    awareness.destroy()
    serverDoc.destroy()
    serverDoc = new Y.Doc()
    Y.applyUpdate(serverDoc, snapshotPayload)
    awareness = new Awareness(serverDoc)
    syncAwarenessLibrary(state.peers)
  }

  const resetOfflineDocFromServer = () => {
    offlineDoc.destroy()
    offlineDoc = new Y.Doc()
    Y.applyUpdate(offlineDoc, Y.encodeStateAsUpdate(serverDoc))
  }

  const sendAwarenessNow = () => {
    if (destroyed || !ws || ws.readyState !== WebSocketCtor.OPEN) return
    lastAwarenessSentAt = Date.now()
    const payload = {
      type: 'awareness',
      cursor: localAwareness.cursor
        ? { x: Math.round(localAwareness.cursor.x * 100) / 100, y: Math.round(localAwareness.cursor.y * 100) / 100 }
        : null,
      selected_node_id: localAwareness.selectedNodeId,
      dragging_node_id: state.canEdit ? localAwareness.draggingNodeId : null,
    }
    try {
      ws.send(JSON.stringify(payload))
    } catch {
      // ignore closed socket race
    }
  }

  const scheduleFlush = (delayMs = FLUSH_DEBOUNCE_MS) => {
    if (destroyed || pausedForBaselineConflict || !state.canEdit) return
    if (!ws || ws.readyState !== WebSocketCtor.OPEN || state.status !== 'connected') return
    if (inFlightTxId !== null || !pendingLocalMaps) return
    if (flushTimer !== null) {
      clearTimeout(flushTimer)
    }
    flushTimer = setTimeout(() => {
      flushTimer = null
      flushPendingDelta()
    }, delayMs)
  }

  const flushPendingDelta = () => {
    if (destroyed || pausedForBaselineConflict || !state.canEdit) return
    if (!ws || ws.readyState !== WebSocketCtor.OPEN || state.status !== 'connected') return
    if (!hasCompletedInitialSync || inFlightTxId !== null || !pendingLocalMaps) return
    if (appliedEpoch === null || appliedBaseVersion === null) return

    const targetMaps = pendingLocalMaps
    const delta = buildClockZeroDelta(serverDoc, targetMaps)
    if (!delta) {
      pendingLocalMaps = null
      offlineBaseMaps = readDocCrdtMaps(serverDoc)
      resetOfflineDocFromServer()
      if (state.pendingOfflineEdits) {
        emitState({ pendingOfflineEdits: false })
      }
      return
    }
    if (delta.byteLength > MAX_CLIENT_UPDATE_BYTES) {
      emitState({ notice: '单次协同草稿改动超过 256 KiB 上限，请减少单次批量修改后重试。' })
      return
    }

    const txId = nextTxId
    nextTxId = nextTxId >= 0x7fff_ffff ? 1 : nextTxId + 1
    inFlightTxId = txId
    const frame = encodeClientUpdateFrame(appliedEpoch, appliedBaseVersion, txId, delta)
    try {
      ws.send(frame)
    } catch {
      inFlightTxId = null
    }
  }

  const handleRevoked = (reason: string, message: string) => {
    if (destroyed || state.status === 'revoked') return
    clearTimers()
    pendingLocalMaps = null
    inFlightTxId = null
    if (ws) {
      const closing = ws
      ws = null
      try {
        closing.close(1000, 'revoked')
      } catch {
        // ignore
      }
    }
    emitState({
      status: 'revoked',
      canEdit: false,
      peers: [],
      pendingOfflineEdits: false,
      revokedReason: message,
      notice: message,
    })
    onAccessRevoked?.(reason, message)
  }

  const scheduleReconnect = () => {
    if (destroyed || state.status === 'revoked') return
    if (reconnectTimer !== null) return
    const baseDelay = RECONNECT_DELAYS_MS[Math.min(connectAttempt, RECONNECT_DELAYS_MS.length - 1)] ?? 12_000
    const jitter = Math.floor(Math.random() * 250)
    connectAttempt += 1
    emitState({
      status: 'reconnecting',
      peers: [],
      pendingOfflineEdits: Boolean(pendingLocalMaps),
    })
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null
      void connect()
    }, baseDelay + jitter)
  }

  const handleSnapshotFrame = (frame: Extract<DecodedServerFrame, { kind: 'snapshot' }>) => {
    // 必须对比上一帧已实际落入 serverDoc 的基线，绝不可信任此前 welcome 预先写入的元数据，
    // 防止重连期间正式版本推进（v1 -> v2）被误判为同基线重连。
    const baselineAdvanced =
      appliedBaseVersion !== null &&
      appliedEpoch !== null &&
      (frame.baseVersion !== appliedBaseVersion || frame.epoch !== appliedEpoch)

    const isFirstEverSync = !hasCompletedInitialSync
    const hadBaselineChangeNotice = pendingBaselineSyncReason !== null
    pendingBaselineSyncReason = null

    rebuildServerDoc(frame.payload)
    const newServerMaps = readDocCrdtMaps(serverDoc)
    hasCompletedInitialSync = true
    inFlightTxId = null

    emitState({
      status: 'connected',
      serverEpoch: frame.epoch,
      baseVersion: frame.baseVersion,
      seq: frame.seq,
      lastSyncMode: 'snapshot',
    })

    // 情况 1：本地没有待同步离线修改 -> 直接无缝采纳服务端最新权威快照
    if (!pendingLocalMaps || crdtMapsEqual(pendingLocalMaps, newServerMaps)) {
      appliedBaseVersion = frame.baseVersion
      appliedEpoch = frame.epoch
      pendingLocalMaps = null
      offlineBaseMaps = newServerMaps
      resetOfflineDocFromServer()
      pausedForBaselineConflict = false
      const shouldNotifyBaseline = (baselineAdvanced || hadBaselineChangeNotice) && !isFirstEverSync
      emitState({
        pendingOfflineEdits: false,
        baselineConflictVersion: null,
        notice: shouldNotifyBaseline ? `画布已同步至最新正式版本 v${String(frame.baseVersion)}。` : null,
      })
      // 首次握手若服务端权威快照与本端已加载的正式版完全等价（无未发布协同改动），跳过冗余应用，避免节点数组排序差触发误判未保存草稿
      if (!(isFirstEverSync && crdtMapsEqual(formalBaseMaps, newServerMaps))) {
        onRemoteDraft(crdtMapsToDraft(newServerMaps), {
          reason: shouldNotifyBaseline ? 'baseline_sync' : 'snapshot',
        })
      }
      if (shouldNotifyBaseline) {
        onBaselineSynced?.(frame.baseVersion, false)
      }
      return
    }

    // 情况 2：本地存在未同步/离线修改且用户为只读 -> 不允许覆盖，退回服务端权威视图
    if (!state.canEdit) {
      appliedBaseVersion = frame.baseVersion
      appliedEpoch = frame.epoch
      pendingLocalMaps = null
      offlineBaseMaps = newServerMaps
      resetOfflineDocFromServer()
      emitState({ pendingOfflineEdits: false, baselineConflictVersion: null })
      onRemoteDraft(crdtMapsToDraft(newServerMaps), { reason: 'snapshot' })
      return
    }

    // 情况 3：同正式基线重连（epoch 与 baseVersion 未推进）-> 通过真实 Yjs Y.applyUpdate 与三方映射无冲突收敛
    // 无论是否对某个节点 A 存在同基线冲突，均基于 mergedResult.merged 保留远端所有独立新增/修改的节点（如 B），
    // 严禁用未融合的整份 pendingLocalMaps 直接对 newServerMaps 做 diff 导致远端独立改动被误删或覆盖。
    if (!baselineAdvanced && !hadBaselineChangeNotice) {
      appliedBaseVersion = frame.baseVersion
      appliedEpoch = frame.epoch
      Y.applyUpdate(offlineDoc, frame.payload)
      const baseForMerge = offlineBaseMaps ?? formalBaseMaps
      const mergedResult = threeWayMergeCrdtMaps(baseForMerge, newServerMaps, pendingLocalMaps, {
        conflictPolicy: 'local',
      })
      pendingLocalMaps = crdtMapsEqual(newServerMaps, mergedResult.merged) ? null : mergedResult.merged
      offlineBaseMaps = newServerMaps
      resetOfflineDocFromServer()
      if (pendingLocalMaps) {
        applyMapsDiffToDoc(offlineDoc, newServerMaps, pendingLocalMaps)
      }
      pausedForBaselineConflict = false
      emitState({
        pendingOfflineEdits: Boolean(pendingLocalMaps),
        baselineConflictVersion: null,
        notice: isFirstEverSync
          ? null
          : mergedResult.hasConflicts
            ? '实时协同已恢复，已保留远端独立修改并同步本端最新编辑。'
            : '实时协同已恢复，离线编辑正在自动合并。',
      })
      onRemoteDraft(crdtMapsToDraft(mergedResult.merged), { reason: 'auto_merge' })
      if (pendingLocalMaps) {
        scheduleFlush(10)
      }
      return
    }

    // 情况 4：离线/断线期间正式基线已推进（v1 -> v2）-> 三方对比，严禁旧版本覆盖新正式版本！
    const baseForThreeWay = offlineBaseMaps ?? formalBaseMaps
    const mergeRes = threeWayMergeCrdtMaps(baseForThreeWay, newServerMaps, pendingLocalMaps)
    if (!mergeRes.hasConflicts) {
      // 无实体冲突：在最新正式版本 v2 之上自动合并离线非冲突改动并推送至新 epoch
      appliedBaseVersion = frame.baseVersion
      appliedEpoch = frame.epoch
      pendingLocalMaps = mergeRes.merged
      offlineBaseMaps = newServerMaps
      resetOfflineDocFromServer()
      applyMapsDiffToDoc(offlineDoc, newServerMaps, mergeRes.merged)
      pausedForBaselineConflict = false
      emitState({
        pendingOfflineEdits: !crdtMapsEqual(newServerMaps, mergeRes.merged),
        baselineConflictVersion: null,
        notice: `画布已更新至正式版本 v${String(frame.baseVersion)}，您的离线修改已无冲突合并。`,
      })
      onRemoteDraft(crdtMapsToDraft(mergeRes.merged), { reason: 'auto_merge' })
      onBaselineSynced?.(frame.baseVersion, true)
      scheduleFlush(10)
    } else {
      // 存在实体冲突：绝不静默丢弃本地编辑、绝不覆盖新正式版本 -> 暂停外发并交由三方冲突合并弹窗裁决
      pausedForBaselineConflict = true
      emitState({
        pendingOfflineEdits: true,
        baselineConflictVersion: frame.baseVersion,
        notice: `画布已发布正式版本 v${String(frame.baseVersion)}，与您的本地未保存修改存在冲突，请打开「合并冲突」逐项裁决。`,
      })
      onBaselineConflict?.(frame.baseVersion, mergeRes.conflictKeys)
    }
  }

  /** 处理服务端在同 epoch 窗口内下发的 State Vector 差分同步帧（0x05），原地应用无需重建整份快照。 */
  const handleSyncDiffFrame = (frame: Extract<DecodedServerFrame, { kind: 'sync_diff' }>) => {
    if (
      appliedEpoch === null ||
      appliedBaseVersion === null ||
      frame.epoch !== appliedEpoch ||
      frame.baseVersion !== appliedBaseVersion
    ) {
      return
    }
    if (frame.payload.byteLength > 0) {
      Y.applyUpdate(serverDoc, frame.payload)
    }
    const newServerMaps = readDocCrdtMaps(serverDoc)
    hasCompletedInitialSync = true
    inFlightTxId = null
    pendingBaselineSyncReason = null

    emitState({
      status: 'connected',
      serverEpoch: frame.epoch,
      baseVersion: frame.baseVersion,
      seq: frame.seq,
      lastSyncMode: 'diff',
    })

    if (!pendingLocalMaps || crdtMapsEqual(pendingLocalMaps, newServerMaps)) {
      pendingLocalMaps = null
      offlineBaseMaps = newServerMaps
      resetOfflineDocFromServer()
      pausedForBaselineConflict = false
      emitState({
        pendingOfflineEdits: false,
        baselineConflictVersion: null,
      })
      if (frame.payload.byteLength > 0) {
        onRemoteDraft(crdtMapsToDraft(newServerMaps), { reason: 'update' })
      }
      return
    }

    if (!state.canEdit) {
      pendingLocalMaps = null
      offlineBaseMaps = newServerMaps
      resetOfflineDocFromServer()
      emitState({ pendingOfflineEdits: false, baselineConflictVersion: null })
      onRemoteDraft(crdtMapsToDraft(newServerMaps), { reason: 'update' })
      return
    }

    if (frame.payload.byteLength > 0) {
      Y.applyUpdate(offlineDoc, frame.payload)
    }
    const baseForMerge = offlineBaseMaps ?? formalBaseMaps
    const mergedResult = threeWayMergeCrdtMaps(baseForMerge, newServerMaps, pendingLocalMaps, {
      conflictPolicy: 'local',
    })
    pendingLocalMaps = crdtMapsEqual(newServerMaps, mergedResult.merged) ? null : mergedResult.merged
    offlineBaseMaps = newServerMaps
    resetOfflineDocFromServer()
    if (pendingLocalMaps) {
      applyMapsDiffToDoc(offlineDoc, newServerMaps, pendingLocalMaps)
    }
    pausedForBaselineConflict = false
    emitState({
      pendingOfflineEdits: Boolean(pendingLocalMaps),
      baselineConflictVersion: null,
      notice: mergedResult.hasConflicts
        ? '实时协同已差分恢复，已保留远端独立修改并同步本端最新编辑。'
        : '实时协同已差分恢复，离线编辑正在自动合并。',
    })
    onRemoteDraft(crdtMapsToDraft(mergedResult.merged), { reason: 'auto_merge' })
    if (pendingLocalMaps) {
      scheduleFlush(10)
    }
  }

  const handleServerUpdateFrame = (frame: Extract<DecodedServerFrame, { kind: 'server_update' }>) => {
    if (state.serverEpoch !== null && frame.epoch !== state.serverEpoch) {
      return
    }
    const prevServerMaps = readDocCrdtMaps(serverDoc)
    Y.applyUpdate(serverDoc, frame.payload)
    const nextServerMaps = readDocCrdtMaps(serverDoc)

    if (frame.isSelfOrigin && frame.clientTxId === inFlightTxId) {
      inFlightTxId = null
      dependencyRetryCount = 0
    }

    emitState({
      seq: Math.max(state.seq, frame.seq),
      baseVersion: frame.baseVersion,
      serverEpoch: frame.epoch,
    })

    if (frame.isSelfOrigin) {
      offlineBaseMaps = nextServerMaps
      if (pendingLocalMaps && crdtMapsEqual(pendingLocalMaps, nextServerMaps)) {
        pendingLocalMaps = null
        resetOfflineDocFromServer()
        if (state.pendingOfflineEdits) {
          emitState({ pendingOfflineEdits: false })
        }
      } else if (pendingLocalMaps) {
        // 本端在途期间又产生了更新的局部编辑，立即发送下一笔单飞增量
        scheduleFlush(10)
      }
      return
    }

    // 远端协作者增量
    if (!pendingLocalMaps) {
      offlineBaseMaps = nextServerMaps
      resetOfflineDocFromServer()
      onRemoteDraft(crdtMapsToDraft(nextServerMaps), { reason: 'update' })
      return
    }

    // 本端同时存在尚未确认的局部改动：以 prevServerMaps 为共同基线即时融合远端变更，避免互相覆盖
    const mergedRes = threeWayMergeCrdtMaps(prevServerMaps, nextServerMaps, pendingLocalMaps, {
      conflictPolicy: 'local',
    })
    pendingLocalMaps = crdtMapsEqual(nextServerMaps, mergedRes.merged) ? null : mergedRes.merged
    offlineBaseMaps = nextServerMaps
    onRemoteDraft(crdtMapsToDraft(mergedRes.merged), { reason: 'update' })
    if (inFlightTxId === null && pendingLocalMaps) {
      scheduleFlush(10)
    }
  }

  const handleJsonMessage = (rawText: string) => {
    let msg: Record<string, unknown>
    try {
      const parsed: unknown = JSON.parse(rawText)
      if (!isPlainObject(parsed)) return
      msg = parsed
    } catch {
      return
    }
    const msgType = msg.type

    if (msgType === 'welcome') {
      const canEdit = Boolean(msg.can_edit)
      const peers = parseServerPeers(msg.peers)
      const awaitingSyncVector = Boolean(msg.awaiting_sync_vector)
      connectAttempt = 0
      syncAwarenessLibrary(peers)
      emitState({
        status: 'connected',
        canEdit,
        baseVersion: typeof msg.base_version === 'number' ? msg.base_version : state.baseVersion,
        serverEpoch: typeof msg.epoch === 'number' ? msg.epoch : state.serverEpoch,
        seq: awaitingSyncVector ? state.seq : typeof msg.seq === 'number' ? msg.seq : state.seq,
        peers,
        revokedReason: null,
      })
      if (
        awaitingSyncVector &&
        ws &&
        ws.readyState === WebSocketCtor.OPEN &&
        hasCompletedInitialSync &&
        appliedEpoch !== null &&
        appliedBaseVersion !== null
      ) {
        const sv = Y.encodeStateVector(serverDoc)
        if (sv.byteLength <= MAX_STATE_VECTOR_BYTES) {
          try {
            ws.send(encodeClientSyncVectorFrame(appliedEpoch, appliedBaseVersion, state.seq, sv))
          } catch {
            // ignore closed socket race
          }
        }
      }
      sendAwarenessNow()
      return
    }

    if (msgType === 'awareness_state') {
      const peers = parseServerPeers(msg.peers)
      syncAwarenessLibrary(peers)
      emitState({ peers })
      return
    }

    if (msgType === 'peer_left') {
      const leftId = typeof msg.connection_id === 'string' ? msg.connection_id : ''
      if (leftId) {
        const nextPeers = state.peers.filter((p) => p.connectionId !== leftId)
        syncAwarenessLibrary(nextPeers)
        emitState({ peers: nextPeers })
      }
      return
    }

    if (msgType === 'update_ack') {
      const ackTxId = typeof msg.client_tx_id === 'number' ? msg.client_tx_id : -1
      const applied = Boolean(msg.applied)
      // applied=true 时服务端紧随其后下发本端 0x03 洁净增量帧，必须等待 0x03 更新完 serverDoc 后
      // 再清空 inFlightTxId 并续发下一笔，防止基于旧 serverDoc 构造增量导致时钟错位或覆盖。
      // 仅当 applied=false（服务端判定无变更、不会下发 0x03 帧）时在此直接结束单飞状态。
      if (!applied && ackTxId === inFlightTxId) {
        inFlightTxId = null
        dependencyRetryCount = 0
        if (pendingLocalMaps && crdtMapsEqual(pendingLocalMaps, readDocCrdtMaps(serverDoc))) {
          pendingLocalMaps = null
          emitState({ pendingOfflineEdits: false })
        } else if (pendingLocalMaps) {
          scheduleFlush(15)
        }
      }
      return
    }

    if (msgType === 'update_rejected') {
      const rejTxId = typeof msg.client_tx_id === 'number' ? msg.client_tx_id : -1
      const code = typeof msg.code === 'string' ? msg.code : 'rejected'
      const message = typeof msg.message === 'string' ? msg.message : '本次协同草稿写入未通过校验'
      if (rejTxId === inFlightTxId || rejTxId === 0) {
        inFlightTxId = null
      }
      if (code === 'baseline_conflict') {
        pendingBaselineSyncReason = 'baseline_conflict'
        pausedForBaselineConflict = true
        return
      }
      if (code === 'unsatisfied_dependency') {
        if (dependencyRetryCount < MAX_DEPENDENCY_RETRIES) {
          dependencyRetryCount += 1
        } else {
          pendingLocalMaps = null
          emitState({ notice: message, pendingOfflineEdits: false })
        }
        return
      }
      if (code === 'rate_limited') {
        scheduleFlush(350)
        return
      }
      if (code === 'read_only_connection') {
        pendingLocalMaps = null
        emitState({ canEdit: false, pendingOfflineEdits: false, notice: message })
        onCapabilityChanged?.(false, code)
        return
      }
      // 其余确定性校验/权限拒绝不无限重试，提示明确中文原因
      pendingLocalMaps = null
      emitState({ pendingOfflineEdits: false, notice: message })
      return
    }

    if (msgType === 'baseline_changed') {
      pendingBaselineSyncReason = typeof msg.reason === 'string' ? msg.reason : 'saved'
      return
    }

    if (msgType === 'capability_changed') {
      const nextCanEdit = Boolean(msg.can_edit)
      const reason = typeof msg.reason === 'string' ? msg.reason : 'permission_changed'
      if (!nextCanEdit) {
        pendingLocalMaps = null
        inFlightTxId = null
      }
      emitState({
        canEdit: nextCanEdit,
        pendingOfflineEdits: nextCanEdit ? state.pendingOfflineEdits : false,
        notice: nextCanEdit ? '已恢复该画布的实时协同编辑权限。' : '您的画布编辑权限已降级为只读实时视图。',
      })
      onCapabilityChanged?.(nextCanEdit, reason)
      return
    }

    if (msgType === 'access_revoked') {
      const reason = typeof msg.reason === 'string' ? msg.reason : 'permission_revoked'
      const message = typeof msg.message === 'string' ? msg.message : '您的画布访问权限已撤销，实时协同连接已断开。'
      handleRevoked(reason, message)
    }
  }

  const connect = async () => {
    if (destroyed || state.status === 'revoked') return
    emitState({ status: hasCompletedInitialSync ? 'reconnecting' : 'connecting' })

    let ticketRes: WsTicketProviderResult
    try {
      ticketRes = await fetchTicket(canvasId)
    } catch (error: unknown) {
      if (isDestroyed()) return
      if (error instanceof ApiError && (error.status === 401 || error.status === 403 || error.status === 404)) {
        const msg =
          error.status === 401
            ? '登录会话已失效，实时协同连接已停止。'
            : '您已无权访问该画布或画布已被删除，实时协同连接已停止。'
        handleRevoked(error.status === 401 ? 'session_revoked' : 'permission_revoked', msg)
        return
      }
      scheduleReconnect()
      return
    }

    if (isDestroyed()) return
    emitState({
      canEdit: ticketRes.can_edit,
      baseVersion: state.baseVersion ?? ticketRes.base_version,
      serverEpoch: state.serverEpoch ?? ticketRes.server_epoch,
    })

    const wsUrl = resolveWebSocketUrl(ticketRes.ws_path, wsBaseOrigin)
    const canRequestDiffSync =
      hasCompletedInitialSync && appliedEpoch !== null && appliedBaseVersion !== null && !pausedForBaselineConflict
    const subprotocols = canRequestDiffSync
      ? [ticketRes.protocol, WS_DIFF_SYNC_SUBPROTOCOL, `ticket.${ticketRes.ticket}`]
      : [ticketRes.protocol, `ticket.${ticketRes.ticket}`]
    let socket: WebSocket
    try {
      socket = new WebSocketCtor(wsUrl, subprotocols)
    } catch {
      scheduleReconnect()
      return
    }

    socket.binaryType = 'arraybuffer'
    ws = socket

    socket.onopen = () => {
      if (destroyed || ws !== socket) {
        socket.close(1000, 'stale')
        return
      }
      if (pingTimer !== null) clearInterval(pingTimer)
      pingTimer = setInterval(() => {
        if (ws === socket && socket.readyState === WebSocketCtor.OPEN) {
          try {
            socket.send(JSON.stringify({ type: 'ping', ts: Date.now() }))
          } catch {
            // ignore
          }
        }
      }, WS_PING_INTERVAL_MS)
    }

    socket.onmessage = (event: MessageEvent) => {
      if (destroyed || ws !== socket) return
      const data: unknown = event.data
      if (typeof data === 'string') {
        handleJsonMessage(data)
        return
      }
      if (data instanceof ArrayBuffer || data instanceof Uint8Array) {
        try {
          const decoded = decodeServerBinaryFrame(data)
          if (decoded.kind === 'snapshot') {
            handleSnapshotFrame(decoded)
          } else if (decoded.kind === 'sync_diff') {
            handleSyncDiffFrame(decoded)
          } else {
            handleServerUpdateFrame(decoded)
          }
        } catch {
          // 忽略格式异常帧，等待下一次快照校准
        }
        return
      }
      if (typeof Blob !== 'undefined' && data instanceof Blob) {
        void data.arrayBuffer().then((buf) => {
          if (destroyed || ws !== socket) return
          try {
            const decoded = decodeServerBinaryFrame(buf)
            if (decoded.kind === 'snapshot') {
              handleSnapshotFrame(decoded)
            } else if (decoded.kind === 'sync_diff') {
              handleSyncDiffFrame(decoded)
            } else {
              handleServerUpdateFrame(decoded)
            }
          } catch {
            // ignore
          }
        })
      }
    }

    socket.onclose = (event: CloseEvent) => {
      if (ws === socket) {
        ws = null
      }
      if (pingTimer !== null) {
        clearInterval(pingTimer)
        pingTimer = null
      }
      inFlightTxId = null
      if (destroyed || state.status === 'revoked') return
      if (event.code === 4401 || event.code === 4403) {
        const msg =
          event.code === 4401
            ? '登录会话已失效或票据已作废，实时协同连接已断开。'
            : '您已失去该画布或依赖数据源的访问权限，实时协同连接已断开。'
        handleRevoked(event.reason || (event.code === 4401 ? 'session_revoked' : 'permission_revoked'), msg)
        return
      }
      scheduleReconnect()
    }

    socket.onerror = () => {
      // 具体断线原因与重连由 onclose 统一接管，避免重复调度
    }
  }

  const handleBrowserOffline = () => {
    if (destroyed || state.status === 'revoked') return
    if (pingTimer !== null) {
      clearInterval(pingTimer)
      pingTimer = null
    }
    if (flushTimer !== null) {
      clearTimeout(flushTimer)
      flushTimer = null
    }
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
    inFlightTxId = null
    if (ws) {
      const closing = ws
      ws = null
      closing.onopen = null
      closing.onmessage = null
      closing.onclose = null
      closing.onerror = null
      try {
        closing.close(1000, 'browser_offline')
      } catch {
        // ignore
      }
    }
    emitState({
      status: 'reconnecting',
      peers: [],
      pendingOfflineEdits: Boolean(pendingLocalMaps),
    })
  }

  const handleBrowserOnline = () => {
    if (destroyed || state.status === 'revoked') return
    if (state.status === 'connected' && ws && ws.readyState === WebSocketCtor.OPEN) return
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
    connectAttempt = 0
    void connect()
  }

  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('offline', handleBrowserOffline)
    window.addEventListener('online', handleBrowserOnline)
  }

  void connect()

  return {
    pushLocalDraft(draft: CrdtDraftSnapshot) {
      if (destroyed || !state.canEdit || state.status === 'revoked') return
      const nextMaps = draftToCrdtMaps(draft, canvasName)
      const currentServerMaps = readDocCrdtMaps(serverDoc)

      if (hasCompletedInitialSync && inFlightTxId === null && crdtMapsEqual(nextMaps, currentServerMaps)) {
        pendingLocalMaps = null
        if (state.pendingOfflineEdits) {
          emitState({ pendingOfflineEdits: false })
        }
        return
      }

      if (!offlineBaseMaps && hasCompletedInitialSync) {
        offlineBaseMaps = currentServerMaps
      }
      pendingLocalMaps = nextMaps
      applyMapsDiffToDoc(offlineDoc, readDocCrdtMaps(offlineDoc), nextMaps)

      if (state.status !== 'connected' || !ws || ws.readyState !== WebSocketCtor.OPEN) {
        if (!state.pendingOfflineEdits) {
          emitState({ pendingOfflineEdits: true })
        }
        return
      }
      scheduleFlush(FLUSH_DEBOUNCE_MS)
    },

    updateAwareness(patch: CrdtAwarenessInput) {
      if (destroyed || state.status === 'revoked') return
      const selectionOrDragChanged =
        (patch.selectedNodeId !== undefined && patch.selectedNodeId !== localAwareness.selectedNodeId) ||
        (patch.draggingNodeId !== undefined && patch.draggingNodeId !== localAwareness.draggingNodeId)

      if (patch.cursor !== undefined) {
        localAwareness.cursor = patch.cursor
      }
      if (patch.selectedNodeId !== undefined) {
        localAwareness.selectedNodeId = patch.selectedNodeId
      }
      if (patch.draggingNodeId !== undefined) {
        localAwareness.draggingNodeId = patch.draggingNodeId
      }
      syncAwarenessLibrary(state.peers)

      if (selectionOrDragChanged || patch.cursor === null) {
        if (awarenessTimer !== null) {
          clearTimeout(awarenessTimer)
          awarenessTimer = null
        }
        sendAwarenessNow()
        return
      }

      const elapsed = Date.now() - lastAwarenessSentAt
      if (elapsed >= AWARENESS_THROTTLE_MS) {
        sendAwarenessNow()
      } else if (awarenessTimer === null) {
        awarenessTimer = setTimeout(() => {
          awarenessTimer = null
          sendAwarenessNow()
        }, AWARENESS_THROTTLE_MS - elapsed)
      }
    },

    reconnect() {
      if (destroyed || state.status === 'revoked') return
      if (reconnectTimer !== null) {
        clearTimeout(reconnectTimer)
        reconnectTimer = null
      }
      connectAttempt = 0
      if (ws) {
        try {
          ws.close(1000, 'manual_reconnect')
        } catch {
          // ignore
        }
        ws = null
      }
      void connect()
    },

    destroy() {
      if (destroyed) return
      destroyed = true
      clearTimers()
      if (typeof window !== 'undefined' && typeof window.removeEventListener === 'function') {
        window.removeEventListener('offline', handleBrowserOffline)
        window.removeEventListener('online', handleBrowserOnline)
      }
      if (ws) {
        const closing = ws
        ws = null
        closing.onopen = null
        closing.onmessage = null
        closing.onclose = null
        closing.onerror = null
        try {
          closing.close(1000, 'destroyed')
        } catch {
          // ignore
        }
      }
      awareness.destroy()
      serverDoc.destroy()
      offlineDoc.destroy()
      pendingLocalMaps = null
      offlineBaseMaps = null
      inFlightTxId = null
    },

    getState() {
      return state
    },
  }
}
