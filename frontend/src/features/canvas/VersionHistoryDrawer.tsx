/**
 * 画布不可变历史版本时间线、结构化差异与安全回滚弹窗（P2-05 / #340，ADR 0024 Q24）。
 *
 * 对接 listCanvasVersions / diffCanvasVersions / rollbackCanvasVersion：
 * - 展示所有不可变历史快照（版本号、备注 note、rule_versions、restored_from_version、plan_sha256）
 * - 支持任意两版结构化差异对比（新增/删除/修改节点、连线、参数、规则版本）
 * - 支持带说明与二次确认的安全回滚（生成新递增版本，绝不抹除历史）并通知父画布刷新状态。
 */

import { Alert, Button, Chip, Input, Modal, Spinner } from '@heroui/react'
import { CheckCircle2, GitCompare, History, RefreshCw, RotateCcw, ShieldAlert } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'

import {
  ErrorCode,
  type CanvasRollbackRequest,
  type CanvasRollbackResult,
  type CanvasVersionDiff,
  type CanvasVersionItem,
  type CanvasVersionList,
  type DiffCanvasVersionsParams,
} from '@/api/generated/model'
import {
  diffCanvasVersions as diffCanvasVersionsRaw,
  listCanvasVersions as listCanvasVersionsRaw,
  rollbackCanvasVersion as rollbackCanvasVersionRaw,
} from '@/api/generated/react-query/analysis/analysis'
import { ProSelect } from '@/components/common/ProSelect'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'

export interface CanvasVersionHistoryApi {
  listVersions: (canvasId: string, options?: { signal?: AbortSignal }) => Promise<CanvasVersionList>
  diffVersions: (
    canvasId: string,
    params: DiffCanvasVersionsParams,
    options?: { signal?: AbortSignal },
  ) => Promise<CanvasVersionDiff>
  rollbackVersion: (
    canvasId: string,
    payload: CanvasRollbackRequest,
    options?: { signal?: AbortSignal },
  ) => Promise<CanvasRollbackResult>
}

const DEFAULT_API: CanvasVersionHistoryApi = {
  listVersions: async (canvasId, options) => {
    const res = await listCanvasVersionsRaw(canvasId, { signal: options?.signal })
    if (res.status !== 200) throw new Error('加载版本历史失败')
    return res.data
  },
  diffVersions: async (canvasId, params, options) => {
    const res = await diffCanvasVersionsRaw(canvasId, params, { signal: options?.signal })
    if (res.status !== 200) throw new Error('对比版本差异失败')
    return res.data
  },
  rollbackVersion: async (canvasId, payload, options) => {
    const res = await rollbackCanvasVersionRaw(canvasId, payload, { signal: options?.signal })
    if (res.status !== 200) throw new Error('回滚画布版本失败')
    return res.data
  },
}

const CHANGE_TYPE_META = {
  added: { label: '新增', color: 'success' as const },
  removed: { label: '删除', color: 'danger' as const },
  modified: { label: '修改', color: 'accent' as const },
  unknown: { label: '未知', color: 'warning' as const },
}

function formatJsonBrief(value: unknown): string {
  if (value === null || value === undefined) return EMPTY_DISPLAY
  if (typeof value === 'string') return value
  if (typeof value === 'number') return formatNumber(value, { maximumFractionDigits: 4 })
  if (typeof value === 'boolean') return value ? '是' : '否'
  try {
    const serialized = JSON.stringify(value)
    return serialized.length > 120 ? `${serialized.slice(0, 117)}…` : serialized
  } catch {
    return '[结构化对象]'
  }
}

