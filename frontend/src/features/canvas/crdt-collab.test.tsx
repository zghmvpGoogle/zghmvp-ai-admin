import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import * as Y from 'yjs'

import { ErrorCode, type Plan } from '@/api/generated/model'
import { ApiError } from '@/lib/api-client'
import { CollabCursorsOverlay } from './CollabCursorsOverlay'
import { CollabPresenceBar } from './CollabPresenceBar'
import {
  buildClockZeroDelta,
  canonicalJson,
  createCanvasCrdtSession,
  crdtMapsToDraft,
  decodeServerBinaryFrame,
  draftToCrdtMaps,
  encodeClientSyncVectorFrame,
  encodeClientUpdateFrame,
  FRAME_SERVER_UPDATE,
  FRAME_SNAPSHOT,
  FRAME_SYNC_DIFF,
  readDocCrdtMaps,
  threeWayMergeCrdtMaps,
  WS_DIFF_SYNC_SUBPROTOCOL,
  type CrdtRootMaps,
  type WsTicketProviderResult,
} from './crdt-collab'
import type { CrdtDraftSnapshot, CrdtRemotePeer, CrdtSessionState } from './crdt-collab-types'

function must<T>(value: T | undefined, label = 'value'): T {
  if (value === undefined) {
    throw new Error(`Expected ${label} to be defined`)
  }
  return value
}

function buildSnapshotFrame(epoch: number, baseVersion: number, seq: number, payload: Uint8Array): Uint8Array {
  const frame = new Uint8Array(17 + payload.byteLength)
  const view = new DataView(frame.buffer)
  view.setUint8(0, FRAME_SNAPSHOT)
  view.setUint32(1, epoch, false)
  view.setUint32(5, baseVersion, false)
  view.setBigUint64(9, BigInt(seq), false)
  frame.set(payload, 17)
  return frame
}

function buildServerUpdateFrame(
  epoch: number,
  baseVersion: number,
  seq: number,
  clientTxId: number,
  isSelfOrigin: boolean,
  payload: Uint8Array,
): Uint8Array {
  const frame = new Uint8Array(22 + payload.byteLength)
  const view = new DataView(frame.buffer)
  view.setUint8(0, FRAME_SERVER_UPDATE)
  view.setUint32(1, epoch, false)
  view.setUint32(5, baseVersion, false)
  view.setBigUint64(9, BigInt(seq), false)
  view.setUint32(17, clientTxId, false)
  view.setUint8(21, isSelfOrigin ? 1 : 0)
  frame.set(payload, 22)
  return frame
}

function decodeClientFrame(raw: Uint8Array) {
  const view = new DataView(raw.buffer, raw.byteOffset, raw.byteLength)
  return {
    tag: view.getUint8(0),
    epoch: view.getUint32(1, false),
    baseVersion: view.getUint32(5, false),
    clientTxId: view.getUint32(9, false),
    payload: raw.slice(13),
  }
}

function buildServerAuthoritativeDoc(maps: CrdtRootMaps): Y.Doc {
  const doc = new Y.Doc()
  doc.clientID = 0xffffffff
  doc.transact(() => {
    for (const rootName of ['nodes', 'positions', 'edges', 'groups', 'parameters', 'meta'] as const) {
      const ymap = doc.getMap<string>(rootName)
      for (const [k, v] of Object.entries(maps[rootName])) {
        ymap.set(k, v)
      }
    }
  })
  return doc
}

function applyClientDeltaCleanRoom(serverDoc: Y.Doc, rawDelta: Uint8Array): Uint8Array {
  const sandbox = new Y.Doc()
  Y.applyUpdate(sandbox, Y.encodeStateAsUpdate(serverDoc))
  Y.applyUpdate(sandbox, rawDelta)
  const nextMaps = readDocCrdtMaps(sandbox)
  sandbox.destroy()

  const beforeSv = Y.encodeStateVector(serverDoc)
  const beforeMaps = readDocCrdtMaps(serverDoc)
  serverDoc.transact(() => {
    for (const rootName of ['nodes', 'positions', 'edges', 'groups', 'parameters', 'meta'] as const) {
      const ymap = serverDoc.getMap<string>(rootName)
      const cur = beforeMaps[rootName]
      const nxt = nextMaps[rootName]
      for (const key of Object.keys(cur)) {
        if (!Object.hasOwn(nxt, key)) ymap.delete(key)
      }
      for (const [key, val] of Object.entries(nxt)) {
        if (cur[key] !== val) ymap.set(key, val)
      }
    }
  })
  return Y.encodeStateAsUpdate(serverDoc, beforeSv)
}

function makePlan(
  nodes: Array<{ id: string; label?: string; datasetId?: string }>,
  positions?: Record<string, { x: number; y: number }>,
): Plan {
  return {
    schema_version: 2,
    nodes: nodes.map((n) => ({
      id: n.id,
      type: 'dataset' as const,
      config_version: 1,
      ...(n.label ? { label: n.label } : {}),
      config: { dataset_id: n.datasetId ?? '00000000-0000-0000-0000-000000000001' },
    })),
    edges: [],
    positions: positions ?? Object.fromEntries(nodes.map((n, idx) => [n.id, { x: idx * 200, y: 100 }])),
  }
}

class FakeWebSocket {
  static readonly CONNECTING = 0
  static readonly OPEN = 1
  static readonly CLOSING = 2
  static readonly CLOSED = 3

  readonly CONNECTING = 0
  readonly OPEN = 1
  readonly CLOSING = 2
  readonly CLOSED = 3

  static instances: FakeWebSocket[] = []

  readyState = FakeWebSocket.CONNECTING
  binaryType: BinaryType = 'arraybuffer'
  url: string
  protocols: string | string[] | undefined
  sentFrames: Array<string | Uint8Array> = []
  onopen: ((event: Event) => void) | null = null
  onmessage: ((event: MessageEvent) => void) | null = null
  onclose: ((event: CloseEvent) => void) | null = null
  onerror: ((event: Event) => void) | null = null

