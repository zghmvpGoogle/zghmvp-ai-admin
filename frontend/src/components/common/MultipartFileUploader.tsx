import { Alert, Button, Label, Meter } from '@heroui/react'
import { CheckCircle2, FileUp, Pause, Play, RotateCcw, Trash2, UploadCloud } from 'lucide-react'
import { useEffect, useId, useMemo, useRef, useState } from 'react'
import { FileTrigger } from 'react-aria-components'

import {
  ErrorCode,
  MultipartUploadCategory,
  MultipartUploadStatus,
  type CompleteMultipartUploadResponse,
} from '@/api/generated/model'
import {
  abortMultipartUpload,
  completeMultipartUpload,
  getMultipartUploadSession,
  initMultipartUpload,
  uploadMultipartPart,
} from '@/api/generated/react-query/files/files'
import { FormField } from '@/components/common/FormField'
import { ProChip } from '@/components/common/ProChip'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { ApiError } from '@/lib/api-client'
import { formatBytes, formatNumber, formatPercent } from '@/lib/format'

export const DEFAULT_MULTIPART_PART_SIZE_BYTES = 5 * 1024 * 1024
export const MIN_MULTIPART_PART_SIZE_BYTES = 64 * 1024
export const MAX_MULTIPART_PART_SIZE_BYTES = 50 * 1024 * 1024

const MULTIPART_CATEGORY_OPTIONS: readonly ProSelectOption[] = [
  { value: MultipartUploadCategory.staged_upload, label: '暂存上传' },
  { value: MultipartUploadCategory.business_attachment, label: '业务附件' },
  { value: MultipartUploadCategory.announcement_asset, label: '公告附件' },
]

const PART_SIZE_OPTIONS: readonly ProSelectOption[] = [
  { value: String(5 * 1024 * 1024), label: '5 MB（标准推荐）' },
  { value: String(1 * 1024 * 1024), label: '1 MB（中等分片）' },
  { value: String(64 * 1024), label: '64 KB（小分片续传）' },
]

export type MultipartUploadPhase = 'idle' | 'uploading' | 'paused' | 'completing' | 'completed' | 'error'

export interface MultipartFileUploaderProps {
  /** 固定目标文件类别；未传入时展示类别选择器 */
  category?: MultipartUploadCategory
  /** 未锁定 category 时的默认类别 */
  defaultCategory?: MultipartUploadCategory
  /** 默认分片大小（字节），自动限制在 64 KB ～ 50 MB 区间 */
  partSizeBytes?: number
  /** 是否展示分片大小选择器（默认 true） */
  showPartSizeSelector?: boolean
  /** 文件选择器允许的 MIME/扩展名列表 */
  acceptedFileTypes?: readonly string[]
  /** 上传合并完成后的回调 */
  onCompleted?: (result: CompleteMultipartUploadResponse) => void
  /** 主动取消上传会话后的回调 */
  onAborted?: (sessionId: string) => void
}

function clampPartSize(size: number): number {
  if (!Number.isFinite(size)) {
    return DEFAULT_MULTIPART_PART_SIZE_BYTES
  }
  return Math.max(MIN_MULTIPART_PART_SIZE_BYTES, Math.min(MAX_MULTIPART_PART_SIZE_BYTES, Math.floor(size)))
}

function resolveMultipartError(error: unknown, fallback: string): string {
  if (!(error instanceof ApiError)) {
    return fallback
  }
  switch (error.code) {
    case ErrorCode.PLAN_LIMIT_EXCEEDED:
      return '租户存储配额不足，无法预占该文件所需空间，请清理历史文件或升级套餐'
    case ErrorCode.MULTIPART_UPLOAD_STATE_CONFLICT:
      return '上传会话已过期、已完成或已取消，请重新选择文件发起上传'
    case ErrorCode.PERMISSION_DENIED:
      return '当前账号无权执行分片上传（需要文件上传权限且不支持服务账号）'
    case ErrorCode.VALIDATION_FAILED:
      return '文件校验未通过（可能超出大小上限、扩展名不在白名单或真实内容与扩展名不匹配），请检查后重试'
    case ErrorCode.TENANT_MAINTENANCE:
      return '当前租户处于维护模式，暂不支持文件上传'
    default:
      return fallback
  }
}

