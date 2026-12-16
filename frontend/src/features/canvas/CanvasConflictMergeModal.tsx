/**
 * 画布三方冲突合并预览与逐项人工裁决弹窗（P4-05 / #365）。
 *
 * 对接 previewCanvasThreeWayMerge / applyCanvasThreeWayMerge：
 * - 打开时自动拉取三方合并预览，展示基线版本 vs 服务端最新版本及节点/连线变更统计；
 * - 零冲突时提示可直接自动合并；存在冲突时逐条展示服务端/本地 JSON 对比与「保留服务端 / 保留本地」裁决开关；
 * - 若合并结果包含 AI 起草（code_source === 'ai_draft'）SQL 节点，强制渲染逐项人工核对勾选框并计算 SHA-256 摘要随 sql_confirmations 提交；
 * - 落盘成功后回调 onMerged；若 python_confirmations_cleared 为 true，明确提醒用户重新签章 Python 节点；遇 409 版本冲突时引导重新拉取最新差异。
 */

import { Alert, Button, Chip, Modal, Spinner } from '@heroui/react'
import { AlertTriangle, CheckCircle2, Code2, GitMerge, RefreshCw, ShieldAlert } from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'

import {
  ErrorCode,
  MergeConflictItemConflictKind,
  MergeConflictItemEntityKind,
  type CanvasThreeWayMergeApplyRequestResolutions,
  type CanvasThreeWayMergeApplyResponse,
  type CanvasThreeWayMergePreviewResponse,
  type MergeConflictItem,
} from '@/api/generated/model'
import {
  useApplyCanvasThreeWayMerge,
  usePreviewCanvasThreeWayMerge,
} from '@/api/generated/react-query/analysis/analysis'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatNumber } from '@/lib/format'

export interface CanvasConflictMergeModalProps {
  isOpen: boolean
  canvasId: string
  baseVersion: number
  localName: string
  localDefinition: Record<string, unknown>
  localParameters?: Array<Record<string, unknown>>
  onClose: () => void
  onMerged: (result: CanvasThreeWayMergeApplyResponse) => void
}

type MergeResolutionChoice = 'use_server' | 'use_local'

interface AiDraftSqlNodeInfo {
  id: string
  label: string
  sql: string
  confirmKey: string
}

const ENTITY_KIND_LABELS: Readonly<Record<MergeConflictItemEntityKind, string>> = {
  [MergeConflictItemEntityKind.node]: '节点',
  [MergeConflictItemEntityKind.edge]: '连线',
  [MergeConflictItemEntityKind.parameter]: '配方参数',
  [MergeConflictItemEntityKind.canvas_meta]: '画布元信息',
}

const CONFLICT_KIND_LABELS: Readonly<Record<MergeConflictItemConflictKind, string>> = {
  [MergeConflictItemConflictKind.node_both_modified]: '节点双方均修改',
  [MergeConflictItemConflictKind.node_delete_modify]: '节点删除与修改冲突',
  [MergeConflictItemConflictKind.edge_both_modified]: '连线双方均修改',
  [MergeConflictItemConflictKind.edge_delete_modify]: '连线删除与修改冲突',
  [MergeConflictItemConflictKind.parameter_both_modified]: '配方参数双方均修改',
  [MergeConflictItemConflictKind.parameter_delete_modify]: '配方参数删除与修改冲突',
  [MergeConflictItemConflictKind.name_both_modified]: '画布名称双方均修改',
}

const SHA256_K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5, 0xd807aa98,
  0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786,
  0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8,
  0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
  0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819,
  0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a,
  0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
  0xc67178f2,
])

function rotr32(value: number, bits: number): number {
  return (value >>> bits) | (value << (32 - bits))
}