function resolveVersionError(error: unknown, context: 'list' | 'diff' | 'rollback'): string | null {
  if (isGloballyHandledClientError(error)) return null
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.PERMISSION_DENIED:
        return context === 'rollback'
          ? '当前账号无权回滚该画布（或缺少回滚目标版本依赖的数据集/Python 授权）。'
          : '当前账号无权查看该画布的版本历史或差异。'
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        return '画布版本已发生并发更新，请先刷新版本列表后再重试回滚。'
      case ErrorCode.NOT_FOUND:
        return '目标画布或历史版本不存在，或当前账号无权查看。'
      case ErrorCode.VALIDATION_FAILED:
        return '版本参数无效或目标版本无法回滚，请核对后重试。'
      default:
        return '版本历史操作失败，请稍后重试。'
    }
  }
  return '网络异常，未能完成版本操作，请重试。'
}

export interface VersionHistoryDrawerProps {
  isOpen: boolean
  onClose: () => void
  canvasId: string
  canvasName?: string
  currentVersion: number
  canRollback: boolean
  hasUnsavedChanges?: boolean
  api?: CanvasVersionHistoryApi
  onRolledBack?: (result: CanvasRollbackResult) => void | Promise<void>
}

export function VersionHistoryDrawer(props: VersionHistoryDrawerProps) {
  if (!props.isOpen) return null
  return <VersionHistoryContent key={`${props.canvasId}:${String(props.currentVersion)}`} {...props} />
}