  constructor(url: string, protocols?: string | string[]) {
    this.url = url
    this.protocols = protocols
    FakeWebSocket.instances.push(this)
  }

  send(data: string | ArrayBufferLike | Blob | ArrayBufferView): void {
    if (typeof data === 'string') {
      this.sentFrames.push(data)
    } else if (data instanceof Uint8Array) {
      this.sentFrames.push(new Uint8Array(data))
    } else if (ArrayBuffer.isView(data)) {
      this.sentFrames.push(new Uint8Array(data.buffer, data.byteOffset, data.byteLength))
    } else if (data instanceof ArrayBuffer) {
      this.sentFrames.push(new Uint8Array(data))
    }
  }

  close(code = 1000, reason = ''): void {
    if (this.readyState === FakeWebSocket.CLOSED) return
    this.readyState = FakeWebSocket.CLOSED
    this.onclose?.({ code, reason } as CloseEvent)
  }

  emitOpen(): void {
    this.readyState = FakeWebSocket.OPEN
    this.onopen?.(new Event('open'))
  }

  emitJson(payload: Record<string, unknown>): void {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent)
  }

  emitBinary(bytes: Uint8Array): void {
    this.onmessage?.({
      data: bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength),
    } as MessageEvent)
  }

  emitClose(code: number, reason = ''): void {
    this.readyState = FakeWebSocket.CLOSED
    this.onclose?.({ code, reason } as CloseEvent)
  }
}

async function flushMicrotasks(): Promise<void> {
  await Promise.resolve()
  await Promise.resolve()
  await Promise.resolve()
}