/** 纯 JS FIPS 180-4 SHA-256 回退实现（仅当运行环境不支持 Web Crypto crypto.subtle 时使用，不依赖第三方包）。 */
function sha256FallbackHex(input: string): string {
  const bytes = new TextEncoder().encode(input)
  const bitLen = bytes.length * 8
  const paddedLen = Math.ceil((bytes.length + 9) / 64) * 64
  const padded = new Uint8Array(paddedLen)
  padded.set(bytes)
  padded[bytes.length] = 0x80

  const view = new DataView(padded.buffer)
  const highBits = Math.floor(bitLen / 0x1_0000_0000)
  const lowBits = bitLen >>> 0
  view.setUint32(paddedLen - 8, highBits, false)
  view.setUint32(paddedLen - 4, lowBits, false)

  let h0 = 0x6a09e667
  let h1 = 0xbb67ae85
  let h2 = 0x3c6ef372
  let h3 = 0xa54ff53a
  let h4 = 0x510e527f
  let h5 = 0x9b05688c
  let h6 = 0x1f83d9ab
  let h7 = 0x5be0cd19

  const w = new Uint32Array(64)

  for (let offset = 0; offset < paddedLen; offset += 64) {
    for (let i = 0; i < 16; i += 1) {
      w[i] = view.getUint32(offset + i * 4, false)
    }
    for (let i = 16; i < 64; i += 1) {
      const w15 = w[i - 15] ?? 0
      const w2 = w[i - 2] ?? 0
      const w16 = w[i - 16] ?? 0
      const w7 = w[i - 7] ?? 0
      const s0 = rotr32(w15, 7) ^ rotr32(w15, 18) ^ (w15 >>> 3)
      const s1 = rotr32(w2, 17) ^ rotr32(w2, 19) ^ (w2 >>> 10)
      w[i] = (w16 + s0 + w7 + s1) >>> 0
    }

    let a = h0
    let b = h1
    let c = h2
    let d = h3
    let e = h4
    let f = h5
    let g = h6
    let h = h7

    for (let i = 0; i < 64; i += 1) {
      const s1 = rotr32(e, 6) ^ rotr32(e, 11) ^ rotr32(e, 25)
      const ch = (e & f) ^ (~e & g)
      const temp1 = (h + s1 + ch + (SHA256_K[i] ?? 0) + (w[i] ?? 0)) >>> 0
      const s0 = rotr32(a, 2) ^ rotr32(a, 13) ^ rotr32(a, 22)
      const maj = (a & b) ^ (a & c) ^ (b & c)
      const temp2 = (s0 + maj) >>> 0

      h = g
      g = f
      f = e
      e = (d + temp1) >>> 0
      d = c
      c = b
      b = a
      a = (temp1 + temp2) >>> 0
    }

    h0 = (h0 + a) >>> 0
    h1 = (h1 + b) >>> 0
    h2 = (h2 + c) >>> 0
    h3 = (h3 + d) >>> 0
    h4 = (h4 + e) >>> 0
    h5 = (h5 + f) >>> 0
    h6 = (h6 + g) >>> 0
    h7 = (h7 + h) >>> 0
  }

  return [h0, h1, h2, h3, h4, h5, h6, h7].map((word) => (word >>> 0).toString(16).padStart(8, '0')).join('')
}

export async function computeSqlSha256Hex(sql: string): Promise<string> {
  const subtle = typeof globalThis.crypto !== 'undefined' ? globalThis.crypto.subtle : undefined
  if (subtle && typeof subtle.digest === 'function') {
    const encoded = new TextEncoder().encode(sql)
    const buffer = await subtle.digest('SHA-256', encoded)
    return Array.from(new Uint8Array(buffer), (byte) => byte.toString(16).padStart(2, '0')).join('')
  }
  return sha256FallbackHex(sql)
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function formatJsonPreview(value: unknown): string {
  if (value === null || value === undefined) {
    return '（已删除 / 空值）'
  }
  if (typeof value === 'string') {
    return value
  }
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return EMPTY_DISPLAY
  }
}

