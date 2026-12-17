import { Alert, Button, Card, Modal, Spinner, TextArea } from '@heroui/react'
import {
  AlertTriangle,
  CheckCircle2,
  ExternalLink,
  FileCheck2,
  Lock,
  RefreshCw,
  ShieldAlert,
  Sparkles,
  XCircle,
} from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  AnalysisScheduleRunStatus,
  RenderedReportBlockStatus,
  ReportBlockBlockType,
  ReviewScheduleRunRequestAction,
  type RenderedReportBlock,
  type ScheduleItem,
  type ScheduleRunItem,
} from '@/api/generated/model'
import {
  getGetAnalysisScheduleRunDraftQueryKey,
  useGetAnalysisScheduleRunDraft,
  useReviewAnalysisScheduleRun,
} from '@/api/generated/react-query/analysis/analysis'
import { FormField } from '@/components/common/FormField'
import { ProChip } from '@/components/common/ProChip'
import {
  DRAFT_BLOCK_TYPE_LABELS,
  DRAFT_CONCLUSION_CATEGORY_LABELS,
  formatAutomationError,
  isPermissionDeniedApiError,
  isVersionConflictApiError,
  parseDraftSnapshot,
  stripHtmlToPlainText,
} from '@/features/analysis-automation/constants'
import { readConclusionEvidence } from '@/features/analysis-deliverables/reports/report-helpers'
import { formatDateTime, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface ScheduleDraftReviewModalProps {
  schedule: ScheduleItem | null
  run: ScheduleRunItem | null
  sessionManager?: SessionManager
  onClose: () => void
  onReviewed: (updatedRun: ScheduleRunItem, action: ReviewScheduleRunRequestAction) => void
  onOpenCanvas?: (canvasId: string) => void
}

function formatCellValue(value: unknown): string {
  if (value === null || value === undefined) {
    return '—'
  }
  if (typeof value === 'number') {
    return formatNumber(value)
  }
  if (typeof value === 'boolean') {
    return value ? '是' : '否'
  }
  if (typeof value === 'string') {
    return value
  }
  return JSON.stringify(value)
}

function DraftBlockPreviewCard({
  block,
  onOpenCanvas,
}: {
  block: RenderedReportBlock
  onOpenCanvas?: (canvasId: string) => void
}) {
  const typeLabel = DRAFT_BLOCK_TYPE_LABELS[block.block_type] ?? block.block_type
  const title = block.title || typeLabel
  const columns = Object.keys(block.columns ?? {})
  const previewRows = (block.rows ?? []).slice(0, 5)
  const plainText = stripHtmlToPlainText(block.content)
  const isUnverified = block.status === RenderedReportBlockStatus.unverified
  const conclusionEvidence =
    block.block_type === ReportBlockBlockType.ai_conclusion ? readConclusionEvidence(block.metric_definition) : null

  return (
    <Card
      data-testid={`draft-block-${block.block_id}`}
      className="flex flex-col gap-2.5 rounded-lg border border-separator bg-surface p-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-separator pb-2">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <span className="text-sm font-semibold text-foreground">{title}</span>
          <ProChip tone="default">{typeLabel}</ProChip>
          {block.block_type === ReportBlockBlockType.ai_conclusion && block.conclusion_category ? (
            <ProChip tone="accent">
              <Sparkles className="me-1 inline size-3" aria-hidden="true" />
              {DRAFT_CONCLUSION_CATEGORY_LABELS[block.conclusion_category] ?? block.conclusion_category}
            </ProChip>
          ) : null}
          {isUnverified ? (
            <ProChip tone="warning">
              <AlertTriangle className="me-1 inline size-3" aria-hidden="true" />
              人工手填未绑定计算依据
            </ProChip>
          ) : block.block_type === ReportBlockBlockType.ai_conclusion && block.canvas_id ? (
            <ProChip tone="default">人工编辑结论（附节点依据）</ProChip>
          ) : null}
          {block.canvas_version ? (
            <span className="font-mono text-xs text-muted tabular-nums">画布 v{block.canvas_version}</span>
          ) : null}
          {block.result_sha256 ? (
            <span className="font-mono text-xs text-muted" title={block.result_sha256}>
              SHA-256：{block.result_sha256.slice(0, 10)}
            </span>
          ) : null}
        </div>
        {block.canvas_id && onOpenCanvas ? (
          <Button
            type="button"
            size="sm"
            variant="ghost"
            className="h-6 px-1.5 text-xs text-link"
            onPress={() => {
              if (block.canvas_id) {
                onOpenCanvas(block.canvas_id)
              }
            }}
          >
            <span>溯源画布</span>
            <ExternalLink className="size-3" aria-hidden="true" />
          </Button>
        ) : null}
      </div>

      {block.status === 'denied' ? (
        <div className="flex items-center gap-2 rounded-md border border-separator bg-surface-secondary p-3 text-xs text-muted">
          <Lock className="size-4 shrink-0" aria-hidden="true" />
          <span>当前查看者缺少该内容块底层数据集权限，数据内容已隐藏。</span>
        </div>
      ) : block.suppressed || block.status === 'suppressed' ? (
        <div className="flex items-center gap-2 rounded-md border border-warning-border bg-warning-soft p-3 text-xs text-warning-soft-foreground">
          <ShieldAlert className="size-4 shrink-0" aria-hidden="true" />
          <span>该内容块已触发涉人小样本保护抑制，未对外展示细粒度值。</span>
        </div>
      ) : block.status === 'error' ? (
        <div className="rounded-md border border-danger-border bg-danger-soft p-3 text-xs text-danger-soft-foreground">
          该内容块生成异常，请先核查对应画布配置后再决定是否发布。
        </div>
      ) : block.block_type === ReportBlockBlockType.text || block.block_type === ReportBlockBlockType.ai_conclusion ? (
        <div className="flex flex-col gap-2">
          {block.block_type === ReportBlockBlockType.ai_conclusion ? (
            isUnverified ? (
              <div className="flex items-start gap-1.5 rounded-md border border-warning-border bg-warning-soft px-2.5 py-1.5 text-xs text-warning-soft-foreground">
                <AlertTriangle className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
                <span>{block.message || '人工手填未绑定计算依据：该结论未关联画布节点计算结果。'}</span>
              </div>
            ) : (
              <div className="flex items-start gap-1.5 rounded-md border border-separator bg-surface-secondary px-2.5 py-1.5 text-xs text-muted">
                <AlertTriangle className="mt-0.5 size-3.5 shrink-0 text-warning" aria-hidden="true" />
                <span>
                  {conclusionEvidence?.notice ||
                    block.message ||
                    '以下结论正文为人工编辑文本，所附画布节点计算结果为同次运行参考依据，请独立核对。'}
                </span>
              </div>
            )
          ) : null}
          <p className="rounded-md bg-surface-secondary p-2.5 text-xs leading-relaxed whitespace-pre-wrap text-foreground">
            {plainText || '（暂无正文内容）'}
          </p>
          {block.block_type === ReportBlockBlockType.ai_conclusion &&
          !isUnverified &&
          (conclusionEvidence?.runId || block.node_id) ? (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-md border border-separator bg-surface px-2.5 py-1.5 font-mono text-[11px] text-muted">
              <span className="font-sans font-semibold text-foreground">同次运行参考依据</span>
              {conclusionEvidence?.runId ? <span>运行号：{conclusionEvidence.runId.slice(0, 8)}</span> : null}
              {block.node_id ? (
                <span>
                  节点端口：{block.node_id}:{block.port || conclusionEvidence?.port || 'output'}
                </span>
              ) : null}
              {conclusionEvidence && Object.keys(conclusionEvidence.parameterValues).length > 0 ? (
                <span>
                  生效参数：
                  {Object.entries(conclusionEvidence.parameterValues)
                    .map(([k, v]) => `${k}=${String(v)}`)
                    .join(', ')}
                </span>
              ) : null}
            </div>
          ) : null}
          {block.evidence_note ? (
            <p className="rounded-md border border-accent-border bg-accent-soft px-2.5 py-1.5 text-xs text-accent-soft-foreground">
              <span className="font-semibold">口径说明：</span>
              {block.evidence_note}
            </p>
          ) : null}
        </div>
      ) : columns.length > 0 && previewRows.length > 0 ? (
        <div className="flex flex-col gap-1.5">
          <div className="overflow-x-auto rounded-md border border-separator">
            <table className="w-full border-separate border-spacing-0 text-left text-xs">
              <thead>
                <tr className="bg-surface-secondary text-muted">
                  {columns.slice(0, 6).map((col) => (
                    <th
                      key={col}
                      scope="col"
                      className="border-b border-separator px-2.5 py-1.5 font-medium whitespace-nowrap"
                    >
                      {col}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {previewRows.map((row, rowIdx) => (
                  <tr key={rowIdx} className="hover:bg-surface-secondary">
                    {columns.slice(0, 6).map((col) => (
                      <td key={col} className="border-b border-separator px-2.5 py-1.5 text-foreground tabular-nums">
                        {formatCellValue(row[col])}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="text-xs text-muted tabular-nums">
            共 {formatNumber(block.row_count ?? previewRows.length)} 行数据
            {previewRows.length < (block.row_count ?? previewRows.length)
              ? `（预览前 ${String(previewRows.length)} 行）`
              : ''}
            {columns.length > 6 ? ` · 仅展示前 6 / ${String(columns.length)} 列` : ''}
          </p>
        </div>
      ) : (
        <p className="text-xs text-muted tabular-nums">已冻结数据记录：{formatNumber(block.row_count ?? 0)} 行</p>
      )}
    </Card>
  )
}

function ScheduleDraftReviewModalContent({
  schedule,
  run,
  sessionManager = defaultSessionManager,
  onClose,
  onReviewed,
  onOpenCanvas,
}: {
  schedule: ScheduleItem
  run: ScheduleRunItem
  sessionManager?: SessionManager
  onClose: () => void
  onReviewed: (updatedRun: ScheduleRunItem, action: ReviewScheduleRunRequestAction) => void
  onOpenCanvas?: (canvasId: string) => void
}) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const [reviewNote, setReviewNote] = useState('')
  const [submitError, setSubmitError] = useState<string | null>(null)
  const [submittingAction, setSubmittingAction] = useState<ReviewScheduleRunRequestAction | null>(null)

  const draftQuery = useGetAnalysisScheduleRunDraft(schedule.id, run.id, {
    query: {
      queryKey: withTenantQueryKey(getGetAnalysisScheduleRunDraftQueryKey(schedule.id, run.id), tenantId),
      enabled: tenantId !== null,
      retry: false,
    },
  })

  const reviewMutation = useReviewAnalysisScheduleRun()

  const draftData = draftQuery.data?.status === 200 ? draftQuery.data.data : null
  const parsedDraft = useMemo(
    () => (draftData ? parseDraftSnapshot(draftData.draft_report_snapshot) : null),
    [draftData],
  )

  const draftLoadPermissionDenied = draftQuery.isError && isPermissionDeniedApiError(draftQuery.error)
  const draftLoadVersionConflict = draftQuery.isError && isVersionConflictApiError(draftQuery.error)
  const draftLoadErrorMessage = draftQuery.isError
    ? draftLoadPermissionDenied
      ? '当前账号的实时权限、字段等级或行级可见范围不足以查看该报告草稿，已被权限门禁拒绝。请联系管理员核对底层数据集授权。'
      : draftLoadVersionConflict
        ? '关联分析报告在草稿生成后已发生版本变更，当前草稿已过期，请重新触发生成最新草稿后再复核。'
        : (formatAutomationError(draftQuery.error, '加载待复核草稿失败，请稍后重试') ?? '加载待复核草稿失败')
    : null

  const currentStatus = draftData?.status ?? run.status
  const canSubmitReview =
    !draftQuery.isPending &&
    !draftQuery.isError &&
    draftData !== null &&
    currentStatus === AnalysisScheduleRunStatus.pending_review &&
    schedule.can_edit

  const handleReview = async (action: ReviewScheduleRunRequestAction) => {
    setSubmitError(null)
    const cleanNote = reviewNote.trim()
    if (cleanNote.length > 255) {
      setSubmitError('复核意见长度不能超过 255 个字符')
      return
    }
    setSubmittingAction(action)
    try {
      const res = await reviewMutation.mutateAsync({
        scheduleId: schedule.id,
        runId: run.id,
        data: {
          action,
          review_note: cleanNote || null,
        },
      })
      if (res.status === 200) {
        onReviewed(res.data, action)
      }
    } catch (error) {
      if (isPermissionDeniedApiError(error)) {
        setSubmitError('权限不足：当前账号无权复核发布该报告，或底层数据源的运行/导出权限已收窄。')
      } else if (isVersionConflictApiError(error)) {
        setSubmitError(
          '版本变更冲突（409）：关联分析报告在草稿生成后已被修改，请返回调度中心重新触发生成最新草稿后再复核发布。',
        )
      } else {
        const message = formatAutomationError(error, '提交人工复核失败，请稍后重试')
        if (message) {
          setSubmitError(message)
        }
      }
    } finally {
      setSubmittingAction(null)
    }
  }

  return (
    <>
      <Modal.Header className="shrink-0">
        <Modal.Icon className="bg-warning-soft text-warning-soft-foreground">
          <FileCheck2 className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <div className="min-w-0 flex-1">
          <Modal.Heading>自动定期报告人工复核门禁</Modal.Heading>
          <p className="mt-0.5 text-xs text-muted">
            调度「{schedule.name}」 · 运行编号 <span className="font-mono text-foreground">{run.id.slice(0, 8)}</span>
          </p>
        </div>
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain">
        {draftQuery.isPending ? (
          <div role="status" className="flex items-center justify-center gap-2 py-12 text-sm text-muted">
            <Spinner size="sm" />
            <span>正在按当前查看者实时权限核验并加载待复核草稿…</span>
          </div>
        ) : draftLoadErrorMessage ? (
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>
                {draftLoadPermissionDenied
                  ? '实时权限校验未通过（403）'
                  : draftLoadVersionConflict
                    ? '报告版本已变更（409）'
                    : '无法加载待复核报告草稿'}
              </Alert.Title>
              <Alert.Description>{draftLoadErrorMessage}</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : parsedDraft ? (
          <>
            {submitError ? (
              <Alert status="danger">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>复核提交未通过</Alert.Title>
                  <Alert.Description>{submitError}</Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}

            {!schedule.can_edit ? (
              <Alert status="warning">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Description>
                    当前账号对该调度为只读视角，仅调度维护人或项目编辑成员可执行批准或驳回。
                  </Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}

            <div className="grid grid-cols-1 gap-2.5 rounded-lg border border-separator bg-surface-secondary p-3 text-xs sm:grid-cols-2 lg:grid-cols-4">
              <div className="min-w-0">
                <span className="text-muted">报告标题</span>
                <p className="mt-0.5 truncate font-semibold text-foreground" title={parsedDraft.title}>
                  {parsedDraft.title}
                </p>
              </div>
              <div className="min-w-0">
                <span className="text-muted">草稿基线版本</span>
                <p className="mt-0.5 font-mono font-medium text-foreground tabular-nums">
                  {parsedDraft.reportVersion !== null ? `报告 v${String(parsedDraft.reportVersion)}` : '—'}
                </p>
              </div>
              <div className="min-w-0">
                <span className="text-muted">草稿生成时间</span>
                <p className="mt-0.5 text-foreground tabular-nums">{formatDateTime(parsedDraft.generatedAt)}</p>
              </div>
              <div className="min-w-0">
                <span className="text-muted">内容指纹（SHA-256）</span>
                <p className="mt-0.5 truncate font-mono text-foreground" title={parsedDraft.draftSha256 ?? undefined}>
                  {parsedDraft.draftSha256 ? parsedDraft.draftSha256.slice(0, 16) : '—'}
                </p>
              </div>
              {parsedDraft.publishNote ? (
                <div className="sm:col-span-2 lg:col-span-4">
                  <span className="text-muted">预设发布备注：</span>
                  <span className="text-foreground">{parsedDraft.publishNote}</span>
                </div>
              ) : null}
            </div>

            <div className="flex flex-col gap-2">
              <div className="flex items-center justify-between">
                <h3 className="text-xs font-semibold text-foreground">
                  来源数据集版本摘要（共{' '}
                  <span className="tabular-nums">{formatNumber(parsedDraft.sourceVersions.length)}</span> 项）
                </h3>
              </div>
              {parsedDraft.sourceVersions.length > 0 ? (
                <div className="flex flex-wrap gap-1.5 rounded-lg border border-separator bg-surface p-2.5">
                  {parsedDraft.sourceVersions.map((src) => (
                    <ProChip key={`${src.datasetId}-${String(src.datasetVersion ?? '')}`} tone="default">
                      {src.datasetName}
                      {src.datasetVersion !== null ? ` · v${String(src.datasetVersion)}` : ''}
                      {src.inputVersion !== null ? ` / 批次 ${String(src.inputVersion)}` : ''}
                    </ProChip>
                  ))}
                </div>
              ) : (
                <p className="rounded-lg border border-separator bg-surface px-3 py-2 text-xs text-muted">
                  该草稿未关联外部数据集版本信息（仅含文本或静态内容块）。
                </p>
              )}
            </div>

            <div className="flex flex-col gap-2.5">
              <h3 className="text-xs font-semibold text-foreground">
                草稿内容块预览（共{' '}
                <span className="tabular-nums">
                  {formatNumber(
                    parsedDraft.frozenBlocks.length > 0
                      ? parsedDraft.frozenBlocks.length
                      : parsedDraft.blockSummaries.length,
                  )}
                </span>{' '}
                个内容块）
              </h3>

              {parsedDraft.frozenBlocks.length > 0 ? (
                <div className="flex flex-col gap-2.5">
                  {parsedDraft.frozenBlocks.map((block) => (
                    <DraftBlockPreviewCard key={block.block_id} block={block} onOpenCanvas={onOpenCanvas} />
                  ))}
                </div>
              ) : parsedDraft.blockSummaries.length > 0 ? (
                <div className="flex flex-col gap-2">
                  {parsedDraft.blockSummaries.map((summary) => (
                    <div
                      key={summary.blockId}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-separator bg-surface px-3 py-2 text-xs"
                    >
                      <div className="flex items-center gap-2">
                        <span className="font-medium text-foreground">{summary.title}</span>
                        <ProChip tone="default">
                          {DRAFT_BLOCK_TYPE_LABELS[summary.blockType] ?? summary.blockType}
                        </ProChip>
                      </div>
                      <span className="text-muted tabular-nums">
                        {summary.suppressed
                          ? '已触发小样本保护'
                          : summary.rowCount !== null
                            ? `${formatNumber(summary.rowCount)} 行`
                            : summary.status}
                      </span>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="rounded-lg border border-separator bg-surface px-3 py-4 text-center text-xs text-muted">
                  草稿中暂无可预览的内容块。
                </p>
              )}
            </div>

            <FormField
              htmlFor="schedule-review-note-input"
              label="人工复核意见"
              description="可选，最多 255 字。批准时作为正式快照发布备注，驳回时记入运行台账与审计日志。"
            >
              <TextArea
                id="schedule-review-note-input"
                rows={2}
                value={reviewNote}
                disabled={!canSubmitReview || reviewMutation.isPending}
                placeholder="请填写数据口径核验结论、发布说明或驳回修改建议…"
                onChange={(event) => {
                  setReviewNote(event.target.value)
                  setSubmitError(null)
                }}
              />
            </FormField>
          </>
        ) : null}
      </Modal.Body>

      <Modal.Footer className="flex shrink-0 flex-wrap items-center justify-between gap-2">
        <Button
          type="button"
          size="sm"
          variant="outline"
          isPending={draftQuery.isFetching}
          isDisabled={reviewMutation.isPending}
          onPress={() => {
            void draftQuery.refetch()
          }}
        >
          <RefreshCw className="size-3.5" aria-hidden="true" />
          重新核验草稿
        </Button>

        <div className="flex flex-wrap items-center gap-2">
          <Button type="button" size="sm" variant="outline" isDisabled={reviewMutation.isPending} onPress={onClose}>
            取消
          </Button>
          <Button
            type="button"
            size="sm"
            variant="danger"
            isPending={submittingAction === ReviewScheduleRunRequestAction.reject}
            isDisabled={!canSubmitReview || submittingAction === ReviewScheduleRunRequestAction.approve}
            onPress={() => {
              void handleReview(ReviewScheduleRunRequestAction.reject)
            }}
          >
            <XCircle className="size-3.5" aria-hidden="true" />
            驳回
          </Button>
          <Button
            type="button"
            size="sm"
            variant="primary"
            isPending={submittingAction === ReviewScheduleRunRequestAction.approve}
            isDisabled={!canSubmitReview || submittingAction === ReviewScheduleRunRequestAction.reject}
            onPress={() => {
              void handleReview(ReviewScheduleRunRequestAction.approve)
            }}
          >
            <CheckCircle2 className="size-3.5" aria-hidden="true" />
            批准并正式发布
          </Button>
        </div>
      </Modal.Footer>
    </>
  )
}

export function ScheduleDraftReviewModal(props: ScheduleDraftReviewModalProps) {
  const { schedule, run, onClose } = props
  const isOpen = schedule !== null && run !== null

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[880px] flex-col overflow-hidden rounded-lg">
          {schedule && run ? (
            <ScheduleDraftReviewModalContent
              key={`${schedule.id}-${run.id}`}
              schedule={schedule}
              run={run}
              sessionManager={props.sessionManager}
              onClose={onClose}
              onReviewed={props.onReviewed}
              onOpenCanvas={props.onOpenCanvas}
            />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