function VersionHistoryContent({
  onClose,
  canvasId,
  canvasName,
  currentVersion,
  canRollback,
  hasUnsavedChanges = false,
  api = DEFAULT_API,
  onRolledBack,
}: VersionHistoryDrawerProps) {
  const [versions, setVersions] = useState<CanvasVersionItem[]>([])
  const [liveDatasetVersions, setLiveDatasetVersions] = useState<Record<string, number>>({})
  const [liveFileInputVersions, setLiveFileInputVersions] = useState<Record<string, number>>({})
  const [datasetNames, setDatasetNames] = useState<Record<string, string>>({})
  const [latestVersion, setLatestVersion] = useState(currentVersion)
  const [listTick, setListTick] = useState(0)
  const [loadedListTick, setLoadedListTick] = useState(-1)
  const [fromVersion, setFromVersion] = useState<number | null>(null)
  const [toVersion, setToVersion] = useState<number | null>(null)
  const [diffState, setDiffState] = useState<{ key: string; data: CanvasVersionDiff | null } | null>(null)
  const [rollbackTarget, setRollbackTarget] = useState<CanvasVersionItem | null>(null)
  const [rollbackNote, setRollbackNote] = useState('')
  const [rollingBack, setRollingBack] = useState(false)
  const [rollbackSuccess, setRollbackSuccess] = useState<CanvasRollbackResult | null>(null)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)

  const loadingList = loadedListTick !== listTick
  const diffKey =
    fromVersion !== null && toVersion !== null && fromVersion !== toVersion
      ? `${String(fromVersion)}:${String(toVersion)}`
      : null
  const diff = diffKey && diffState?.key === diffKey ? diffState.data : null
  const loadingDiff = Boolean(diffKey) && diffState?.key !== diffKey

  useEffect(() => {
    let cancelled = false
    void api
      .listVersions(canvasId)
      .then((response) => {
        if (cancelled) return
        setVersions(response.items)
        setLiveDatasetVersions(response.live_dataset_versions ?? {})
        setLiveFileInputVersions(response.live_file_input_versions ?? {})
        setDatasetNames(response.dataset_names ?? {})
        setLatestVersion(response.current_version)
        setErrorMessage(null)
        if (response.items.length >= 2) {
          const newest = response.items[0]?.version ?? response.current_version
          const previous = response.items[1]?.version ?? newest
          setFromVersion((prev) => prev ?? previous)
          setToVersion((prev) => prev ?? newest)
        } else if (response.items.length === 1) {
          const only = response.items[0]?.version ?? response.current_version
          setFromVersion(only)
          setToVersion(only)
        }
      })
      .catch((error: unknown) => {
        if (cancelled) return
        const msg = resolveVersionError(error, 'list')
        if (msg) setErrorMessage(msg)
      })
      .finally(() => {
        if (!cancelled) setLoadedListTick(listTick)
      })
    return () => {
      cancelled = true
    }
  }, [api, canvasId, listTick])

  useEffect(() => {
    if (!diffKey || fromVersion === null || toVersion === null) {
      return
    }
    let cancelled = false
    void api
      .diffVersions(canvasId, { from_version: fromVersion, to_version: toVersion })
      .then((result) => {
        if (!cancelled) {
          setDiffState({ key: diffKey, data: result })
        }
      })
      .catch((error: unknown) => {
        if (cancelled) return
        setDiffState({ key: diffKey, data: null })
        const msg = resolveVersionError(error, 'diff')
        if (msg) setErrorMessage(msg)
      })
    return () => {
      cancelled = true
    }
  }, [api, canvasId, diffKey, fromVersion, toVersion])

  const handleConfirmRollback = async () => {
    if (!rollbackTarget || rollingBack) return
    setRollingBack(true)
    setErrorMessage(null)
    setRollbackSuccess(null)
    try {
      const result = await api.rollbackVersion(canvasId, {
        expected_version: latestVersion,
        target_version: rollbackTarget.version,
        ...(rollbackNote.trim() ? { note: rollbackNote.trim() } : {}),
      })
      setRollbackSuccess(result)
      setRollbackTarget(null)
      setRollbackNote('')
      setLatestVersion(result.new_version)
      setListTick((n) => n + 1)
      await onRolledBack?.(result)
    } catch (error) {
      const msg = resolveVersionError(error, 'rollback')
      if (msg) setErrorMessage(msg)
    } finally {
      setRollingBack(false)
    }
  }

  const versionOptions = useMemo(
    () =>
      versions.map((item) => ({
        value: String(item.version),
        label: `v${formatNumber(item.version)}${item.is_current ? '（当前）' : ''}${item.note ? ` · ${item.note}` : ''}`,
      })),
    [versions],
  )

  const busy = loadingList || loadingDiff || rollingBack

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !rollingBack) onClose()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog
          // React Flow 约定类名（isInputDOMNode），防止底层画布拦截弹窗内键盘事件
          // eslint-disable-next-line better-tailwindcss/no-unknown-classes
          className="nokey flex max-h-[min(85dvh,840px)] w-full max-w-[880px] flex-col overflow-hidden rounded-lg"
        >
          <Modal.CloseTrigger isDisabled={rollingBack} />
          <Modal.Header className="shrink-0">
            <div className="flex items-center justify-between gap-2 pe-6">
              <div className="flex min-w-0 items-center gap-2.5">
                <History className="size-5 shrink-0 text-accent" aria-hidden="true" />
                <div className="min-w-0">
                  <Modal.Heading>{canvasName ? `${canvasName} · 版本历史与回滚` : '画布版本历史与回滚'}</Modal.Heading>
                  <p className="mt-0.5 text-xs text-muted">
                    所有历史版本均不可变保留；回滚通过生成新递增版本恢复定义，绝不抹除历史快照。
                  </p>
                </div>
              </div>
              <Button
                size="sm"
                variant="ghost"
                isDisabled={busy}
                aria-label="刷新版本历史"
                onPress={() => {
                  setListTick((n) => n + 1)
                }}
              >
                <RefreshCw className="size-3.5" aria-hidden="true" />
                刷新
              </Button>
            </div>
          </Modal.Header>

          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-sm">
            <div className="grid min-w-0 gap-4">
              {hasUnsavedChanges && (
                <Alert status="warning">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>当前存在未保存的个人草稿修改</Alert.Title>
                    <Alert.Description>
                      执行安全回滚将刷新并切回新生成的正式版本，建议先确认草稿修改不再需要或另存为新画布。
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {errorMessage && (
                <Alert status="danger" role="alert" data-testid="version-history-error">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>操作未完成</Alert.Title>
                    <Alert.Description>{errorMessage}</Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {rollbackSuccess && (
                <Alert status="success" data-testid="version-rollback-success">
                  <Alert.Indicator>
                    <CheckCircle2 className="size-4" aria-hidden="true" />
                  </Alert.Indicator>
                  <Alert.Content>
                    <Alert.Title>
                      已安全回滚至 v{formatNumber(rollbackSuccess.restored_from_version)}，生成新版本 v
                      {formatNumber(rollbackSuccess.new_version)}
                    </Alert.Title>
                    <Alert.Description>
                      {rollbackSuccess.cleared_python_confirmations
                        ? '回滚后的定义包含 Python 节点，已清空过期代码签章，运行前需重新确认。'
                        : '画布已同步更新至最新回滚版本。'}
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {/* 二次确认安全回滚面板 */}
              {rollbackTarget && (
                <section
                  aria-label="确认安全回滚"
                  data-testid="version-rollback-confirm-panel"
                  className="grid gap-3 rounded-lg border border-warning-border bg-warning-soft p-3.5 text-xs"
                >
                  <div className="flex items-start gap-2">
                    <ShieldAlert className="mt-0.5 size-4 shrink-0 text-warning-soft-foreground" aria-hidden="true" />
                    <div className="grid gap-1">
                      <h3 className="font-semibold text-foreground">
                        确认将画布从 v{formatNumber(latestVersion)} 安全回滚至 v{formatNumber(rollbackTarget.version)}？
                      </h3>
                      <p className="text-muted">
                        系统将保留全部历史版本，并基于 v{formatNumber(rollbackTarget.version)} 的规范定义创建新版本 v
                        {formatNumber(latestVersion + 1)}；若包含 Python 节点，旧代码签章将被自动清空。
                      </p>
                    </div>
                  </div>
                  <label className="grid gap-1">
                    <span className="font-medium text-foreground">回滚说明（可选）</span>
                    <Input
                      aria-label="回滚说明"
                      placeholder="例如：恢复至大促前已验证口径版本"
                      maxLength={255}
                      disabled={rollingBack}
                      value={rollbackNote}
                      onChange={(e) => {
                        setRollbackNote(e.target.value)
                      }}
                    />
                  </label>
                  <div className="flex flex-wrap items-center justify-end gap-2">
                    <Button
                      size="sm"
                      variant="ghost"
                      isDisabled={rollingBack}
                      onPress={() => {
                        setRollbackTarget(null)
                        setRollbackNote('')
                      }}
                    >
                      取消
                    </Button>
                    <Button
                      size="sm"
                      variant="primary"
                      isPending={rollingBack}
                      isDisabled={rollingBack}
                      data-testid="confirm-rollback-btn"
                      onPress={() => {
                        void handleConfirmRollback()
                      }}
                    >
                      <RotateCcw className="size-3.5" aria-hidden="true" />
                      {rollingBack ? '回滚中…' : '确认安全回滚'}
                    </Button>
                  </div>
                </section>
              )}

              {/* 1. 不可变版本时间线 */}
              <section aria-label="不可变历史版本时间线" className="grid gap-2">
                <div className="flex items-center justify-between gap-2">
                  <h3 className="text-xs font-semibold text-foreground">
                    不可变版本时间线（共 {formatNumber(versions.length)} 版 · 当前 v{formatNumber(latestVersion)}）
                  </h3>
                </div>
                {loadingList ? (
                  <div className="flex items-center gap-2 rounded-lg border border-separator bg-surface-secondary px-3 py-4 text-xs text-muted">
                    <Spinner size="sm" />
                    <span>正在加载版本历史…</span>
                  </div>
                ) : versions.length === 0 ? (
                  <p className="rounded-lg border border-separator bg-surface-secondary px-3 py-4 text-xs text-muted">
                    暂无历史版本快照。
                  </p>
                ) : (
                  <ul className="grid gap-2" data-testid="version-timeline-list">
                    {versions.map((item) => {
                      const ruleEntries = Object.entries(item.rule_versions ?? {})
                      return (
                        <li
                          key={`${item.canvas_id}-v${String(item.version)}`}
                          className={`grid gap-2 rounded-lg border p-3 text-xs ${
                            item.is_current ? 'border-accent bg-accent-soft/20' : 'border-separator bg-surface'
                          }`}
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                              <Chip size="sm" variant="soft" color={item.is_current ? 'accent' : 'default'}>
                                v{formatNumber(item.version)}
                              </Chip>
                              <span className="truncate font-semibold text-foreground">{item.name}</span>
                              {item.is_current && (
                                <Chip size="sm" variant="soft" color="success">
                                  当前版本
                                </Chip>
                              )}
                              {item.restored_from_version != null && (
                                <Chip size="sm" variant="soft" color="warning">
                                  回滚自 v{formatNumber(item.restored_from_version)}
                                </Chip>
                              )}
                              {item.is_recipe && (
                                <Chip size="sm" variant="soft">
                                  配方
                                </Chip>
                              )}
                            </div>
                            <span className="shrink-0 text-muted tabular-nums">{formatDateTime(item.created_at)}</span>
                          </div>

                          <div className="text-foreground">
                            <span className="text-muted">版本备注：</span>
                            {item.note?.trim() || <span className="text-muted">无备注</span>}
                          </div>

                          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted">
                            <span className="font-mono" title={item.plan_sha256}>
                              SHA-256：{item.plan_sha256.slice(0, 12)}…
                            </span>
                            {ruleEntries.length > 0 && (
                              <span className="inline-flex flex-wrap items-center gap-1">
                                <span>规则版本：</span>
                                {ruleEntries.map(([ruleId, ruleVers]) => (
                                  <Chip key={ruleId} size="sm" variant="soft">
                                    {ruleId.slice(0, 8)} {ruleVers.map((v) => `v${formatNumber(v)}`).join(' / ')}
                                  </Chip>
                                ))}
                              </span>
                            )}
                          </div>

                          {/* 输入数据与文件批次版本快照（老快照未记录明确显示未知，绝不回填当前值） */}
                          <div
                            className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted"
                            data-testid={`version-data-snapshot-v${String(item.version)}`}
                          >
                            <span>输入数据快照：</span>
                            {item.data_versions_recorded === false || item.dataset_versions == null ? (
                              <Chip size="sm" variant="soft" color="warning">
                                历史未记录（未知）
                              </Chip>
                            ) : Object.keys(item.dataset_versions).length === 0 ? (
                              <span>无外部数据集依赖</span>
                            ) : (
                              Object.entries(item.dataset_versions).map(([dsId, dsVer]) => {
                                const fileVer = item.file_input_versions?.[dsId]
                                const liveDsVer = liveDatasetVersions[dsId]
                                const liveFileVer = liveFileInputVersions[dsId]
                                const drifted =
                                  (liveDsVer !== undefined && liveDsVer !== dsVer) ||
                                  (fileVer !== undefined && liveFileVer !== undefined && liveFileVer !== fileVer)
                                const label = datasetNames[dsId] ?? `数据集 ${dsId.slice(0, 8)}`
                                return (
                                  <Chip
                                    key={dsId}
                                    size="sm"
                                    variant="soft"
                                    color={drifted ? 'warning' : 'default'}
                                    className="tabular-nums"
                                  >
                                    {label} · 数据 v{formatNumber(dsVer)}
                                    {fileVer !== undefined ? ` / 批次 #${formatNumber(fileVer)}` : ''}
                                    {drifted ? '（当前已更新）' : ''}
                                  </Chip>
                                )
                              })
                            )}
                          </div>

                          <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                            <Button
                              size="sm"
                              variant={fromVersion === item.version ? 'secondary' : 'ghost'}
                              className="h-6 px-2 text-xs"
                              onPress={() => {
                                setFromVersion(item.version)
                              }}
                            >
                              设为对比源
                            </Button>
                            <Button
                              size="sm"
                              variant={toVersion === item.version ? 'secondary' : 'ghost'}
                              className="h-6 px-2 text-xs"
                              onPress={() => {
                                setToVersion(item.version)
                              }}
                            >
                              设为对比目标
                            </Button>
                            {canRollback && !item.is_current && (
                              <Button
                                size="sm"
                                variant="outline"
                                className="ms-auto h-6 gap-1 px-2 text-xs"
                                isDisabled={rollingBack}
                                data-testid={`rollback-trigger-v${String(item.version)}`}
                                onPress={() => {
                                  setRollbackTarget(item)
                                  setRollbackNote(`回滚至 v${String(item.version)}`)
                                  setErrorMessage(null)
                                }}
                              >
                                <RotateCcw className="size-3" aria-hidden="true" />
                                回滚到此版本
                              </Button>
                            )}
                          </div>
                        </li>
                      )
                    })}
                  </ul>
                )}
              </section>

              {/* 2. 双版本结构化差异 */}
              {versions.length >= 2 && (
                <section
                  aria-label="双版本结构化差异"
                  data-testid="version-diff-panel"
                  className="grid gap-3 rounded-lg border border-separator bg-surface p-3.5 text-xs"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <h3 className="flex items-center gap-1.5 font-semibold text-foreground">
                      <GitCompare className="size-4 text-accent" aria-hidden="true" />
                      双版本结构化差异
                    </h3>
                  </div>

                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                    <ProSelect
                      label="对比源版本（旧）"
                      value={fromVersion !== null ? String(fromVersion) : ''}
                      options={versionOptions}
                      onChange={(val) => {
                        const num = Number(val)
                        if (Number.isInteger(num) && num >= 1) setFromVersion(num)
                      }}
                    />
                    <ProSelect
                      label="对比目标版本（新）"
                      value={toVersion !== null ? String(toVersion) : ''}
                      options={versionOptions}
                      onChange={(val) => {
                        const num = Number(val)
                        if (Number.isInteger(num) && num >= 1) setToVersion(num)
                      }}
                    />
                  </div>

                  {fromVersion !== null && toVersion !== null && fromVersion === toVersion ? (
                    <p className="text-muted">请选择两个不同的版本号查看结构化差异。</p>
                  ) : loadingDiff ? (
                    <div className="flex items-center gap-2 py-2 text-muted">
                      <Spinner size="sm" />
                      <span>正在计算结构化差异…</span>
                    </div>
                  ) : diff ? (
                    <div className="grid gap-3">
                      <div className="flex flex-wrap items-center justify-between gap-2 rounded-md bg-surface-secondary px-3 py-2">
                        <span className="font-medium text-foreground">{diff.summary}</span>
                        <Chip size="sm" variant="soft" color={diff.plan_sha256_equal ? 'default' : 'accent'}>
                          {diff.plan_sha256_equal ? '规范定义一致' : '规范定义已变更'}
                        </Chip>
                      </div>

                      {diff.name_changed && (
                        <p className="text-muted">
                          画布名称变更：<span className="text-foreground">{diff.from_name}</span> →{' '}
                          <span className="font-medium text-foreground">{diff.to_name}</span>
                        </p>
                      )}

                      {/* 节点差异 */}
                      {((diff.added_nodes?.length ?? 0) > 0 ||
                        (diff.removed_nodes?.length ?? 0) > 0 ||
                        (diff.modified_nodes?.length ?? 0) > 0) && (
                        <div className="grid gap-1.5">
                          <h4 className="font-medium text-muted">节点变更</h4>
                          <ul className="grid gap-1.5">
                            {[
                              ...(diff.added_nodes ?? []),
                              ...(diff.removed_nodes ?? []),
                              ...(diff.modified_nodes ?? []),
                            ].map((entry) => {
                              const meta = CHANGE_TYPE_META[entry.change_type]
                              return (
                                <li
                                  key={`${entry.change_type}-${entry.node_id}`}
                                  className="grid gap-1 rounded-md border border-separator bg-surface-secondary/50 p-2"
                                >
                                  <div className="flex flex-wrap items-center gap-1.5">
                                    <Chip size="sm" variant="soft" color={meta.color}>
                                      {meta.label}
                                    </Chip>
                                    <span className="font-mono font-medium text-foreground">{entry.node_id}</span>
                                    <span className="text-muted">
                                      {entry.label ? `${entry.label}（${entry.node_type}）` : entry.node_type}
                                    </span>
                                  </div>
                                  {(entry.field_changes?.length ?? 0) > 0 && (
                                    <ul className="grid gap-0.5 ps-2 text-[11px] text-muted">
                                      {(entry.field_changes ?? []).map((fc) => (
                                        <li key={fc.field} className="break-all">
                                          <span className="font-mono text-foreground">{fc.field}</span>：
                                          <span>{formatJsonBrief(fc.before)}</span> →{' '}
                                          <span className="font-medium text-foreground">
                                            {formatJsonBrief(fc.after)}
                                          </span>
                                        </li>
                                      ))}
                                    </ul>
                                  )}
                                </li>
                              )
                            })}
                          </ul>
                        </div>
                      )}

                      {/* 连线差异 */}
                      {((diff.added_edges?.length ?? 0) > 0 ||
                        (diff.removed_edges?.length ?? 0) > 0 ||
                        (diff.modified_edges?.length ?? 0) > 0) && (
                        <div className="grid gap-1.5">
                          <h4 className="font-medium text-muted">连线变更</h4>
                          <ul className="grid gap-1">
                            {[
                              ...(diff.added_edges ?? []),
                              ...(diff.removed_edges ?? []),
                              ...(diff.modified_edges ?? []),
                            ].map((edge) => {
                              const meta = CHANGE_TYPE_META[edge.change_type]
                              return (
                                <li
                                  key={`${edge.change_type}-${edge.edge_id}`}
                                  className="flex flex-wrap items-center gap-1.5 rounded-md border border-separator px-2 py-1"
                                >
                                  <Chip size="sm" variant="soft" color={meta.color}>
                                    {meta.label}
                                  </Chip>
                                  <span className="font-mono text-foreground">
                                    {edge.source}:{edge.source_port} → {edge.target}:{edge.target_port}
                                  </span>
                                </li>
                              )
                            })}
                          </ul>
                        </div>
                      )}

                      {/* 配方参数差异 */}
                      {(diff.parameter_changes?.length ?? 0) > 0 && (
                        <div className="grid gap-1.5">
                          <h4 className="font-medium text-muted">配方参数变更</h4>
                          <ul className="grid gap-1">
                            {(diff.parameter_changes ?? []).map((param) => {
                              const meta = CHANGE_TYPE_META[param.change_type]
                              return (
                                <li
                                  key={`${param.change_type}-${param.name}`}
                                  className="flex flex-wrap items-center gap-1.5 rounded-md border border-separator px-2 py-1"
                                >
                                  <Chip size="sm" variant="soft" color={meta.color}>
                                    {meta.label}
                                  </Chip>
                                  <span className="font-mono text-foreground">{param.name}</span>
                                  <span className="text-muted">
                                    {param.before_kind ?? EMPTY_DISPLAY} → {param.after_kind ?? EMPTY_DISPLAY}
                                  </span>
                                </li>
                              )
                            })}
                          </ul>
                        </div>
                      )}

                      {/* 输入数据与文件批次版本差异 */}
                      {diff.data_versions_comparable === false ? (
                        <Alert status="warning" data-testid="version-diff-data-unknown">
                          <Alert.Indicator />
                          <Alert.Content>
                            <Alert.Title>输入数据版本不可比（存在历史未记录快照）</Alert.Title>
                            <Alert.Description>
                              对比版本中包含升级前保存的历史快照，当时未记录数据集或文件批次版本，系统不会用当前线上版本回填猜测。
                            </Alert.Description>
                          </Alert.Content>
                        </Alert>
                      ) : (diff.dataset_version_changes?.length ?? 0) > 0 ? (
                        <div className="grid gap-1.5" data-testid="version-diff-data-changes">
                          <h4 className="font-medium text-muted">输入数据与文件批次版本变更</h4>
                          <ul className="grid gap-1">
                            {(diff.dataset_version_changes ?? []).map((entry) => {
                              const meta = CHANGE_TYPE_META[entry.change_type]
                              const dsLabel =
                                entry.dataset_name ?? datasetNames[entry.dataset_id] ?? entry.dataset_id.slice(0, 8)
                              return (
                                <li
                                  key={`${entry.change_type}-${entry.dataset_id}`}
                                  className="flex flex-wrap items-center gap-1.5 rounded-md border border-separator px-2 py-1"
                                >
                                  <Chip size="sm" variant="soft" color={meta.color}>
                                    {meta.label}
                                  </Chip>
                                  <span className="font-medium text-foreground">{dsLabel}</span>
                                  <span className="text-muted tabular-nums">
                                    数据版本：
                                    {entry.from_dataset_version != null
                                      ? `v${formatNumber(entry.from_dataset_version)}`
                                      : EMPTY_DISPLAY}{' '}
                                    →{' '}
                                    {entry.to_dataset_version != null
                                      ? `v${formatNumber(entry.to_dataset_version)}`
                                      : EMPTY_DISPLAY}
                                  </span>
                                  {(entry.from_file_input_version != null || entry.to_file_input_version != null) && (
                                    <span className="text-muted tabular-nums">
                                      · 文件批次：
                                      {entry.from_file_input_version != null
                                        ? `#${formatNumber(entry.from_file_input_version)}`
                                        : EMPTY_DISPLAY}{' '}
                                      →{' '}
                                      {entry.to_file_input_version != null
                                        ? `#${formatNumber(entry.to_file_input_version)}`
                                        : EMPTY_DISPLAY}
                                    </span>
                                  )}
                                </li>
                              )
                            })}
                          </ul>
                        </div>
                      ) : null}

                      {/* 规则版本差异 */}
                      {(diff.rule_version_changes?.length ?? 0) > 0 && (
                        <div className="grid gap-1.5">
                          <h4 className="font-medium text-muted">标准化规则版本变更</h4>
                          <ul className="grid gap-1">
                            {(diff.rule_version_changes ?? []).map((rv) => {
                              const meta = CHANGE_TYPE_META[rv.change_type]
                              return (
                                <li
                                  key={`${rv.change_type}-${rv.rule_set_id}`}
                                  className="flex flex-wrap items-center gap-1.5 rounded-md border border-separator px-2 py-1"
                                >
                                  <Chip size="sm" variant="soft" color={meta.color}>
                                    {meta.label}
                                  </Chip>
                                  <span className="font-mono text-foreground">{rv.rule_set_id}</span>
                                  <span className="text-muted tabular-nums">
                                    {(rv.from_versions?.length ?? 0) > 0
                                      ? (rv.from_versions ?? []).map((v) => `v${formatNumber(v)}`).join(' / ')
                                      : EMPTY_DISPLAY}{' '}
                                    →{' '}
                                    {(rv.to_versions?.length ?? 0) > 0
                                      ? (rv.to_versions ?? []).map((v) => `v${formatNumber(v)}`).join(' / ')
                                      : EMPTY_DISPLAY}
                                  </span>
                                </li>
                              )
                            })}
                          </ul>
                        </div>
                      )}
                    </div>
                  ) : null}
                </section>
              )}
            </div>
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button variant="ghost" isDisabled={rollingBack} onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