function extractAiDraftSqlNodes(
  preview: CanvasThreeWayMergePreviewResponse | null,
  resolutions: Readonly<Record<string, MergeResolutionChoice>>,
): AiDraftSqlNodeInfo[] {
  if (!preview) {
    return []
  }

  const nodeMap = new Map<string, Record<string, unknown>>()
  const rawNodes = preview.merged_definition.nodes
  if (Array.isArray(rawNodes)) {
    for (const item of rawNodes) {
      if (isPlainObject(item) && typeof item.id === 'string') {
        nodeMap.set(item.id, item)
      }
    }
  }

  // 若节点冲突已有人工裁决，按选定方向更新该节点用于 AI SQL 核对
  for (const conflict of preview.conflicts) {
    if (conflict.entity_kind !== MergeConflictItemEntityKind.node) {
      continue
    }
    const choice = resolutions[conflict.conflict_key]
    if (!choice) {
      continue
    }
    const chosen: unknown = choice === 'use_local' ? conflict.local_value : conflict.server_value
    if (isPlainObject(chosen) && typeof chosen.id === 'string') {
      nodeMap.set(chosen.id, chosen)
    } else if (chosen === null || chosen === undefined) {
      nodeMap.delete(conflict.entity_id)
    }
  }

  const result: AiDraftSqlNodeInfo[] = []
  for (const node of nodeMap.values()) {
    if (node.type !== 'sql' || !isPlainObject(node.config)) {
      continue
    }
    if (node.config.code_source !== 'ai_draft') {
      continue
    }
    const sql = typeof node.config.sql === 'string' ? node.config.sql : ''
    const id = typeof node.id === 'string' ? node.id : ''
    if (!id) {
      continue
    }
    const label = typeof node.label === 'string' && node.label.trim() ? node.label.trim() : id
    result.push({
      id,
      label,
      sql,
      confirmKey: `${id}::${sql}`,
    })
  }

  return result
}

function resolveMergeError(
  error: unknown,
  phase: 'preview' | 'apply',
): { message: string | null; needsRefetch: boolean } {
  if (isGloballyHandledClientError(error)) {
    return { message: null, needsRefetch: false }
  }
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        return {
          message:
            phase === 'apply'
              ? '服务端画布版本在你预览期间已再次更新，请点击「重新拉取最新差异」基于最新版本重新合并。'
              : '画布基线版本已发生变化，请刷新后重新拉取差异。',
          needsRefetch: true,
        }
      case ErrorCode.VALIDATION_FAILED:
        return {
          message:
            phase === 'apply'
              ? '合并落盘未通过服务端校验（请确认全部冲突已裁决、AI 起草 SQL 已核对签章且画布结构合法）。'
              : '无法基于当前参数计算三方合并差异，请检查基线版本与本地定义。',
          needsRefetch: false,
        }
      case ErrorCode.PERMISSION_DENIED:
        return {
          message: '当前账号缺少合并该画布或访问合并后依赖数据源的权限。',
          needsRefetch: false,
        }
      case ErrorCode.NOT_FOUND:
        return {
          message: '目标画布或历史基线版本不存在，无法执行三方合并。',
          needsRefetch: false,
        }
      default:
        return {
          message: phase === 'apply' ? '三方合并落盘失败，请稍后重试。' : '拉取三方合并差异失败，请稍后重试。',
          needsRefetch: false,
        }
    }
  }
  return {
    message: '网络异常，未能完成合并请求，请重试。',
    needsRefetch: false,
  }
}

export function CanvasConflictMergeModal(props: CanvasConflictMergeModalProps) {
  if (!props.isOpen) {
    return null
  }
  return <CanvasConflictMergeContent key={`${props.canvasId}:${String(props.baseVersion)}`} {...props} />
}

