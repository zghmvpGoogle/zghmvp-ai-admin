import { Alert, Button, Card, Label, Meter } from '@heroui/react'
import { CheckCircle2, FileText, RefreshCw, RotateCcw, Sparkles, Upload } from 'lucide-react'
import { useState } from 'react'

import {
  AssessmentFormulaVersionStatus,
  MultipartUploadCategory,
  TaskStatus,
  type AssessmentFormulaVersionItem,
  type CompleteMultipartUploadResponse,
  type TaskItem,
} from '@/api/generated/model'
import { MultipartFileUploader } from '@/components/common/MultipartFileUploader'
import { ProChip, ProStatusDot } from '@/components/common/ProChip'
import { FORMULA_DOCUMENT_ACCEPTED_TYPES } from '@/features/assessments/constants'
import { formatDateTime, formatNumber, formatPercent } from '@/lib/format'

export interface AssessmentDocumentExtractPanelProps {
  version: AssessmentFormulaVersionItem
  canEdit: boolean
  isExtracting: boolean
  isTriggering: boolean
  matchingTask: TaskItem | null
  onTriggerExtraction: (options: { sourceFileId?: string | null }) => Promise<void>
  onRefreshStatus: () => void
}

function resolveTaskStatusTone(status: TaskStatus): 'accent' | 'success' | 'danger' | 'muted' {
  switch (status) {
    case TaskStatus.running:
    case TaskStatus.queued:
      return 'accent'
    case TaskStatus.succeeded:
      return 'success'
    case TaskStatus.failed:
      return 'danger'
  }
}

function resolveTaskStatusLabel(status: TaskStatus): string {
  switch (status) {
    case TaskStatus.queued:
      return '已排队'
    case TaskStatus.running:
      return '执行中'
    case TaskStatus.succeeded:
      return '已完成'
    case TaskStatus.failed:
      return '执行失败'
  }
}

