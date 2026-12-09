import { Alert, Button, Label, Modal, ProgressBar, Spinner } from '@heroui/react'
import { CheckCircle2, Download, FileSpreadsheet } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'

import { ErrorCode, ExportJobStatus, ExportScope, TaskStatus, type ExportJobResponse } from '@/api/generated/model'
import { ProRadioGroup } from '@/components/common/ProRadioGroup'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import { useSseEvent, useSseResync, type SseClient } from '@/lib/sse'

export interface ExportDownloadPayload {
  blob: Blob
  fileName?: string | null
}

export interface ExportDialogProps {
  isOpen: boolean
  onClose: () => void
  title?: string
  defaultScope?: ExportScope
  defaultFileName?: string
  sseClient?: SseClient | null
  createExport: (scope: ExportScope) => Promise<ExportJobResponse>
  getExport: (exportId: string) => Promise<ExportJobResponse>
  downloadExport: (exportId: string) => Promise<ExportDownloadPayload>
  triggerBrowserDownload?: (blob: Blob, fileName: string) => void
  onRequestArchiveExport?: () => void
  onOpenTaskCenter?: () => void
}

type ExportUiState =
  | { phase: 'idle' }
  | { phase: 'submitting' }
  | {
      phase: 'waiting'
      exportId: string
      rowCount: number | null
      progressPercent: number | null
      notice?: string
    }
  | { phase: 'downloading'; exportId: string }
  | { phase: 'completed'; exportId: string; fileName: string; rowCount: number | null }
  | { phase: 'empty' }
  | { phase: 'error'; message: string; rowLimitExceeded?: boolean }

function defaultTriggerBrowserDownload(blob: Blob, fileName: string): void {
  if (typeof URL.createObjectURL !== 'function' || typeof document === 'undefined') {
    return
  }
  const objectUrl = URL.createObjectURL(blob)
  try {
    const anchor = document.createElement('a')
    anchor.href = objectUrl
    anchor.download = fileName
    anchor.style.display = 'none'
    document.body.appendChild(anchor)
    anchor.click()
    document.body.removeChild(anchor)
  } finally {
    setTimeout(() => {
      URL.revokeObjectURL(objectUrl)
    }, 0)
  }
}

function resolveExportActionError(
  error: unknown,
): { kind: 'not_ready' } | { kind: 'fatal'; message: string; rowLimitExceeded?: boolean } | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.AUTH_REQUIRED:
      case ErrorCode.AUTH_SESSION_REVOKED:
      case ErrorCode.AUTH_SESSION_STALE:
      case ErrorCode.PASSWORD_CHANGE_REQUIRED:
      case ErrorCode.TENANT_SELECTION_REQUIRED:
      case ErrorCode.TENANT_UNAVAILABLE:
      case ErrorCode.TENANT_MAINTENANCE:
        return null
      case ErrorCode.PERMISSION_DENIED:
        return { kind: 'fatal', message: '无导出权限' }
      case ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED: {
        const limit = error.detail && typeof error.detail.limit === 'number' ? formatNumber(error.detail.limit) : null
        return {
          kind: 'fatal',
          rowLimitExceeded: true,
          message:
            limit !== null
              ? `导出数据行数超过单次上限（${limit} 条），请缩小筛选条件`
              : '导出行数超过上限，请缩小筛选条件',
        }
      }
      case ErrorCode.EXPORT_NOT_READY:
        return { kind: 'not_ready' }
      case ErrorCode.EXPORT_STALE:
        return { kind: 'fatal', message: '权限已变化，请重新生成' }
      default:
        return { kind: 'fatal', message: '导出处理失败，请稍后重试' }
    }
  }
  return { kind: 'fatal', message: '网络异常，导出请求失败，请重试' }
}