function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === 'AbortError'
}

export function MultipartFileUploader({
  category: fixedCategory,
  defaultCategory = MultipartUploadCategory.staged_upload,
  partSizeBytes = DEFAULT_MULTIPART_PART_SIZE_BYTES,
  showPartSizeSelector = true,
  acceptedFileTypes,
  onCompleted,
  onAborted,
}: MultipartFileUploaderProps) {
  const categorySelectId = useId()
  const partSizeSelectId = useId()

  const abortControllerRef = useRef<AbortController | null>(null)
  const pauseRequestedRef = useRef(false)
  const operationRef = useRef(0)
  const unmountedRef = useRef(false)

  const [selectedCategory, setSelectedCategory] = useState<MultipartUploadCategory>(fixedCategory ?? defaultCategory)
  const [selectedPartSize, setSelectedPartSize] = useState<number>(() => clampPartSize(partSizeBytes))
  const [file, setFile] = useState<File | null>(null)
  const [phase, setPhase] = useState<MultipartUploadPhase>('idle')
  const [sessionId, setSessionId] = useState<string | null>(null)
  const [totalParts, setTotalParts] = useState(0)
  const [activePartSize, setActivePartSize] = useState<number>(() => clampPartSize(partSizeBytes))
  const [uploadedPartNumbers, setUploadedPartNumbers] = useState<number[]>([])
  const [uploadedBytes, setUploadedBytes] = useState(0)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [completedResult, setCompletedResult] = useState<CompleteMultipartUploadResponse | null>(null)
  const [isAborting, setIsAborting] = useState(false)

  useEffect(() => {
    unmountedRef.current = false
    return () => {
      unmountedRef.current = true
      pauseRequestedRef.current = true
      abortControllerRef.current?.abort()
    }
  }, [])

  const effectiveCategory = fixedCategory ?? selectedCategory
  const estimatedParts = useMemo(() => {
    if (!file || file.size <= 0) {
      return 0
    }
    const size = sessionId ? activePartSize : selectedPartSize
    return Math.ceil(file.size / size)
  }, [activePartSize, file, selectedPartSize, sessionId])

  const displayTotalParts = totalParts > 0 ? totalParts : estimatedParts
  const progressRatio = useMemo(() => {
    if (phase === 'completed') {
      return 1
    }
    if (!file || file.size <= 0) {
      return 0
    }
    return Math.min(1, uploadedBytes / file.size)
  }, [file, phase, uploadedBytes])
  const progressPercent = Math.round(progressRatio * 100)

  const canChangeFile = phase === 'idle' || phase === 'completed' || (phase === 'error' && sessionId === null)
  const isBusy = phase === 'uploading' || phase === 'completing' || isAborting

  const handleFileSelect = (fileList: FileList | null) => {
    const nextFile = fileList?.[0] ?? null
    if (!nextFile) {
      return
    }
    operationRef.current += 1
    setFile(nextFile)
    setPhase('idle')
    setSessionId(null)
    setTotalParts(0)
    setUploadedPartNumbers([])
    setUploadedBytes(0)
    setErrorMessage(null)
    setCompletedResult(null)
    if (nextFile.size <= 0) {
      setErrorMessage('不能上传空文件，请选择有效文件')
    }
  }

  const beginOperation = () => {
    pauseRequestedRef.current = false
    return ++operationRef.current
  }

  const runPartUploadLoop = async (
    operation: number,
    targetFile: File,
    activeSid: string,
    chunkSize: number,
    expectedParts: number,
    initialUploaded: ReadonlyMap<number, number>,
  ) => {
    const isPauseRequested = () => pauseRequestedRef.current
    const isCancelRequested = () => operationRef.current !== operation
    const isUnmounted = () => unmountedRef.current

    const uploadedMap = new Map<number, number>(initialUploaded)
    const syncProgress = () => {
      if (isUnmounted() || isCancelRequested()) {
        return
      }
      const sortedParts = [...uploadedMap.keys()].sort((a, b) => a - b)
      let totalBytesUploaded = 0
      for (const sz of uploadedMap.values()) {
        totalBytesUploaded += sz
      }
      setUploadedPartNumbers(sortedParts)
      setUploadedBytes(Math.min(targetFile.size, totalBytesUploaded))
    }

    syncProgress()
    setPhase('uploading')
    setErrorMessage(null)

    for (let partNumber = 1; partNumber <= expectedParts; partNumber += 1) {
      if (uploadedMap.has(partNumber)) {
        continue
      }
      if (isPauseRequested() || isCancelRequested() || isUnmounted()) {
        if (!isCancelRequested() && !isUnmounted()) {
          setPhase('paused')
        }
        return
      }

      const start = (partNumber - 1) * chunkSize
      const end = Math.min(targetFile.size, start + chunkSize)
      const blob = targetFile.slice(start, end)
      const controller = new AbortController()
      abortControllerRef.current = controller

      try {
        const res = await uploadMultipartPart(activeSid, partNumber, blob, { signal: controller.signal })
        if (res.status === 200) {
          uploadedMap.set(partNumber, res.data.size_bytes)
          syncProgress()
        }
      } catch (error) {
        if (isCancelRequested() || isUnmounted()) {
          return
        }
        if (isPauseRequested() || isAbortError(error)) {
          setPhase('paused')
          return
        }
        setPhase('error')
        setErrorMessage(resolveMultipartError(error, `上传第 ${String(partNumber)} 个分片失败，可点击继续续传重试`))
        return
      } finally {
        if (abortControllerRef.current === controller) {
          abortControllerRef.current = null
        }
      }

      if (isPauseRequested() || isCancelRequested() || isUnmounted()) {
        if (!isCancelRequested() && !isUnmounted()) {
          setPhase('paused')
        }
        return
      }
    }

    if (isPauseRequested() || isCancelRequested() || isUnmounted()) {
      if (!isCancelRequested() && !isUnmounted()) {
        setPhase('paused')
      }
      return
    }

    setPhase('completing')
    try {
      const completeRes = await completeMultipartUpload(activeSid)
      if (completeRes.status === 200 && !isUnmounted()) {
        setCompletedResult(completeRes.data)
        setUploadedBytes(targetFile.size)
        setPhase('completed')
        onCompleted?.(completeRes.data)
      }
    } catch (error) {
      if (!isUnmounted()) {
        setPhase('error')
        setErrorMessage(resolveMultipartError(error, '合并分片失败，请核对文件内容后重试'))
      }
    }
  }

  const handleStartUpload = async () => {
    if (!file || file.size <= 0) {
      setErrorMessage('请先选择非空文件')
      return
    }

    setErrorMessage(null)
    setCompletedResult(null)
    setPhase('uploading')

    const operation = beginOperation()
    const chunkSize = clampPartSize(selectedPartSize)
    try {
      const initRes = await initMultipartUpload({
        category: effectiveCategory,
        original_name: file.name,
        declared_mime_type: file.type || null,
        total_size_bytes: file.size,
        part_size_bytes: chunkSize,
      })
      // 取消时编号可能尚未返回，收到后只回收这次预占，不覆盖新上传的状态。
      if (unmountedRef.current || operation !== operationRef.current) {
        if (initRes.status === 201) {
          const sid = initRes.data.session_id
          try {
            await abortMultipartUpload(sid)
            if (!unmountedRef.current) onAborted?.(sid)
          } catch (error) {
            if (!unmountedRef.current && operationRef.current === operation + 1) {
              setErrorMessage(resolveMultipartError(error, '取消上传会话失败，请稍后重试'))
            }
          }
        }
        return
      }
      if (initRes.status !== 201) {
        setPhase('error')
        setErrorMessage('创建分片上传会话失败，请重试')
        return
      }
      const nextSid = initRes.data.session_id
      const nextTotalParts = initRes.data.total_parts
      const nextPartSize = initRes.data.part_size_bytes
      setSessionId(nextSid)
      setTotalParts(nextTotalParts)
      setActivePartSize(nextPartSize)
      setUploadedPartNumbers([])
      setUploadedBytes(0)

      if (pauseRequestedRef.current) return
      await runPartUploadLoop(operation, file, nextSid, nextPartSize, nextTotalParts, new Map())
    } catch (error) {
      if (!unmountedRef.current && operation === operationRef.current) {
        setPhase('error')
        setErrorMessage(resolveMultipartError(error, '初始化分片上传会话失败，请稍后重试'))
      }
    }
  }

  const handlePause = () => {
    pauseRequestedRef.current = true
    abortControllerRef.current?.abort()
    setPhase('paused')
  }

  const handleResume = async () => {
    if (!file || !sessionId) {
      return
    }
    const operation = beginOperation()
    setErrorMessage(null)
    setPhase('uploading')

    try {
      const sessionRes = await getMultipartUploadSession(sessionId)
      if (unmountedRef.current || operation !== operationRef.current || pauseRequestedRef.current) return
      if (sessionRes.status !== 200) {
        setPhase('error')
        setErrorMessage('查询分片上传进度失败，请重试')
        return
      }
      const sessionData = sessionRes.data
      if (sessionData.status !== MultipartUploadStatus.initiated) {
        setPhase('error')
        setErrorMessage('该上传会话已失效或已结束，请重新选择文件上传')
        return
      }

      const uploadedMap = new Map<number, number>()
      for (const part of sessionData.uploaded_parts) {
        uploadedMap.set(part.part_number, part.size_bytes)
      }
      setTotalParts(sessionData.total_parts)
      setActivePartSize(sessionData.part_size_bytes)

      await runPartUploadLoop(
        operation,
        file,
        sessionId,
        sessionData.part_size_bytes,
        sessionData.total_parts,
        uploadedMap,
      )
    } catch (error) {
      if (!unmountedRef.current && operation === operationRef.current) {
        setPhase('error')
        setErrorMessage(resolveMultipartError(error, '恢复断点续传失败，请检查网络后重试'))
      }
    }
  }

  const handleAbort = async () => {
    operationRef.current += 1
    pauseRequestedRef.current = true
    abortControllerRef.current?.abort()

    const sidToAbort = sessionId
    if (!sidToAbort) {
      setFile(null)
      setPhase('idle')
      setUploadedPartNumbers([])
      setUploadedBytes(0)
      setTotalParts(0)
      setErrorMessage(null)
      return
    }

    setIsAborting(true)
    try {
      await abortMultipartUpload(sidToAbort)
      onAborted?.(sidToAbort)
    } catch (error) {
      if (!unmountedRef.current) {
        setErrorMessage(resolveMultipartError(error, '取消上传会话失败，请稍后重试'))
      }
    } finally {
      if (!unmountedRef.current) {
        setIsAborting(false)
        setSessionId(null)
        setPhase('idle')
        setUploadedPartNumbers([])
        setUploadedBytes(0)
        setTotalParts(0)
        setCompletedResult(null)
      }
    }
  }

  const handleResetAfterComplete = () => {
    setFile(null)
    setSessionId(null)
    setPhase('idle')
    setTotalParts(0)
    setUploadedPartNumbers([])
    setUploadedBytes(0)
    setErrorMessage(null)
    setCompletedResult(null)
  }

  const partSizeOptions = useMemo<readonly ProSelectOption[]>(() => {
    const clamped = String(clampPartSize(partSizeBytes))
    if (PART_SIZE_OPTIONS.some((opt) => opt.value === clamped)) {
      return PART_SIZE_OPTIONS
    }
    return [{ value: clamped, label: `${formatBytes(clampPartSize(partSizeBytes))}（自定义）` }, ...PART_SIZE_OPTIONS]
  }, [partSizeBytes])

  return (
    <div className="flex flex-col gap-4" data-testid="multipart-file-uploader">
      {!fixedCategory || showPartSizeSelector ? (
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          {!fixedCategory ? (
            <FormField htmlFor={categorySelectId} label="目标文件类别">
              <ProSelect
                id={categorySelectId}
                aria-label="目标文件类别"
                size="sm"
                value={selectedCategory}
                disabled={sessionId !== null || isBusy}
                options={MULTIPART_CATEGORY_OPTIONS}
                onChange={(next) => {
                  if (
                    next === MultipartUploadCategory.staged_upload ||
                    next === MultipartUploadCategory.business_attachment ||
                    next === MultipartUploadCategory.announcement_asset
                  ) {
                    setSelectedCategory(next)
                  }
                }}
              />
            </FormField>
          ) : null}

          {showPartSizeSelector ? (
            <FormField htmlFor={partSizeSelectId} label="分片大小">
              <ProSelect
                id={partSizeSelectId}
                aria-label="分片大小"
                size="sm"
                value={String(selectedPartSize)}
                disabled={sessionId !== null || isBusy}
                options={partSizeOptions}
                onChange={(next) => {
                  const parsed = Number.parseInt(next, 10)
                  if (Number.isFinite(parsed)) {
                    setSelectedPartSize(clampPartSize(parsed))
                  }
                }}
              />
            </FormField>
          ) : null}
        </div>
      ) : null}

      <div className="flex flex-col gap-3 rounded-lg border border-dashed border-border bg-surface-secondary p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex min-w-0 items-center gap-3">
            <span
              aria-hidden="true"
              className="flex size-9 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
            >
              <UploadCloud className="size-5" />
            </span>
            <div className="min-w-0">
              {file ? (
                <>
                  <p className="truncate text-sm font-medium text-foreground" title={file.name}>
                    {file.name}
                  </p>
                  <p className="text-xs text-muted tabular-nums">
                    大小 {formatBytes(file.size)} · 共 {formatNumber(displayTotalParts)} 个分片
                    {sessionId ? ` · 单片 ${formatBytes(activePartSize)}` : ` · 单片 ${formatBytes(selectedPartSize)}`}
                  </p>
                </>
              ) : (
                <>
                  <p className="text-sm font-medium text-foreground">选择待上传的大文件</p>
                  <p className="text-xs text-muted">支持分片上传、暂停后自动查询已传分片并断点续传、取消立即释放配额</p>
                </>
              )}
            </div>
          </div>

          <FileTrigger
            acceptedFileTypes={acceptedFileTypes ? [...acceptedFileTypes] : undefined}
            onSelect={handleFileSelect}
          >
            <Button type="button" size="sm" variant="outline" isDisabled={!canChangeFile}>
              <FileUp className="size-3.5" aria-hidden="true" />
              {file ? '重新选择' : '选择文件'}
            </Button>
          </FileTrigger>
        </div>

        {file && file.size > 0 && phase !== 'idle' ? (
          <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface p-3">
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <div className="flex items-center gap-2">
                {phase === 'uploading' ? <ProChip tone="accent">分片上传中</ProChip> : null}
                {phase === 'paused' ? <ProChip tone="warning">已暂停，可断点续传</ProChip> : null}
                {phase === 'completing' ? <ProChip tone="accent">正在校验并合并分片</ProChip> : null}
                {phase === 'completed' ? <ProChip tone="success">上传并校验完成</ProChip> : null}
                {phase === 'error' ? <ProChip tone="danger">上传中断</ProChip> : null}
                <span className="text-muted tabular-nums" data-testid="multipart-parts-progress">
                  已完成 {formatNumber(uploadedPartNumbers.length)} / {formatNumber(displayTotalParts)} 分片
                </span>
              </div>
              <span className="font-medium text-foreground tabular-nums">
                {formatBytes(uploadedBytes)} / {formatBytes(file.size)}
              </span>
            </div>

            <Meter
              aria-label="分片上传进度"
              color={
                phase === 'completed'
                  ? 'success'
                  : phase === 'error'
                    ? 'danger'
                    : phase === 'paused'
                      ? 'warning'
                      : 'accent'
              }
              size="sm"
              value={progressPercent}
              valueLabel={formatPercent(progressRatio)}
              className="w-full"
            >
              <div className="flex items-center justify-between text-xs">
                <Label className="text-xs text-muted">整体进度</Label>
                <Meter.Output className="font-medium text-foreground tabular-nums" />
              </div>
              <Meter.Track className="rounded-xs">
                <Meter.Fill className="rounded-xs" />
              </Meter.Track>
            </Meter>
          </div>
        ) : null}
      </div>

      {errorMessage ? (
        <div role="alert">
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>{errorMessage}</Alert.Description>
            </Alert.Content>
          </Alert>
        </div>
      ) : null}

      {completedResult ? (
        <div role="status" data-testid="multipart-complete-summary">
          <Alert status="success">
            <Alert.Indicator>
              <CheckCircle2 className="size-4" aria-hidden="true" />
            </Alert.Indicator>
            <Alert.Content>
              <Alert.Title>文件「{completedResult.original_name}」已落盘</Alert.Title>
              <Alert.Description className="text-xs tabular-nums">
                大小 {formatBytes(completedResult.size_bytes)} · 类型 {completedResult.mime_type} · SHA-256 前缀{' '}
                <span className="font-mono">{completedResult.sha256.slice(0, 12)}</span>
              </Alert.Description>
            </Alert.Content>
          </Alert>
        </div>
      ) : null}

      <div className="flex flex-wrap items-center justify-end gap-2">
        {phase === 'idle' ? (
          <Button
            type="button"
            size="sm"
            variant="primary"
            isDisabled={!file || file.size <= 0}
            onPress={() => {
              void handleStartUpload()
            }}
          >
            <Play className="size-3.5" aria-hidden="true" />
            开始上传
          </Button>
        ) : null}

        {phase === 'uploading' ? (
          <>
            <Button type="button" size="sm" variant="outline" onPress={handlePause}>
              <Pause className="size-3.5" aria-hidden="true" />
              暂停上传
            </Button>
            <Button
              type="button"
              size="sm"
              variant="danger"
              isPending={isAborting}
              onPress={() => {
                void handleAbort()
              }}
            >
              <Trash2 className="size-3.5" aria-hidden="true" />
              取消上传
            </Button>
          </>
        ) : null}

        {phase === 'paused' || (phase === 'error' && sessionId !== null) ? (
          <>
            <Button
              type="button"
              size="sm"
              variant="primary"
              isDisabled={isAborting || !sessionId}
              onPress={() => {
                void handleResume()
              }}
            >
              <Play className="size-3.5" aria-hidden="true" />
              继续续传
            </Button>
            <Button
              type="button"
              size="sm"
              variant="danger"
              isPending={isAborting}
              onPress={() => {
                void handleAbort()
              }}
            >
              <Trash2 className="size-3.5" aria-hidden="true" />
              取消并释放配额
            </Button>
          </>
        ) : null}

        {phase === 'error' && sessionId === null && file && file.size > 0 ? (
          <Button
            type="button"
            size="sm"
            variant="primary"
            onPress={() => {
              void handleStartUpload()
            }}
          >
            <RotateCcw className="size-3.5" aria-hidden="true" />
            重试上传
          </Button>
        ) : null}

        {phase === 'completed' ? (
          <Button type="button" size="sm" variant="outline" onPress={handleResetAfterComplete}>
            <RotateCcw className="size-3.5" aria-hidden="true" />
            继续上传其他文件
          </Button>
        ) : null}
      </div>
    </div>
  )
}