describe('BL-032C 画布实时 CRDT 协同客户端引擎与多光标浮层', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    FakeWebSocket.instances = []
  })

  afterEach(() => {
    cleanup()
    vi.useRealTimers()
  })

  it('规范化 6 根映射、裁剪 Excel 临时样本字段，并保持二进制帧编解码一致', () => {
    const draft: CrdtDraftSnapshot = {
      canvasName: ' 销售协同画布 ',
      parameters: [
        { name: 'region', kind: 'dimension', default_value: '华东' },
        { name: 'opt_num', kind: 'number', default_value: null },
      ],
      plan: {
        schema_version: 2,
        nodes: [
          {
            id: 'excel_1',
            type: 'excel',
            config_version: 1,
            label: ' 临时表 ',
            config: {
              columns: { region: 'dimension', amount: 'measure' },
              rows: [['leak']],
              ticket: 'secret-token',
            },
          } as unknown as Plan['nodes'][number],
        ],
        edges: [],
        positions: {
          excel_1: { x: 120.6, y: -45.2 },
          orphan_node: { x: 999, y: 999 },
        },
      },
    }

    const maps = draftToCrdtMaps(draft)
    expect(maps.meta).toEqual({ schema_version: '2', name: '销售协同画布' })
    expect(Object.keys(maps.positions)).toEqual(['excel_1'])
    expect(JSON.parse(maps.positions.excel_1 ?? '')).toEqual({ x: 121, y: -45 })

    const nodeObj = JSON.parse(maps.nodes.excel_1 ?? '') as { config: Record<string, unknown>; label?: string }
    expect(nodeObj.label).toBe('临时表')
    expect(nodeObj.config).toEqual({ columns: { region: 'dimension', amount: 'measure' } })
    expect('rows' in nodeObj.config).toBe(false)
    expect('ticket' in nodeObj.config).toBe(false)
    expect(maps.parameters.opt_num).toBe(canonicalJson({ name: 'opt_num', kind: 'number' }))

    const restored = crdtMapsToDraft(maps)
    expect(restored.canvasName).toBe('销售协同画布')
    expect(restored.plan.nodes).toHaveLength(1)
    expect(restored.parameters).toHaveLength(2)

    const clientFrame = encodeClientUpdateFrame(3, 5, 42, new Uint8Array([1, 2, 3]))
    expect(decodeClientFrame(clientFrame)).toEqual({
      tag: 0x02,
      epoch: 3,
      baseVersion: 5,
      clientTxId: 42,
      payload: new Uint8Array([1, 2, 3]),
    })

    const snapFrame = decodeServerBinaryFrame(buildSnapshotFrame(2, 4, 99, new Uint8Array([9, 8])))
    expect(snapFrame).toEqual({
      kind: 'snapshot',
      epoch: 2,
      baseVersion: 4,
      seq: 99,
      payload: new Uint8Array([9, 8]),
    })

    const updFrame = decodeServerBinaryFrame(buildServerUpdateFrame(2, 4, 100, 7, true, new Uint8Array([7])))
    expect(updFrame).toEqual({
      kind: 'server_update',
      epoch: 2,
      baseVersion: 4,
      seq: 100,
      clientTxId: 7,
      isSelfOrigin: true,
      payload: new Uint8Array([7]),
    })
  })

  it('同基线断线重连时 A 节点冲突且远端独立新增/编辑 B：必须保留 B 并同步到 UI，绝不覆盖或删除 B', async () => {
    const baseDraft: CrdtDraftSnapshot = {
      canvasName: '同基线重连画布',
      plan: makePlan([{ id: 'node_a', label: 'A 初始' }]),
      parameters: [],
    }
    const baseMaps = draftToCrdtMaps(baseDraft)
    const serverDoc = buildServerAuthoritativeDoc(baseMaps)

    const ticketResult: WsTicketProviderResult = {
      ticket: 'tkt-1',
      protocol: 'zghmvp-crdt.v1',
      ws_path: '/api/v1/tenant/analysis/canvases/c1/collab/ws',
      base_version: 1,
      server_epoch: 1,
      can_edit: true,
    }

    const remoteDrafts: CrdtDraftSnapshot[] = []
    const states: CrdtSessionState[] = []
    const session = createCanvasCrdtSession({
      canvasId: 'c1',
      formalDraft: baseDraft,
      initialLocalDraft: baseDraft,
      canvasName: '同基线重连画布',
      initialCanEdit: true,
      fetchTicket: vi.fn(() => Promise.resolve(ticketResult)),
      WebSocketCtor: FakeWebSocket as unknown as typeof WebSocket,
      wsBaseOrigin: 'ws://localhost:5173',
      onStateChange: (s) => states.push(s),
      onRemoteDraft: (d) => remoteDrafts.push(d),
    })

    await flushMicrotasks()
    const ws1 = must(FakeWebSocket.instances[0], 'ws1')
    ws1.emitOpen()
    ws1.emitJson({
      type: 'welcome',
      connection_id: 'conn-1',
      canvas_id: 'c1',
      base_version: 1,
      epoch: 1,
      seq: 0,
      can_edit: true,
      peers: [],
    })
    ws1.emitBinary(buildSnapshotFrame(1, 1, 0, Y.encodeStateAsUpdate(serverDoc)))

    // 模拟网络意外断开
    ws1.emitClose(1006, 'network_drop')
    expect(states.at(-1)?.status).toBe('reconnecting')

    // 离线期间本端修改节点 A -> A 本地版
    const localOfflineDraft: CrdtDraftSnapshot = {
      canvasName: '同基线重连画布',
      plan: makePlan([{ id: 'node_a', label: 'A 本地离线版' }]),
      parameters: [],
    }
    session.pushLocalDraft(localOfflineDraft)
    expect(states.at(-1)?.pendingOfflineEdits).toBe(true)

    // 同时远端在同基线（epoch=1, v1）修改了节点 A -> A 远端版，并独立新增了节点 B！
    const remoteDraftOnServer: CrdtDraftSnapshot = {
      canvasName: '同基线重连画布',
      plan: makePlan([
        { id: 'node_a', label: 'A 远端冲突版' },
        { id: 'node_b', label: 'B 远端独立新增' },
      ]),
      parameters: [],
    }
    const remoteServerDoc = buildServerAuthoritativeDoc(draftToCrdtMaps(remoteDraftOnServer))

    // 触发重连，服务端下发包含 {A 远端冲突版, B 远端独立新增} 的同基线快照
    vi.advanceTimersByTime(2000)
    await flushMicrotasks()
    const ws2 = must(FakeWebSocket.instances[1], 'ws2')
    ws2.emitOpen()
    ws2.emitJson({
      type: 'welcome',
      connection_id: 'conn-2',
      canvas_id: 'c1',
      base_version: 1,
      epoch: 1,
      seq: 2,
      can_edit: true,
      peers: [],
    })
    ws2.emitBinary(buildSnapshotFrame(1, 1, 2, Y.encodeStateAsUpdate(remoteServerDoc)))

    // 断言 1：本地 UI 立即同步拿到合并视图（包含 A 本地版 与 远端独立新增的 B！）
    const lastApplied = must(remoteDrafts.at(-1), 'lastApplied')
    const uiNodes = new Map(lastApplied.plan.nodes.map((n) => [n.id, n.label]))
    expect(uiNodes.get('node_a')).toBe('A 本地离线版')
    expect(uiNodes.get('node_b')).toBe('B 远端独立新增')

    // 断言 2：本端发出的 0x02 增量应用到服务端洁净室后，B 节点完整保留（绝不被删除或覆盖）
    vi.advanceTimersByTime(30)
    const binaryFrames = ws2.sentFrames.filter((f): f is Uint8Array => f instanceof Uint8Array)
    expect(binaryFrames).toHaveLength(1)
    const decoded = decodeClientFrame(must(binaryFrames[0], 'binaryFrames[0]'))
    applyClientDeltaCleanRoom(remoteServerDoc, decoded.payload)
    const converged = crdtMapsToDraft(readDocCrdtMaps(remoteServerDoc))
    const convergedNodes = new Map(converged.plan.nodes.map((n) => [n.id, n.label]))
    expect(convergedNodes.get('node_a')).toBe('A 本地离线版')
    expect(convergedNodes.get('node_b')).toBe('B 远端独立新增')

    session.destroy()
    serverDoc.destroy()
    remoteServerDoc.destroy()
  })

  it('快速连续编辑且 update_ack(applied=true) 早于本端 0x03 洁净帧时，绝不提前基于旧 serverDoc 发出下一笔增量', async () => {
    const baseDraft: CrdtDraftSnapshot = {
      canvasName: '快速连编画布',
      plan: makePlan([{ id: 'n1', label: '第0版' }]),
      parameters: [],
    }
    const serverDoc = buildServerAuthoritativeDoc(draftToCrdtMaps(baseDraft))
    const session = createCanvasCrdtSession({
      canvasId: 'c-fast',
      formalDraft: baseDraft,
      initialLocalDraft: baseDraft,
      canvasName: '快速连编画布',
      initialCanEdit: true,
      fetchTicket: vi.fn(() =>
        Promise.resolve({
          ticket: 'tkt-fast',
          protocol: 'zghmvp-crdt.v1',
          ws_path: '/api/v1/tenant/analysis/canvases/c-fast/collab/ws',
          base_version: 1,
          server_epoch: 1,
          can_edit: true,
        }),
      ),
      WebSocketCtor: FakeWebSocket as unknown as typeof WebSocket,
      wsBaseOrigin: 'ws://localhost:5173',
      onStateChange: vi.fn(),
      onRemoteDraft: vi.fn(),
    })

    await flushMicrotasks()
    const ws = must(FakeWebSocket.instances[0], 'ws')
    ws.emitOpen()
    ws.emitJson({
      type: 'welcome',
      connection_id: 'conn-fast',
      canvas_id: 'c-fast',
      base_version: 1,
      epoch: 1,
      seq: 0,
      can_edit: true,
      peers: [],
    })
    ws.emitBinary(buildSnapshotFrame(1, 1, 0, Y.encodeStateAsUpdate(serverDoc)))

    // 第 1 笔编辑：第0版 -> 第1版
    session.pushLocalDraft({
      canvasName: '快速连编画布',
      plan: makePlan([{ id: 'n1', label: '第1版' }]),
      parameters: [],
    })
    vi.advanceTimersByTime(60)
    const sentAfterEdit1 = ws.sentFrames.filter((f): f is Uint8Array => f instanceof Uint8Array)
    expect(sentAfterEdit1).toHaveLength(1)
    const tx1 = decodeClientFrame(must(sentAfterEdit1[0], 'tx1'))
    expect(tx1.clientTxId).toBe(1)

    // 在 tx1 尚未收到 0x03 前，用户立即做出第 2 笔编辑（第1版 -> 第2版）
    session.pushLocalDraft({
      canvasName: '快速连编画布',
      plan: makePlan([{ id: 'n1', label: '第2版' }]),
      parameters: [],
    })

    // 服务端先发出 update_ack(applied=true)，此时尚未下发 0x03 洁净二进制帧
    ws.emitJson({
      type: 'update_ack',
      client_tx_id: 1,
      applied: true,
      seq: 1,
      epoch: 1,
      base_version: 1,
      reason: null,
    })
    vi.advanceTimersByTime(300)

    // 关键断言：0x03 未到前严禁清空 inFlightTxId 发送 tx2！
    expect(ws.sentFrames.filter((f): f is Uint8Array => f instanceof Uint8Array)).toHaveLength(1)

    // 现在服务端应用 tx1 并下发本端 0x03 洁净帧（isSelfOrigin=true）
    const clean1 = applyClientDeltaCleanRoom(serverDoc, tx1.payload)
    ws.emitBinary(buildServerUpdateFrame(1, 1, 1, 1, true, clean1))
    vi.advanceTimersByTime(30)

    // 关键断言：serverDoc 更新至第1版后，立刻发出基于最新 serverDoc 的 tx2！
    const sentAfterClean1 = ws.sentFrames.filter((f): f is Uint8Array => f instanceof Uint8Array)
    expect(sentAfterClean1).toHaveLength(2)
    const tx2 = decodeClientFrame(must(sentAfterClean1[1], 'tx2'))
    expect(tx2.clientTxId).toBe(2)

    // 进一步测试：在 tx2 在途期间立刻撤销回「第0版」，不得因与旧 serverDoc 碰巧相等而丢失撤销
    session.pushLocalDraft(baseDraft)
    const clean2 = applyClientDeltaCleanRoom(serverDoc, tx2.payload)
    expect(crdtMapsToDraft(readDocCrdtMaps(serverDoc)).plan.nodes[0]?.label).toBe('第2版')

    ws.emitBinary(buildServerUpdateFrame(1, 1, 2, 2, true, clean2))
    vi.advanceTimersByTime(30)
    const sentAfterUndo = ws.sentFrames.filter((f): f is Uint8Array => f instanceof Uint8Array)
    expect(sentAfterUndo).toHaveLength(3)
    const tx3 = decodeClientFrame(must(sentAfterUndo[2], 'tx3'))
    applyClientDeltaCleanRoom(serverDoc, tx3.payload)
    expect(crdtMapsToDraft(readDocCrdtMaps(serverDoc)).plan.nodes[0]?.label).toBe('第0版')

    session.destroy()
    serverDoc.destroy()
  })

  it('跨正式版本基线推进（v1 -> v2）：无冲突离线修改自动合并，有实体冲突则暂停外发并触发冲突回调', async () => {
    const v1Draft: CrdtDraftSnapshot = {
      canvasName: '版本演进画布',
      plan: makePlan([
        { id: 'n1', label: 'N1 v1' },
        { id: 'n2', label: 'N2 v1' },
      ]),
      parameters: [],
    }
    const v1Doc = buildServerAuthoritativeDoc(draftToCrdtMaps(v1Draft))

    // 场景 A：无冲突（远端改 N1 保存 v2，本端离线改 N2）-> 自动合并并推送至 epoch=2
    const onBaselineSynced = vi.fn()
    const onRemoteA: CrdtDraftSnapshot[] = []
    const sessionA = createCanvasCrdtSession({
      canvasId: 'c-v2-clean',
      formalDraft: v1Draft,
      initialLocalDraft: v1Draft,
      canvasName: '版本演进画布',
      initialCanEdit: true,
      fetchTicket: vi.fn(() =>
        Promise.resolve({
          ticket: 'tkt-a',
          protocol: 'zghmvp-crdt.v1',
          ws_path: '/api/v1/tenant/analysis/canvases/c-v2-clean/collab/ws',
          base_version: 1,
          server_epoch: 1,
          can_edit: true,
        }),
      ),
      WebSocketCtor: FakeWebSocket as unknown as typeof WebSocket,
      wsBaseOrigin: 'ws://localhost:5173',
      onStateChange: vi.fn(),
      onRemoteDraft: (d) => onRemoteA.push(d),
      onBaselineSynced,
    })

    await flushMicrotasks()
    const wsA1 = must(FakeWebSocket.instances[0], 'wsA1')
    wsA1.emitOpen()
    wsA1.emitJson({
      type: 'welcome',
      connection_id: 'a1',
      canvas_id: 'c-v2-clean',
      base_version: 1,
      epoch: 1,
      seq: 0,
      can_edit: true,
      peers: [],
    })
    wsA1.emitBinary(buildSnapshotFrame(1, 1, 0, Y.encodeStateAsUpdate(v1Doc)))

    wsA1.emitClose(1006, 'offline')
    sessionA.pushLocalDraft({
      canvasName: '版本演进画布',
      plan: makePlan([
        { id: 'n1', label: 'N1 v1' },
        { id: 'n2', label: 'N2 离线修改' },
      ]),
      parameters: [],
    })

    const v2CleanDoc = buildServerAuthoritativeDoc(
      draftToCrdtMaps({
        canvasName: '版本演进画布',
        plan: makePlan([
          { id: 'n1', label: 'N1 正式 v2' },
          { id: 'n2', label: 'N2 v1' },
        ]),
        parameters: [],
      }),
    )

    vi.advanceTimersByTime(2000)
    await flushMicrotasks()
    const wsA2 = must(FakeWebSocket.instances[1], 'wsA2')
    wsA2.emitOpen()
    wsA2.emitJson({
      type: 'welcome',
      connection_id: 'a2',
      canvas_id: 'c-v2-clean',
      base_version: 2,
      epoch: 2,
      seq: 0,
      can_edit: true,
      peers: [],
    })
    wsA2.emitBinary(buildSnapshotFrame(2, 2, 0, Y.encodeStateAsUpdate(v2CleanDoc)))

    expect(onBaselineSynced).toHaveBeenCalledWith(2, true)
    const mergedA = must(onRemoteA.at(-1), 'mergedA')
    expect(new Map(mergedA.plan.nodes.map((n) => [n.id, n.label]))).toEqual(
      new Map([
        ['n1', 'N1 正式 v2'],
        ['n2', 'N2 离线修改'],
      ]),
    )
    vi.advanceTimersByTime(30)
    const pushedFramesA = wsA2.sentFrames.filter((f): f is Uint8Array => f instanceof Uint8Array)
    expect(pushedFramesA).toHaveLength(1)
    const decodedA = decodeClientFrame(must(pushedFramesA[0], 'pushedFramesA[0]'))
    expect(decodedA.epoch).toBe(2)
    expect(decodedA.baseVersion).toBe(2)
    sessionA.destroy()

    // 场景 B：实体冲突（双方都改了 N1）-> 绝不覆盖 v2，暂停外发并触发 onBaselineConflict
    const onBaselineConflict = vi.fn()
    const statesB: CrdtSessionState[] = []
    const sessionB = createCanvasCrdtSession({
      canvasId: 'c-v2-conflict',
      formalDraft: v1Draft,
      initialLocalDraft: v1Draft,
      canvasName: '版本演进画布',
      initialCanEdit: true,
      fetchTicket: vi.fn(() =>
        Promise.resolve({
          ticket: 'tkt-b',
          protocol: 'zghmvp-crdt.v1',
          ws_path: '/api/v1/tenant/analysis/canvases/c-v2-conflict/collab/ws',
          base_version: 1,
          server_epoch: 1,
          can_edit: true,
        }),
      ),
      WebSocketCtor: FakeWebSocket as unknown as typeof WebSocket,
      wsBaseOrigin: 'ws://localhost:5173',
      onStateChange: (s) => statesB.push(s),
      onRemoteDraft: vi.fn(),
      onBaselineConflict,
    })

    await flushMicrotasks()
    const wsB1 = must(FakeWebSocket.instances[2], 'wsB1')
    wsB1.emitOpen()
    wsB1.emitJson({
      type: 'welcome',
      connection_id: 'b1',
      canvas_id: 'c-v2-conflict',
      base_version: 1,
      epoch: 1,
      seq: 0,
      can_edit: true,
      peers: [],
    })
    wsB1.emitBinary(buildSnapshotFrame(1, 1, 0, Y.encodeStateAsUpdate(v1Doc)))

    wsB1.emitClose(1006, 'offline')
    sessionB.pushLocalDraft({
      canvasName: '版本演进画布',
      plan: makePlan([
        { id: 'n1', label: 'N1 本地冲突修改' },
        { id: 'n2', label: 'N2 v1' },
      ]),
      parameters: [],
    })

    vi.advanceTimersByTime(2000)
    await flushMicrotasks()
    const wsB2 = must(FakeWebSocket.instances[3], 'wsB2')
    wsB2.emitOpen()
    wsB2.emitJson({
      type: 'welcome',
      connection_id: 'b2',
      canvas_id: 'c-v2-conflict',
      base_version: 2,
      epoch: 2,
      seq: 0,
      can_edit: true,
      peers: [],
    })
    wsB2.emitBinary(buildSnapshotFrame(2, 2, 0, Y.encodeStateAsUpdate(v2CleanDoc)))

    expect(onBaselineConflict).toHaveBeenCalledWith(2, ['nodes:n1'])
    expect(statesB.at(-1)?.baselineConflictVersion).toBe(2)
    vi.advanceTimersByTime(200)
    expect(wsB2.sentFrames.filter((f): f is Uint8Array => f instanceof Uint8Array)).toHaveLength(0)

    sessionB.destroy()
    v1Doc.destroy()
    v2CleanDoc.destroy()
  })

  it('收到 4403 / 票据 403 / destroy 后立即停止重连与跨画布泄漏，并验证纯三方合并与多光标渲染', async () => {
    const baseDraft: CrdtDraftSnapshot = {
      canvasName: '撤权与隔离画布',
      plan: makePlan([{ id: 'n1', label: 'N1' }]),
      parameters: [],
    }
    const fetchTicket403 = vi.fn(() =>
      Promise.reject(new ApiError(403, { code: ErrorCode.PERMISSION_DENIED, message: '无权限' })),
    )
    const onAccessRevoked = vi.fn()
    const states: CrdtSessionState[] = []

    const session403 = createCanvasCrdtSession({
      canvasId: 'c-revoked',
      formalDraft: baseDraft,
      initialLocalDraft: baseDraft,
      canvasName: '撤权与隔离画布',
      initialCanEdit: true,
      fetchTicket: fetchTicket403,
      WebSocketCtor: FakeWebSocket as unknown as typeof WebSocket,
      wsBaseOrigin: 'ws://localhost:5173',
      onStateChange: (s) => states.push(s),
      onRemoteDraft: vi.fn(),
      onAccessRevoked,
    })

    await flushMicrotasks()
    expect(states.at(-1)?.status).toBe('revoked')
    expect(onAccessRevoked).toHaveBeenCalledTimes(1)
    vi.advanceTimersByTime(30_000)
    await flushMicrotasks()
    // 撤权后严禁自动重连风暴
    expect(fetchTicket403).toHaveBeenCalledTimes(1)
    session403.destroy()

    // 验证 buildClockZeroDelta 与 threeWayMergeCrdtMaps 纯函数边界
    const serverDoc = buildServerAuthoritativeDoc(draftToCrdtMaps(baseDraft))
    const targetMaps = draftToCrdtMaps({
      canvasName: '撤权与隔离画布',
      plan: makePlan([{ id: 'n1', label: 'N1 已改名' }]),
      parameters: [],
    })
    const delta = buildClockZeroDelta(serverDoc, targetMaps)
    expect(delta).not.toBeNull()
    expect(buildClockZeroDelta(serverDoc, readDocCrdtMaps(serverDoc))).toBeNull()
    const mRes = threeWayMergeCrdtMaps(readDocCrdtMaps(serverDoc), readDocCrdtMaps(serverDoc), targetMaps)
    expect(mRes.hasConflicts).toBe(false)
    serverDoc.destroy()

    // 验证多光标浮层仅渲染远端协作者光标且按 transform 精确定位
    const peers: CrdtRemotePeer[] = [
      {
        connectionId: 'self-1',
        employeeId: 'emp-self',
        displayName: '本人',
        color: '#2563EB',
        tokenVar: 'var(--chart-1)',
        canEdit: true,
        isSelf: true,
        cursor: { x: 10, y: 10 },
        selectedNodeId: null,
        draggingNodeId: null,
      },
      {
        connectionId: 'peer-2',
        employeeId: 'emp-b',
        displayName: '李分析师',
        color: '#059669',
        tokenVar: 'var(--chart-2)',
        canEdit: false,
        isSelf: false,
        cursor: { x: 100, y: 50 },
        selectedNodeId: 'n1',
        draggingNodeId: null,
      },
    ]

    render(<CollabCursorsOverlay peers={peers} transform={[40, 20, 1.5]} />)
    expect(screen.queryByTestId('collab-cursor-emp-self')).toBeNull()
    const remoteCursor = screen.getByTestId('collab-cursor-emp-b')
    expect(remoteCursor).toHaveTextContent('李分析师')
    expect(remoteCursor).toHaveTextContent('只读')
    // screenX = 40 + 100 * 1.5 = 190, screenY = 20 + 50 * 1.5 = 95
    expect(remoteCursor.style.transform).toMatch(/^translate3d\(190px,\s*95px,\s*0(?:px)?\)$/)
  })

  it('权限降级为只读后拒绝后续推送，切换画布 destroy() 后旧连接迟到消息零泄漏', async () => {
    const baseDraft: CrdtDraftSnapshot = {
      canvasName: '降级与切画布',
      plan: makePlan([{ id: 'n1', label: '初始' }]),
      parameters: [],
    }
    const serverDoc = buildServerAuthoritativeDoc(draftToCrdtMaps(baseDraft))
    const onCapabilityChanged = vi.fn()
    const onRemoteDraft = vi.fn()
    const states: CrdtSessionState[] = []

    const session = createCanvasCrdtSession({
      canvasId: 'c-switch-1',
      formalDraft: baseDraft,
      initialLocalDraft: baseDraft,
      canvasName: '降级与切画布',
      initialCanEdit: true,
      fetchTicket: vi.fn(() =>
        Promise.resolve({
          ticket: 'tkt-switch',
          protocol: 'zghmvp-crdt.v1',
          ws_path: '/api/v1/tenant/analysis/canvases/c-switch-1/collab/ws',
          base_version: 1,
          server_epoch: 1,
          can_edit: true,
        }),
      ),
      WebSocketCtor: FakeWebSocket as unknown as typeof WebSocket,
      wsBaseOrigin: 'ws://localhost:5173',
      onStateChange: (s) => states.push(s),
      onRemoteDraft,
      onCapabilityChanged,
    })

    await flushMicrotasks()
    const ws = must(FakeWebSocket.instances[0], 'ws')
    ws.emitOpen()
    ws.emitJson({
      type: 'welcome',
      connection_id: 'conn-sw',
      canvas_id: 'c-switch-1',
      base_version: 1,
      epoch: 1,
      seq: 0,
      can_edit: true,
      peers: [],
    })
    ws.emitBinary(buildSnapshotFrame(1, 1, 0, Y.encodeStateAsUpdate(serverDoc)))

    // 实时降级为只读
    ws.emitJson({ type: 'capability_changed', can_edit: false, reason: 'permission_downgraded' })
    expect(onCapabilityChanged).toHaveBeenCalledWith(false, 'permission_downgraded')
    expect(states.at(-1)?.canEdit).toBe(false)

    // 降级后本地编辑绝不外发任何二进制帧
    session.pushLocalDraft({
      canvasName: '降级与切画布',
      plan: makePlan([{ id: 'n1', label: '非法只读修改' }]),
      parameters: [],
    })
    vi.advanceTimersByTime(100)
    expect(ws.sentFrames.filter((f): f is Uint8Array => f instanceof Uint8Array)).toHaveLength(0)

    // 切换画布销毁后，即使旧连接意外触发迟到消息也不得回调或泄漏状态
    const callCountBeforeDestroy = onRemoteDraft.mock.calls.length
    const stateCountBeforeDestroy = states.length
    session.destroy()
    expect(ws.readyState).toBe(FakeWebSocket.CLOSED)
    ws.emitJson({
      type: 'awareness_state',
      peers: [
        {
          connection_id: 'late-peer',
          employee_id: 'emp-late',
          display_name: '迟到协作者',
          color: '#2563EB',
          can_edit: true,
          is_self: false,
          cursor: { x: 1, y: 1 },
          selected_node_id: null,
          dragging_node_id: null,
        },
      ],
    })
    expect(onRemoteDraft.mock.calls.length).toBe(callCountBeforeDestroy)
    expect(states.length).toBe(stateCountBeforeDestroy)

    serverDoc.destroy()
  })

  it('CollabPresenceBar 正确渲染实时协同连接态、离线暂存态、只读态、撤权警示与基线冲突合并入口', () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, enabled: false } },
    })
    const onOpenMerge = vi.fn()
    const baseCrdt: CrdtSessionState = {
      status: 'connected',
      canEdit: true,
      baseVersion: 1,
      serverEpoch: 1,
      seq: 2,
      lastSyncMode: 'snapshot',
      peers: [
        {
          connectionId: 'c-self',
          employeeId: 'emp-1',
          displayName: '张分析',
          color: '#2563EB',
          tokenVar: 'var(--chart-1)',
          canEdit: true,
          isSelf: true,
          cursor: null,
          selectedNodeId: null,
          draggingNodeId: null,
        },
        {
          connectionId: 'c-peer',
          employeeId: 'emp-2',
          displayName: '王协同',
          color: '#059669',
          tokenVar: 'var(--chart-2)',
          canEdit: true,
          isSelf: false,
          cursor: { x: 120, y: 80 },
          selectedNodeId: 'n1',
          draggingNodeId: null,
        },
      ],
      pendingOfflineEdits: false,
      revokedReason: null,
      baselineConflictVersion: null,
      notice: null,
    }

    const { rerender } = render(
      <QueryClientProvider client={queryClient}>
        <CollabPresenceBar
          canvasId="c-ui"
          serverVersion={1}
          selectedNodeId="n1"
          canEdit
          crdtState={baseCrdt}
          onOpenMergeModal={onOpenMerge}
        />
      </QueryClientProvider>,
    )

    expect(screen.getByTestId('collab-crdt-status')).toHaveTextContent('实时协同已连接')
    expect(screen.getByTestId('collab-member-emp-2')).toHaveTextContent('王协同')

    // 离线暂存态 + 跨版本基线冲突入口
    rerender(
      <QueryClientProvider client={queryClient}>
        <CollabPresenceBar
          canvasId="c-ui"
          serverVersion={1}
          selectedNodeId="n1"
          canEdit
          crdtState={{
            ...baseCrdt,
            status: 'reconnecting',
            pendingOfflineEdits: true,
            baselineConflictVersion: 2,
          }}
          onOpenMergeModal={onOpenMerge}
        />
      </QueryClientProvider>,
    )
    expect(screen.getByTestId('collab-crdt-status')).toHaveTextContent('离线暂存 · 重连后自动合并')
    expect(screen.getByTestId('collab-version-drift-banner')).toHaveTextContent('v2')
    expect(screen.getByTestId('collab-open-merge-btn')).toBeInTheDocument()

    // 实时撤权警示态
    rerender(
      <QueryClientProvider client={queryClient}>
        <CollabPresenceBar
          canvasId="c-ui"
          serverVersion={1}
          selectedNodeId="n1"
          canEdit
          crdtState={{
            ...baseCrdt,
            status: 'revoked',
            canEdit: false,
            peers: [],
            revokedReason: '您已失去该画布访问权限，实时协同连接已断开',
          }}
          onOpenMergeModal={onOpenMerge}
        />
      </QueryClientProvider>,
    )
    expect(screen.getByTestId('collab-crdt-status')).toHaveTextContent('协同权限已撤销')
    expect(screen.getByTestId('collab-crdt-revoked-alert')).toHaveTextContent('已失去该画布访问权限')

    // 个人私有草稿隔离态：展示明确隐私隔离提示与「共享此草稿并加入协同」「丢弃个人草稿并加入协同」按钮
    const onJoinWithPrivate = vi.fn()
    const onDiscardPrivate = vi.fn()
    rerender(
      <QueryClientProvider client={queryClient}>
        <CollabPresenceBar
          canvasId="c-ui"
          serverVersion={1}
          selectedNodeId="n1"
          canEdit
          privateDraftIsolated
          onJoinCollabWithPrivateDraft={onJoinWithPrivate}
          onDiscardPrivateDraftAndJoin={onDiscardPrivate}
        />
      </QueryClientProvider>,
    )
    expect(screen.getByTestId('collab-crdt-status')).toHaveTextContent('个人草稿隔离（未共享）')
    expect(screen.getByTestId('collab-private-draft-isolation-banner')).toHaveTextContent('实时多人协同已自动暂停')
    expect(screen.getByTestId('collab-join-with-private-draft-btn')).toBeInTheDocument()
    expect(screen.getByTestId('collab-discard-private-draft-btn')).toBeInTheDocument()
  })

  it('同 epoch 断线重连携带 State Vector（0x04）并原地应用 0x05 差分帧，同时保留离线编辑与远端独立改动', async () => {
    const baseDraft: CrdtDraftSnapshot = {
      canvasName: '差分重连画布',
      plan: makePlan([{ id: 'node_a', label: 'A 初始' }]),
      parameters: [],
    }
    const serverDoc = buildServerAuthoritativeDoc(draftToCrdtMaps(baseDraft))
    const remoteDrafts: CrdtDraftSnapshot[] = []
    const states: CrdtSessionState[] = []

    const session = createCanvasCrdtSession({
      canvasId: 'c-diff-reconnect',
      formalDraft: baseDraft,
      initialLocalDraft: baseDraft,
      canvasName: '差分重连画布',
      initialCanEdit: true,
      fetchTicket: vi.fn(() =>
        Promise.resolve({
          ticket: 'tkt-diff',
          protocol: 'zghmvp-crdt.v1',
          ws_path: '/api/v1/tenant/analysis/canvases/c-diff-reconnect/collab/ws',
          base_version: 1,
          server_epoch: 1,
          can_edit: true,
        }),
      ),
      WebSocketCtor: FakeWebSocket as unknown as typeof WebSocket,
      wsBaseOrigin: 'ws://localhost:5173',
      onStateChange: (s) => states.push(s),
      onRemoteDraft: (d) => remoteDrafts.push(d),
    })

    await flushMicrotasks()
    const ws1 = must(FakeWebSocket.instances[0], 'ws1')
    expect(ws1.protocols).toEqual(['zghmvp-crdt.v1', 'ticket.tkt-diff'])
    ws1.emitOpen()
    ws1.emitJson({
      type: 'welcome',
      connection_id: 'c1',
      canvas_id: 'c-diff-reconnect',
      base_version: 1,
      epoch: 1,
      seq: 0,
      can_edit: true,
      awaiting_sync_vector: false,
      peers: [],
    })
    ws1.emitBinary(buildSnapshotFrame(1, 1, 0, Y.encodeStateAsUpdate(serverDoc)))
    expect(states.at(-1)?.lastSyncMode).toBe('snapshot')

    // 断线后本端离线修改 node_a，同时远端在同 epoch 下新增 node_b
    ws1.emitClose(1006, 'offline')
    session.pushLocalDraft({
      canvasName: '差分重连画布',
      plan: makePlan([{ id: 'node_a', label: 'A 离线差分编辑' }]),
      parameters: [],
    })

    const svBeforeRemote = Y.encodeStateVector(serverDoc)
    serverDoc.transact(() => {
      serverDoc.getMap<string>('nodes').set(
        'node_b',
        canonicalJson({
          id: 'node_b',
          type: 'dataset',
          config_version: 1,
          label: 'B 远端新增',
          config: { dataset_id: '00000000-0000-0000-0000-000000000001' },
        }),
      )
      serverDoc.getMap<string>('positions').set('node_b', canonicalJson({ x: 320, y: 120 }))
    })
    const diffPayload = Y.encodeStateAsUpdate(serverDoc, svBeforeRemote)

    // 重连时应携带 WS_DIFF_SYNC_SUBPROTOCOL，并在收到 awaiting_sync_vector=true 后主动发送 0x04 状态向量帧
    vi.advanceTimersByTime(2000)
    await flushMicrotasks()
    const ws2 = must(FakeWebSocket.instances[1], 'ws2')
    expect(ws2.protocols).toEqual(['zghmvp-crdt.v1', WS_DIFF_SYNC_SUBPROTOCOL, 'ticket.tkt-diff'])
    ws2.emitOpen()
    ws2.emitJson({
      type: 'welcome',
      connection_id: 'c2',
      canvas_id: 'c-diff-reconnect',
      base_version: 1,
      epoch: 1,
      seq: 1,
      can_edit: true,
      awaiting_sync_vector: true,
      peers: [],
    })

    const syncVectorFrames = ws2.sentFrames.filter((f): f is Uint8Array => f instanceof Uint8Array && f[0] === 0x04)
    expect(syncVectorFrames).toHaveLength(1)
    const svFrame = must(syncVectorFrames[0], 'svFrame')
    const svView = new DataView(svFrame.buffer, svFrame.byteOffset, svFrame.byteLength)
    expect(svView.getUint32(1, false)).toBe(1) // epoch
    expect(svView.getUint32(5, false)).toBe(1) // baseVersion
    expect(Number(svView.getBigUint64(9, false))).toBe(0) // client seq

    // 验证 encodeClientSyncVectorFrame / decodeServerBinaryFrame(0x05) 编解码一致
    const encodedSvCheck = encodeClientSyncVectorFrame(1, 1, 0, svBeforeRemote)
    expect(encodedSvCheck[0]).toBe(0x04)
    const diffFrame = new Uint8Array(17 + diffPayload.byteLength)
    const diffView = new DataView(diffFrame.buffer)
    diffView.setUint8(0, FRAME_SYNC_DIFF)
    diffView.setUint32(1, 1, false)
    diffView.setUint32(5, 1, false)
    diffView.setBigUint64(9, BigInt(1), false)
    diffFrame.set(diffPayload, 17)
    expect(decodeServerBinaryFrame(diffFrame).kind).toBe('sync_diff')

    // 服务端返回 0x05 差分帧 -> 客户端原地应用并融合离线修改与远端新增节点
    ws2.emitBinary(diffFrame)
    expect(states.at(-1)?.lastSyncMode).toBe('diff')
    expect(states.at(-1)?.seq).toBe(1)

    const merged = must(remoteDrafts.at(-1), 'merged')
    const mergedMap = new Map(merged.plan.nodes.map((n) => [n.id, n.label]))
    expect(mergedMap.get('node_a')).toBe('A 离线差分编辑')
    expect(mergedMap.get('node_b')).toBe('B 远端新增')

    vi.advanceTimersByTime(30)
    const deltaFrames = ws2.sentFrames.filter((f): f is Uint8Array => f instanceof Uint8Array && f[0] === 0x02)
    expect(deltaFrames).toHaveLength(1)
    applyClientDeltaCleanRoom(serverDoc, decodeClientFrame(must(deltaFrames[0], 'delta')).payload)
    const finalNodes = new Map(crdtMapsToDraft(readDocCrdtMaps(serverDoc)).plan.nodes.map((n) => [n.id, n.label]))
    expect(finalNodes.get('node_a')).toBe('A 离线差分编辑')
    expect(finalNodes.get('node_b')).toBe('B 远端新增')

    session.destroy()
    serverDoc.destroy()
  })
})