function CanvasConflictMergeContent({
  canvasId,
  baseVersion,
  localName,
  localDefinition,
  localParameters,
  onClose,
  onMerged,
}: CanvasConflictMergeModalProps) {
  const previewMutation = usePreviewCanvasThreeWayMerge()
  const applyMutation = useApplyCanvasThreeWayMerge()

  const [preview, setPreview] = useState<CanvasThreeWayMergePreviewResponse | null>(null)
  const [previewTick, setPreviewTick] = useState(0)
  const [resolutions, setResolutions] = useState<Record<string, MergeResolutionChoice>>({})
  const [confirmedSqlMap, setConfirmedSqlMap] = useState<Record<string, boolean>>({})
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [needsRefetch, setNeedsRefetch] = useState(false)
  const [appliedResult, setAppliedResult] = useState<CanvasThreeWayMergeApplyResponse | null>(null)

  const requestSeqRef = useRef(0)
  const previewMutateAsyncRef = useRef(previewMutation.mutateAsync)
  useEffect(() => {
    previewMutateAsyncRef.current = previewMutation.mutateAsync
  }, [previewMutation.mutateAsync])

  const triggerRefetchPreview = () => {
    setErrorMessage(null)
    setNeedsRefetch(false)
    setAppliedResult(null)
    setPreviewTick((tick) => tick + 1)
  }

  useEffect(() => {
    let active = true
    const seq = requestSeqRef.current + 1
    requestSeqRef.current = seq

    void previewMutateAsyncRef
      .current({
        canvasId,
        data: {
          base_version: baseVersion,
          local_name: localName,
          local_definition: localDefinition,
          ...(localParameters !== undefined ? { local_parameters: localParameters } : {}),
        },
      })
      .then((response) => {
        if (!active || requestSeqRef.current !== seq) {
          return
        }
        if (response.status !== 200) {
          setErrorMessage('拉取三方合并预览失败，请稍后重试。')
          return
        }
        setPreview(response.data)
        setResolutions({})
        setConfirmedSqlMap({})
        setErrorMessage(null)
        setNeedsRefetch(false)
      })
      .catch((error: unknown) => {
        if (!active || requestSeqRef.current !== seq) {
          return
        }
        const resolved = resolveMergeError(error, 'preview')
        if (resolved.message) {
          setErrorMessage(resolved.message)
        }
        setNeedsRefetch(resolved.needsRefetch)
      })

    return () => {
      active = false
      requestSeqRef.current += 1
    }
  }, [baseVersion, canvasId, localDefinition, localName, localParameters, previewTick])

  const conflicts: MergeConflictItem[] = useMemo(() => preview?.conflicts ?? [], [preview?.conflicts])

  const resolvedConflictCount = useMemo(
    () => conflicts.filter((item) => resolutions[item.conflict_key] !== undefined).length,
    [conflicts, resolutions],
  )
  const allConflictsResolved = conflicts.length === 0 || resolvedConflictCount === conflicts.length

  const aiDraftSqlNodes = useMemo(() => extractAiDraftSqlNodes(preview, resolutions), [preview, resolutions])
  const allSqlConfirmed = useMemo(
    () => aiDraftSqlNodes.every((node) => confirmedSqlMap[node.confirmKey] === true),
    [aiDraftSqlNodes, confirmedSqlMap],
  )

  const busy = previewMutation.isPending || applyMutation.isPending
  const canSubmit =
    Boolean(preview) && !busy && !needsRefetch && !appliedResult && allConflictsResolved && allSqlConfirmed

  const handleApplyMerge = async () => {
    if (!preview || !canSubmit) {
      return
    }
    setErrorMessage(null)
    setNeedsRefetch(false)

    try {
      const sqlConfirmations: Record<string, string> = {}
      for (const node of aiDraftSqlNodes) {
        sqlConfirmations[node.id] = await computeSqlSha256Hex(node.sql)
      }

      const payloadResolutions: CanvasThreeWayMergeApplyRequestResolutions = {}
      for (const conflict of conflicts) {
        const decision = resolutions[conflict.conflict_key]
        if (decision) {
          payloadResolutions[conflict.conflict_key] = decision
        }
      }

      const response = await applyMutation.mutateAsync({
        canvasId,
        data: {
          base_version: preview.base_version,
          local_name: localName,
          local_definition: localDefinition,
          ...(localParameters !== undefined ? { local_parameters: localParameters } : {}),
          expected_server_version: preview.server_version,
          resolutions: payloadResolutions,
          ...(Object.keys(sqlConfirmations).length > 0 ? { sql_confirmations: sqlConfirmations } : {}),
        },
      })

      if (response.status !== 200) {
        setErrorMessage('三方合并落盘失败，请稍后重试。')
        return
      }

      setAppliedResult(response.data)
      onMerged(response.data)
    } catch (error: unknown) {
      const resolved = resolveMergeError(error, 'apply')
      if (resolved.message) {
        setErrorMessage(resolved.message)
      }
      setNeedsRefetch(resolved.needsRefetch)
    }
  }

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !applyMutation.isPending) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog
          // React Flow 约定类名，避免底层画布拦截弹窗内的键盘输入
          // eslint-disable-next-line better-tailwindcss/no-unknown-classes
          className="nokey flex max-h-[min(85dvh,840px)] w-full max-w-[880px] flex-col overflow-hidden rounded-lg"
        >
          <Modal.CloseTrigger isDisabled={applyMutation.isPending} />
          <Modal.Header className="shrink-0">
            <div className="flex items-center justify-between gap-2 pe-6">
              <div className="flex min-w-0 items-center gap-2.5">
                <GitMerge className="size-5 shrink-0 text-accent" aria-hidden="true" />
                <div className="min-w-0">
                  <Modal.Heading>画布三方冲突合并</Modal.Heading>
                  <p className="mt-0.5 text-xs text-muted">
                    基于共同基线对比服务端与本地修改，逐项人工裁决冲突并递增生成新版本。
                  </p>
                </div>
              </div>
              <Button
                size="sm"
                variant="ghost"
                isDisabled={busy}
                data-testid="merge-header-refetch-btn"
                onPress={() => {
                  triggerRefetchPreview()
                }}
              >
                <RefreshCw className="size-3.5" aria-hidden="true" />
                重新拉取最新差异
              </Button>
            </div>
          </Modal.Header>

          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-sm">
            <div className="grid min-w-0 gap-4">
              {/* 错误提示（含 409 版本冲突重新拉取引导） */}
              {errorMessage ? (
                <Alert status={needsRefetch ? 'warning' : 'danger'} role="alert" data-testid="merge-error-alert">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>{needsRefetch ? '服务端版本已更新' : '合并操作未完成'}</Alert.Title>
                    <Alert.Description>
                      <div className="flex flex-col gap-2">
                        <span>{errorMessage}</span>
                        {needsRefetch ? (
                          <div>
                            <Button
                              size="sm"
                              variant="primary"
                              isDisabled={busy}
                              data-testid="merge-refetch-btn"
                              onPress={() => {
                                triggerRefetchPreview()
                              }}
                            >
                              <RefreshCw className="size-3.5" aria-hidden="true" />
                              重新拉取最新差异
                            </Button>
                          </div>
                        ) : null}
                      </div>
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : null}

              {/* 落盘结果反馈 */}
              {appliedResult ? (
                appliedResult.python_confirmations_cleared ? (
                  <Alert status="warning" data-testid="merge-python-cleared-alert">
                    <Alert.Indicator>
                      <ShieldAlert className="size-4" aria-hidden="true" />
                    </Alert.Indicator>
                    <Alert.Content>
                      <Alert.Title>
                        合并已落盘至 v{formatNumber(appliedResult.merged_version)}，请重新确认 Python 节点签章
                      </Alert.Title>
                      <Alert.Description>
                        本次三方合并涉及 Python
                        节点代码或上游血缘变化，旧确认签章已自动清空。请在运行画布前重新人工核对并确认相关 Python
                        节点签章。
                      </Alert.Description>
                    </Alert.Content>
                  </Alert>
                ) : (
                  <Alert status="success" data-testid="merge-apply-success-alert">
                    <Alert.Indicator>
                      <CheckCircle2 className="size-4" aria-hidden="true" />
                    </Alert.Indicator>
                    <Alert.Content>
                      <Alert.Title>三方合并已成功落盘至 v{formatNumber(appliedResult.merged_version)}</Alert.Title>
                      <Alert.Description className="tabular-nums">
                        已解决 {formatNumber(appliedResult.resolved_conflict_count)} 项冲突（原服务端版本 v
                        {formatNumber(appliedResult.previous_server_version)}）。
                      </Alert.Description>
                    </Alert.Content>
                  </Alert>
                )
              ) : null}

              {/* 加载预览状态 */}
              {previewMutation.isPending && !preview ? (
                <div
                  role="status"
                  data-testid="merge-preview-loading"
                  className="flex items-center gap-2 rounded-lg border border-separator bg-surface-secondary px-4 py-6 text-xs text-muted"
                >
                  <Spinner size="sm" />
                  <span>正在计算基线、服务端与本地三方差异…</span>
                </div>
              ) : preview ? (
                <>
                  {/* 版本与结构变更摘要 */}
                  <section
                    aria-label="版本对比与结构变更摘要"
                    data-testid="merge-summary-section"
                    className="grid gap-3 rounded-lg border border-separator bg-surface-secondary p-3.5 text-xs"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-2 tabular-nums">
                        <Chip size="sm" variant="soft">
                          基线 v{formatNumber(preview.base_version)}
                        </Chip>
                        <span className="text-muted">vs</span>
                        <Chip size="sm" variant="soft" color="accent">
                          服务端最新 v{formatNumber(preview.server_version)}
                        </Chip>
                      </div>
                      <Chip
                        size="sm"
                        variant="soft"
                        color={conflicts.length === 0 ? 'success' : 'warning'}
                        className="tabular-nums"
                      >
                        {conflicts.length === 0 ? '零冲突' : `${formatNumber(conflicts.length)} 项冲突待裁决`}
                      </Chip>
                    </div>

                    <dl className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                      <div className="rounded-md border border-separator bg-surface px-3 py-2">
                        <dt className="text-muted">节点结构变更</dt>
                        <dd className="mt-1 font-medium text-foreground tabular-nums">
                          新增 {formatNumber(preview.summary.added_nodes)} · 修改{' '}
                          {formatNumber(preview.summary.updated_nodes)} · 删除{' '}
                          {formatNumber(preview.summary.removed_nodes)}
                        </dd>
                      </div>
                      <div className="rounded-md border border-separator bg-surface px-3 py-2">
                        <dt className="text-muted">连线结构变更</dt>
                        <dd className="mt-1 font-medium text-foreground tabular-nums">
                          新增 {formatNumber(preview.summary.added_edges)} · 修改{' '}
                          {formatNumber(preview.summary.updated_edges)} · 删除{' '}
                          {formatNumber(preview.summary.removed_edges)}
                        </dd>
                      </div>
                      <div className="rounded-md border border-separator bg-surface px-3 py-2">
                        <dt className="text-muted">冲突裁决进度</dt>
                        <dd className="mt-1 font-medium text-foreground tabular-nums">
                          已裁决 {formatNumber(resolvedConflictCount)} / {formatNumber(conflicts.length)} 项
                        </dd>
                      </div>
                    </dl>
                  </section>

                  {/* 零冲突提示 或 逐条冲突裁决列表 */}
                  {conflicts.length === 0 ? (
                    <Alert status="success" data-testid="merge-zero-conflict-alert">
                      <Alert.Indicator>
                        <CheckCircle2 className="size-4" aria-hidden="true" />
                      </Alert.Indicator>
                      <Alert.Content>
                        <Alert.Title>零冲突，可直接自动合并</Alert.Title>
                        <Alert.Description>
                          本地修改与服务端最新版本互不重叠，确认下方信息后即可直接落盘为新版本。
                        </Alert.Description>
                      </Alert.Content>
                    </Alert>
                  ) : (
                    <section aria-label="逐项冲突裁决" className="grid gap-3" data-testid="merge-conflicts-list">
                      <div className="flex items-center justify-between gap-2">
                        <h3 className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
                          <AlertTriangle className="size-4 text-warning-soft-foreground" aria-hidden="true" />
                          <span>请逐条裁决冲突项（全部完成后方可提交落盘）</span>
                        </h3>
                      </div>

                      <ul className="grid gap-3">
                        {conflicts.map((conflict) => {
                          const choice = resolutions[conflict.conflict_key]
                          return (
                            <li
                              key={conflict.conflict_key}
                              data-testid={`merge-conflict-item-${conflict.conflict_key}`}
                              className={`grid gap-3 rounded-lg border p-3.5 text-xs ${
                                choice ? 'border-accent-border bg-surface' : 'border-warning-border bg-surface'
                              }`}
                            >
                              <div className="flex flex-wrap items-start justify-between gap-2">
                                <div className="grid min-w-0 gap-1">
                                  <div className="flex flex-wrap items-center gap-1.5">
                                    <Chip size="sm" variant="soft" color="warning">
                                      {ENTITY_KIND_LABELS[conflict.entity_kind]}
                                    </Chip>
                                    <Chip size="sm" variant="soft">
                                      {CONFLICT_KIND_LABELS[conflict.conflict_kind]}
                                    </Chip>
                                    <code className="rounded-sm bg-surface-secondary px-1.5 py-0.5 font-mono text-[11px] text-foreground">
                                      {conflict.conflict_key}
                                    </code>
                                  </div>
                                  <p className="font-medium text-foreground">{conflict.summary}</p>
                                </div>

                                <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                                  <Button
                                    size="sm"
                                    variant={choice === 'use_server' ? 'primary' : 'outline'}
                                    aria-pressed={choice === 'use_server'}
                                    isDisabled={busy || Boolean(appliedResult)}
                                    data-testid={`conflict-use-server-${conflict.conflict_key}`}
                                    onPress={() => {
                                      setResolutions((prev) => ({
                                        ...prev,
                                        [conflict.conflict_key]: 'use_server',
                                      }))
                                    }}
                                  >
                                    保留服务端
                                  </Button>
                                  <Button
                                    size="sm"
                                    variant={choice === 'use_local' ? 'primary' : 'outline'}
                                    aria-pressed={choice === 'use_local'}
                                    isDisabled={busy || Boolean(appliedResult)}
                                    data-testid={`conflict-use-local-${conflict.conflict_key}`}
                                    onPress={() => {
                                      setResolutions((prev) => ({
                                        ...prev,
                                        [conflict.conflict_key]: 'use_local',
                                      }))
                                    }}
                                  >
                                    保留本地
                                  </Button>
                                </div>
                              </div>

                              {/* 服务端 vs 本地 JSON 对比 */}
                              <div className="grid grid-cols-1 gap-2.5 md:grid-cols-2">
                                <div
                                  className={`grid gap-1 rounded-md border p-2.5 ${
                                    choice === 'use_server'
                                      ? 'border-accent bg-accent-soft/30'
                                      : 'border-separator bg-surface-secondary'
                                  }`}
                                >
                                  <div className="flex items-center justify-between text-[11px] font-medium text-muted">
                                    <span>服务端版本（v{formatNumber(preview.server_version)}）</span>
                                    {choice === 'use_server' ? (
                                      <span className="text-accent-soft-foreground">已选用</span>
                                    ) : null}
                                  </div>
                                  <pre className="max-h-44 overflow-auto font-mono text-[11px] leading-relaxed break-all whitespace-pre-wrap text-foreground">
                                    {formatJsonPreview(conflict.server_value)}
                                  </pre>
                                </div>

                                <div
                                  className={`grid gap-1 rounded-md border p-2.5 ${
                                    choice === 'use_local'
                                      ? 'border-accent bg-accent-soft/30'
                                      : 'border-separator bg-surface-secondary'
                                  }`}
                                >
                                  <div className="flex items-center justify-between text-[11px] font-medium text-muted">
                                    <span>本地待合并版本</span>
                                    {choice === 'use_local' ? (
                                      <span className="text-accent-soft-foreground">已选用</span>
                                    ) : null}
                                  </div>
                                  <pre className="max-h-44 overflow-auto font-mono text-[11px] leading-relaxed break-all whitespace-pre-wrap text-foreground">
                                    {formatJsonPreview(conflict.local_value)}
                                  </pre>
                                </div>
                              </div>
                            </li>
                          )
                        })}
                      </ul>
                    </section>
                  )}

                  {/* AI 起草 SQL 节点人工核对区 */}
                  {aiDraftSqlNodes.length > 0 ? (
                    <section
                      aria-label="AI 起草 SQL 节点人工核对"
                      data-testid="merge-ai-sql-confirm-section"
                      className="grid gap-3 rounded-lg border border-warning-border bg-warning-soft p-3.5 text-xs"
                    >
                      <div className="flex items-start gap-2">
                        <Code2 className="mt-0.5 size-4 shrink-0 text-warning-soft-foreground" aria-hidden="true" />
                        <div className="grid gap-0.5">
                          <h3 className="font-semibold text-foreground">
                            检测到 {formatNumber(aiDraftSqlNodes.length)} 个 AI 起草 SQL 节点，落盘前需逐项人工核对
                          </h3>
                          <p className="text-muted">
                            勾选确认后系统将计算 SQL 语句的 SHA-256 摘要提交至服务端校验，防止未核对 SQL 进入正式版本。
                          </p>
                        </div>
                      </div>

                      <ul className="grid gap-2.5">
                        {aiDraftSqlNodes.map((node) => {
                          const checked = confirmedSqlMap[node.confirmKey] === true
                          return (
                            <li
                              key={node.confirmKey}
                              className="grid gap-2 rounded-md border border-separator bg-surface p-3"
                            >
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <span className="font-medium text-foreground">
                                  节点 {node.label}（<code className="font-mono">{node.id}</code>）
                                </span>
                                <Chip size="sm" variant="soft" color="warning">
                                  AI 起草 SQL
                                </Chip>
                              </div>
                              <pre className="max-h-36 overflow-auto rounded-md border border-separator bg-surface-secondary p-2 font-mono text-[11px] leading-relaxed whitespace-pre-wrap text-foreground">
                                {node.sql || '（空 SQL）'}
                              </pre>
                              <ProCheckbox
                                checked={checked}
                                disabled={busy || Boolean(appliedResult)}
                                data-testid={`merge-sql-confirm-${node.id}`}
                                label={`我已人工核对节点 ${node.id} 的 SQL 语句并确认合并落盘`}
                                onChange={(nextChecked) => {
                                  setConfirmedSqlMap((prev) => ({
                                    ...prev,
                                    [node.confirmKey]: nextChecked,
                                  }))
                                }}
                              />
                            </li>
                          )
                        })}
                      </ul>
                    </section>
                  ) : null}
                </>
              ) : null}
            </div>
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            {appliedResult ? (
              <Button variant="primary" data-testid="merge-done-close-btn" onPress={onClose}>
                完成并关闭
              </Button>
            ) : (
              <>
                <Button variant="ghost" isDisabled={applyMutation.isPending} onPress={onClose}>
                  取消
                </Button>
                <Button
                  variant="primary"
                  isDisabled={!canSubmit}
                  isPending={applyMutation.isPending}
                  data-testid="merge-apply-submit-btn"
                  onPress={() => {
                    void handleApplyMerge()
                  }}
                >
                  <GitMerge className="size-4" aria-hidden="true" />
                  {applyMutation.isPending ? '正在落盘合并…' : '确认合并并落盘'}
                </Button>
              </>
            )}
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

export default CanvasConflictMergeModal