export function ExportDialog({
  isOpen,
  onClose,
  title = '导出数据',
  defaultScope = ExportScope.all_filtered,
  defaultFileName = '导出数据.xlsx',
  sseClient,
  createExport,
  getExport,
  downloadExport,
  triggerBrowserDownload = defaultTriggerBrowserDownload,
  onRequestArchiveExport,
  onOpenTaskCenter,
}: ExportDialogProps) {
  const [scope, setScope] = useState<ExportScope>(defaultScope)
  const [uiState, setUiState] = useState<ExportUiState>({ phase: 'idle' })

  const activeRunIdRef = useRef(0)
  const lastStateVersionRef = useRef(0)
  const syncInFlightRef = useRef(false)
  const syncPendingRef = useRef<{ runId: number; exportId: string } | null>(null)
  const callbacksRef = useRef({
    getExport,
    downloadExport,
    triggerBrowserDownload,
    defaultFileName,
  })

  useEffect(() => {
    callbacksRef.current = {
      getExport,
      downloadExport,
      triggerBrowserDownload,
      defaultFileName,
    }
  }, [defaultFileName, downloadExport, getExport, triggerBrowserDownload])

  const isRunActive = useCallback((runId: number) => activeRunIdRef.current === runId, [])

  const cancelActiveRun = useCallback(() => {
    activeRunIdRef.current += 1
    lastStateVersionRef.current = 0
    syncInFlightRef.current = false
    syncPendingRef.current = null
  }, [])

  useEffect(() => {
    return () => {
      cancelActiveRun()
    }
  }, [cancelActiveRun])

  useEffect(() => {
    if (!isOpen) {
      cancelActiveRun()
    }
  }, [cancelActiveRun, isOpen])

  const performDownload = useCallback(
    async (runId: number, exportId: string, jobFileName: string | null, rowCount: number | null) => {
      setUiState({ phase: 'downloading', exportId })
      try {
        const payload = await callbacksRef.current.downloadExport(exportId)
        if (!isRunActive(runId)) {
          return
        }
        const resolvedFileName = payload.fileName?.trim() || jobFileName?.trim() || callbacksRef.current.defaultFileName
        callbacksRef.current.triggerBrowserDownload(payload.blob, resolvedFileName)
        setUiState({
          phase: 'completed',
          exportId,
          fileName: resolvedFileName,
          rowCount,
        })
      } catch (error) {
        if (!isRunActive(runId)) {
          return
        }
        const resolved = resolveExportActionError(error)
        if (resolved === null) {
          return
        }
        if (resolved.kind === 'not_ready') {
          setUiState({
            phase: 'waiting',
            exportId,
            rowCount,
            progressPercent: null,
            notice: '导出文件尚未生成完成，正在继续等待…',
          })
          return
        }
        setUiState({ phase: 'error', message: resolved.message })
      }
    },
    [isRunActive],
  )

  const syncExportStatus = useCallback(
    async (runId: number, exportId: string) => {
      if (!isRunActive(runId)) {
        return
      }
      if (syncInFlightRef.current) {
        syncPendingRef.current = { runId, exportId }
        return
      }
      syncInFlightRef.current = true
      let nextTarget: { runId: number; exportId: string } | null = { runId, exportId }
      try {
        while (nextTarget !== null) {
          const current = nextTarget
          nextTarget = null
          syncPendingRef.current = null
          const job = await callbacksRef.current.getExport(current.exportId)
          if (!isRunActive(current.runId)) {
            return
          }

          if (job.status === ExportJobStatus.empty) {
            setUiState({ phase: 'empty' })
            return
          }
          if (job.status === ExportJobStatus.failed) {
            setUiState({
              phase: 'error',
              message: job.error_message?.trim() || '导出任务生成失败，请重新发起导出',
            })
            return
          }
          if (job.status === ExportJobStatus.ready) {
            await performDownload(current.runId, current.exportId, job.file_name ?? null, job.row_count ?? null)
            return
          }

          setUiState((prev) =>
            prev.phase === 'waiting' && prev.exportId === current.exportId
              ? {
                  ...prev,
                  rowCount: job.row_count ?? prev.rowCount,
                  notice: undefined,
                }
              : prev,
          )

          const pending = syncPendingRef.current as { runId: number; exportId: string } | null
          if (pending !== null && isRunActive(pending.runId)) {
            nextTarget = pending
          }
        }
      } catch (error) {
        if (!isRunActive(runId)) {
          return
        }
        const resolved = resolveExportActionError(error)
        if (resolved === null) {
          return
        }
        if (resolved.kind === 'not_ready') {
          setUiState((prev) =>
            prev.phase === 'waiting' && prev.exportId === exportId
              ? {
                  ...prev,
                  notice: '导出文件尚未生成完成，正在继续等待…',
                }
              : prev,
          )
          return
        }
        setUiState({ phase: 'error', message: resolved.message })
      } finally {
        syncInFlightRef.current = false
        syncPendingRef.current = null
      }
    },
    [isRunActive, performDownload],
  )

  const waitingExportId = uiState.phase === 'waiting' ? uiState.exportId : null

  useSseEvent(
    'task.updated',
    (event) => {
      if (
        waitingExportId === null ||
        event.data.subject_type !== 'export_job' ||
        event.data.subject_id !== waitingExportId
      ) {
        return
      }
      if (event.data.state_version <= lastStateVersionRef.current) {
        return
      }
      lastStateVersionRef.current = event.data.state_version

      const nextPercent = event.data.progress_percent ?? null
      setUiState((prev) =>
        prev.phase === 'waiting' && prev.exportId === waitingExportId
          ? {
              ...prev,
              progressPercent: nextPercent ?? prev.progressPercent,
              notice: undefined,
            }
          : prev,
      )

      if (event.data.status === TaskStatus.succeeded || event.data.status === TaskStatus.failed) {
        void syncExportStatus(activeRunIdRef.current, waitingExportId)
      }
    },
    { enabled: isOpen && waitingExportId !== null, client: sseClient },
  )

  useSseResync(
    () => {
      if (waitingExportId !== null) {
        void syncExportStatus(activeRunIdRef.current, waitingExportId)
      }
    },
    { enabled: isOpen && waitingExportId !== null, client: sseClient },
  )

  const handleStartExport = async () => {
    cancelActiveRun()
    const runId = activeRunIdRef.current
    setUiState({ phase: 'submitting' })

    try {
      const job = await createExport(scope)
      if (!isRunActive(runId)) {
        return
      }

      if (job.status === ExportJobStatus.empty) {
        setUiState({ phase: 'empty' })
        return
      }

      if (job.status === ExportJobStatus.failed) {
        setUiState({
          phase: 'error',
          message: job.error_message?.trim() || '导出任务生成失败，请重新发起导出',
        })
        return
      }

      if (job.status === ExportJobStatus.ready) {
        await performDownload(runId, job.export_id, job.file_name ?? null, job.row_count ?? null)
        return
      }

      setUiState({
        phase: 'waiting',
        exportId: job.export_id,
        rowCount: job.row_count ?? null,
        progressPercent: null,
      })
    } catch (error) {
      if (!isRunActive(runId)) {
        return
      }
      const resolved = resolveExportActionError(error)
      if (resolved === null) {
        return
      }
      if (resolved.kind === 'fatal') {
        setUiState({ phase: 'error', message: resolved.message, rowLimitExceeded: resolved.rowLimitExceeded })
      }
    }
  }

  const handleClose = () => {
    cancelActiveRun()
    setScope(defaultScope)
    setUiState({ phase: 'idle' })
    onClose()
  }

  const isBusy = uiState.phase === 'submitting' || uiState.phase === 'waiting' || uiState.phase === 'downloading'

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) {
          handleClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[480px] flex-col overflow-hidden rounded-lg">
          <Modal.CloseTrigger />
          <Modal.Header className="shrink-0">
            <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
              <FileSpreadsheet className="size-5" aria-hidden="true" />
            </Modal.Icon>
            <Modal.Heading>{title}</Modal.Heading>
          </Modal.Header>

          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain">
            <p className="text-xs leading-5 text-muted">
              正式导出文件由服务端统一按您当前的部门域权限与敏感字段策略生成，并自动嵌入导出水印。
            </p>

            <ProRadioGroup
              label="导出范围"
              value={scope}
              disabled={isBusy}
              options={[
                {
                  value: ExportScope.current_page,
                  label: '当前页',
                  description: '仅导出当前分页中同时具备查看与导出权限的记录',
                },
                {
                  value: ExportScope.all_filtered,
                  label: '当前筛选全部',
                  description: '导出当前筛选条件下全部同时具备查看与导出权限的记录',
                },
              ]}
              onChange={(val) => {
                if (val === ExportScope.current_page || val === ExportScope.all_filtered) {
                  setScope(val)
                  if (uiState.phase !== 'idle') {
                    setUiState({ phase: 'idle' })
                  }
                }
              }}
            />

            {uiState.phase === 'waiting' || uiState.phase === 'downloading' ? (
              <div
                role="status"
                aria-live="polite"
                className="flex flex-col gap-2.5 rounded-lg border border-separator bg-surface-secondary px-3.5 py-3"
              >
                <div className="flex items-center gap-3">
                  <Spinner size="sm" color="accent" />
                  <div className="flex min-w-0 flex-1 flex-col gap-0.5 text-xs">
                    <span className="font-medium text-foreground">
                      {uiState.phase === 'downloading'
                        ? '正在校验并下载导出文件…'
                        : '正在后台生成导出文件，进度将实时推送…'}
                    </span>
                    {uiState.phase === 'waiting' && uiState.rowCount !== null ? (
                      <span className="text-muted tabular-nums">预计导出 {formatNumber(uiState.rowCount)} 条记录</span>
                    ) : null}
                    {uiState.phase === 'waiting' && uiState.notice ? (
                      <span className="text-muted">{uiState.notice}</span>
                    ) : null}
                  </div>
                </div>

                {uiState.phase === 'waiting' && uiState.progressPercent !== null ? (
                  <ProgressBar
                    aria-label="导出生成进度"
                    valueLabel={`已完成 ${String(uiState.progressPercent)}%`}
                    color="accent"
                    size="sm"
                    value={uiState.progressPercent}
                  >
                    <div className="flex items-center justify-between text-xs">
                      <Label className="text-xs text-muted">实时进度</Label>
                      <span className="font-medium text-foreground tabular-nums">{uiState.progressPercent}%</span>
                    </div>
                    <ProgressBar.Track>
                      <ProgressBar.Fill />
                    </ProgressBar.Track>
                  </ProgressBar>
                ) : null}

                {uiState.phase === 'waiting' && onOpenTaskCenter ? (
                  <div className="flex flex-wrap items-center justify-between gap-2 border-t border-separator pt-2 text-xs">
                    <span className="text-muted">异步导出任务已进入任务中心，可前往查看进度并下载。</span>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      onPress={() => {
                        handleClose()
                        onOpenTaskCenter()
                      }}
                    >
                      前往任务中心
                    </Button>
                  </div>
                ) : null}
              </div>
            ) : null}

            {uiState.phase === 'empty' ? (
              <Alert status="warning" role="status">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>无可导出数据</Alert.Title>
                  <Alert.Description>当前筛选范围与可导出部门域下没有符合条件的记录。</Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}

            {uiState.phase === 'completed' ? (
              <Alert status="success" role="status">
                <CheckCircle2 className="size-4 shrink-0 text-success-soft-foreground" aria-hidden="true" />
                <Alert.Content>
                  <Alert.Title>导出成功，已开始下载</Alert.Title>
                  <Alert.Description className="tabular-nums">
                    文件：{uiState.fileName}
                    {uiState.rowCount !== null ? `（共 ${formatNumber(uiState.rowCount)} 条）` : ''}
                  </Alert.Description>
                </Alert.Content>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onPress={() => {
                    const completedState = uiState
                    void performDownload(
                      activeRunIdRef.current,
                      completedState.exportId,
                      completedState.fileName,
                      completedState.rowCount,
                    )
                  }}
                >
                  再次下载
                </Button>
              </Alert>
            ) : null}

            {uiState.phase === 'error' ? (
              <Alert status="danger" role="alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>{uiState.message}</Alert.Title>
                </Alert.Content>
                {uiState.rowLimitExceeded && onRequestArchiveExport ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    data-testid="request-archive-export-btn"
                    onPress={() => {
                      handleClose()
                      onRequestArchiveExport()
                    }}
                  >
                    申请全量导出
                  </Button>
                ) : null}
              </Alert>
            ) : null}
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button type="button" size="sm" variant="outline" onPress={handleClose}>
              {uiState.phase === 'completed' ? '完成' : '取消'}
            </Button>
            <Button
              type="button"
              size="sm"
              variant="primary"
              isDisabled={isBusy}
              isPending={uiState.phase === 'submitting'}
              onPress={() => {
                void handleStartExport()
              }}
            >
              <Download className="size-3.5" aria-hidden="true" />
              {uiState.phase === 'error' || uiState.phase === 'completed' ? '重新生成导出' : '确认导出'}
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