export function AssessmentDocumentExtractPanel({
  version,
  canEdit,
  isExtracting,
  isTriggering,
  matchingTask,
  onTriggerExtraction,
  onRefreshStatus,
}: AssessmentDocumentExtractPanelProps) {
  const hasFormula = version.formula_definition !== null && version.formula_definition !== undefined
  const hasError = Boolean(version.extraction_error) || matchingTask?.status === TaskStatus.failed
  const [uploaderExpanded, setUploaderExpanded] = useState<boolean>(!hasFormula)
  const [stagedFile, setStagedFile] = useState<CompleteMultipartUploadResponse | null>(null)

  const showUploader = canEdit && !isExtracting && (uploaderExpanded || !hasFormula)
  const effectiveSourceFileId = stagedFile?.file_id ?? version.source_file_id ?? null
  const failureReason =
    version.extraction_error?.trim() ||
    (matchingTask?.status === TaskStatus.failed ? matchingTask.error_message?.trim() : null) ||
    null

  const progressDone = matchingTask?.progress.done ?? 0
  const progressTotal = matchingTask?.progress.total ?? 3
  const progressPercent =
    matchingTask?.progress.percent ??
    (progressTotal > 0 ? Math.min(100, Math.round((progressDone / progressTotal) * 100)) : 10)
  const stageLabel =
    matchingTask?.stage_label?.trim() ||
    (matchingTask?.status === TaskStatus.running
      ? '正在经 AI 网关脱敏并提取结构化考核公式'
      : '已排队，等待解析考核方案文档')

  const handleRunExtract = async (useStaged: boolean) => {
    await onTriggerExtraction({
      sourceFileId: useStaged ? (stagedFile?.file_id ?? null) : null,
    })
    setStagedFile(null)
    setUploaderExpanded(false)
  }

  return (
    <Card className="rounded-lg border border-separator bg-surface p-0" data-testid="formula-extract-panel">
      <Card.Header className="flex flex-row flex-wrap items-center justify-between gap-2 border-b border-separator px-4 py-3">
        <div className="flex flex-wrap items-center gap-2">
          <FileText className="size-4 text-accent" aria-hidden="true" />
          <Card.Title className="text-sm font-semibold text-foreground">方案文档与 AI 公式提取</Card.Title>
          {version.source_file_id ? (
            <ProChip tone="accent">已绑定文档</ProChip>
          ) : (
            <ProChip tone="default">未绑定文档</ProChip>
          )}
          {hasFormula ? <ProChip tone="success">已生成结构化公式</ProChip> : null}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {isExtracting ? (
            <Button type="button" size="sm" variant="outline" onPress={onRefreshStatus}>
              <RefreshCw className="size-3.5" aria-hidden="true" />
              刷新进度
            </Button>
          ) : null}

          {canEdit && !isExtracting && hasFormula ? (
            <Button
              type="button"
              size="sm"
              variant="outline"
              onPress={() => {
                setUploaderExpanded((prev) => !prev)
              }}
            >
              <Upload className="size-3.5" aria-hidden="true" />
              {uploaderExpanded ? '收起上传区' : '重新上传 / 重新提取'}
            </Button>
          ) : null}
        </div>
      </Card.Header>

      <Card.Content className="flex flex-col gap-3 p-4">
        {isExtracting ? (
          <div
            role="status"
            data-testid="formula-extraction-progress"
            className="flex flex-col gap-3 rounded-lg border border-accent-border bg-accent-soft p-4"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <ProStatusDot
                  tone={matchingTask ? resolveTaskStatusTone(matchingTask.status) : 'accent'}
                  label={
                    matchingTask ? `AI 提取任务：${resolveTaskStatusLabel(matchingTask.status)}` : 'AI 提取任务：执行中'
                  }
                />
                {matchingTask ? (
                  <ProChip tone="accent" className="font-mono tabular-nums">
                    第 {formatNumber(progressDone)} / {formatNumber(progressTotal)} 阶段
                  </ProChip>
                ) : null}
              </div>
              {matchingTask?.started_at ? (
                <span className="text-xs text-muted tabular-nums">
                  开始于 {formatDateTime(matchingTask.started_at)}
                </span>
              ) : null}
            </div>

            <p className="text-sm font-medium text-foreground">{stageLabel}</p>

            <Meter
              aria-label="AI 公式提取进度"
              color="accent"
              size="sm"
              value={progressPercent}
              valueLabel={formatPercent(progressPercent / 100)}
              className="w-full"
            >
              <div className="flex items-center justify-between text-xs">
                <Label className="text-xs text-muted">任务中心实时进度（SSE 自动同步）</Label>
                <Meter.Output className="font-medium text-foreground tabular-nums" />
              </div>
              <Meter.Track className="rounded-xs">
                <Meter.Fill className="rounded-xs" />
              </Meter.Track>
            </Meter>
          </div>
        ) : null}

        {!isExtracting && hasError && failureReason ? (
          <div role="alert" data-testid="formula-extraction-error">
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content className="min-w-0 flex-1">
                <Alert.Title>AI 提取失败</Alert.Title>
                <Alert.Description className="mt-1 text-xs leading-relaxed break-words">
                  {failureReason}
                </Alert.Description>
              </Alert.Content>
              {canEdit && version.source_file_id ? (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  isPending={isTriggering}
                  onPress={() => {
                    void handleRunExtract(false)
                  }}
                >
                  <RotateCcw className="size-3.5" aria-hidden="true" />
                  重新提取
                </Button>
              ) : null}
            </Alert>
          </div>
        ) : null}

        {!isExtracting &&
        !hasError &&
        hasFormula &&
        !uploaderExpanded &&
        matchingTask?.status === TaskStatus.succeeded ? (
          <div
            role="status"
            className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-success-border bg-success-soft px-3 py-2 text-xs text-success-soft-foreground"
          >
            <span className="inline-flex items-center gap-1.5 font-medium">
              <CheckCircle2 className="size-3.5 shrink-0" aria-hidden="true" />
              {matchingTask.stage_label || '最近一次 AI 公式提取已完成，请在下方对照原文逐条确认'}
            </span>
            {matchingTask.finished_at ? (
              <span className="tabular-nums">完成于 {formatDateTime(matchingTask.finished_at)}</span>
            ) : null}
          </div>
        ) : null}

        {!canEdit && !hasFormula && !isExtracting ? (
          <p className="text-xs leading-relaxed text-muted">
            {version.status === AssessmentFormulaVersionStatus.published ||
            version.status === AssessmentFormulaVersionStatus.superseded
              ? '该公式版本已锁定，仅支持只读查阅。'
              : '当前版本尚未生成结构化公式定义，且当前账号无权上传文档或触发 AI 提取。'}
          </p>
        ) : null}

        {showUploader ? (
          <div className="flex flex-col gap-3 rounded-lg border border-separator bg-surface-secondary p-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <p className="text-xs font-medium text-foreground">
                  {hasFormula ? '上传新版方案文档并重新提取' : '第 1 步：上传考核方案文档（分片续传）'}
                </p>
                <p className="mt-0.5 text-xs text-muted">
                  支持 .txt / .md / .csv / .xlsx / .docx，单文件上限 10 MB。
                  {hasFormula ? ' 重新提取将覆盖当前草稿定义并重置全部逐条确认状态。' : ''}
                </p>
              </div>
              {version.source_file_id && !stagedFile ? (
                <ProChip tone="default" className="font-mono">
                  当前文档 {version.source_file_id.slice(0, 8)}…
                </ProChip>
              ) : null}
            </div>

            <MultipartFileUploader
              category={MultipartUploadCategory.staged_upload}
              showPartSizeSelector={false}
              acceptedFileTypes={FORMULA_DOCUMENT_ACCEPTED_TYPES}
              onCompleted={(result) => {
                setStagedFile(result)
              }}
              onAborted={() => {
                setStagedFile(null)
              }}
            />

            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-separator pt-3">
              <span className="text-xs text-muted">
                {stagedFile
                  ? `已就绪新文档「${stagedFile.original_name}」，可立即触发 AI 结构化提取`
                  : version.source_file_id
                    ? '可直接基于已绑定文档重新触发提取，或先在上方上传新文档替换'
                    : '请先完成上方考核方案文档上传，上传落盘后即可触发 AI 提取'}
              </span>

              <div className="flex flex-wrap items-center gap-2">
                {version.source_file_id && !stagedFile ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="primary"
                    isPending={isTriggering}
                    onPress={() => {
                      void handleRunExtract(false)
                    }}
                  >
                    <Sparkles className="size-3.5" aria-hidden="true" />
                    {hasFormula ? '使用已绑定文档重新提取' : '触发 AI 提取'}
                  </Button>
                ) : (
                  <Button
                    type="button"
                    size="sm"
                    variant="primary"
                    isDisabled={!effectiveSourceFileId}
                    isPending={isTriggering}
                    onPress={() => {
                      void handleRunExtract(Boolean(stagedFile))
                    }}
                  >
                    <Sparkles className="size-3.5" aria-hidden="true" />
                    触发 AI 提取
                  </Button>
                )}
              </div>
            </div>
          </div>
        ) : null}
      </Card.Content>
    </Card>
  )
}
