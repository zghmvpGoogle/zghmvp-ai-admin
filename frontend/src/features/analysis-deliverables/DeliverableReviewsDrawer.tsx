/**
 * 分析成果（画布 / 报告 / 仪表盘）双人审核工作台弹窗（P4-05 / #365）。
 *
 * 遵循 DESIGN.md 居中弹窗规范，对接 listAnalysisDeliverableReviews / createAnalysisDeliverableReview / decideAnalysisDeliverableReview：
 * - 支持发起新审核申请（填写审核说明，可选指定审核人员工 ID；409 重复提审清晰提示）；
 * - 展示审核工单历史（状态徽章、锁定版本、提审人/审核人、时间与审核批注）；
 * - 待审核工单按后端返回能力标记渲染「审核通过」「退回修改」「撤回申请」，并对提审本人明确提示「双人复核约束：提审人不可自审」。
 */

import { Alert, Button, Chip, Input, Modal, Spinner, TextArea } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { CheckCircle2, ClipboardCheck, RefreshCw, RotateCcw, Send, ShieldAlert, XCircle } from 'lucide-react'
import { useState } from 'react'
import { useStore } from 'zustand'

import {
  AnalysisDeliverableKind,
  AnalysisDeliverableReviewStatus,
  DecideDeliverableReviewRequestDecision,
  ErrorCode,
  type DeliverableReviewItem,
} from '@/api/generated/model'
import {
  getListAnalysisDeliverableReviewsQueryKey,
  useCreateAnalysisDeliverableReview,
  useDecideAnalysisDeliverableReview,
  useListAnalysisDeliverableReviews,
} from '@/api/generated/react-query/analysis/analysis'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatDateTime, formatNumber } from '@/lib/format'
import { sessionStore } from '@/stores/session-store'

export interface DeliverableReviewsDrawerProps {
  isOpen: boolean
  targetKind: AnalysisDeliverableKind
  targetId: string
  targetTitle: string
  canSubmit?: boolean
  onClose: () => void
}

const DELIVERABLE_KIND_LABELS: Readonly<Record<AnalysisDeliverableKind, string>> = {
  [AnalysisDeliverableKind.canvas]: '分析画布',
  [AnalysisDeliverableKind.report]: '分析报告',
  [AnalysisDeliverableKind.dashboard]: '分析仪表盘',
}

const REVIEW_STATUS_META: Readonly<
  Record<AnalysisDeliverableReviewStatus, { label: string; color: 'warning' | 'success' | 'danger' | 'default' }>
> = {
  [AnalysisDeliverableReviewStatus.pending]: { label: '待审核', color: 'warning' },
  [AnalysisDeliverableReviewStatus.approved]: { label: '已通过', color: 'success' },
  [AnalysisDeliverableReviewStatus.changes_requested]: { label: '需修改', color: 'danger' },
  [AnalysisDeliverableReviewStatus.cancelled]: { label: '已撤回', color: 'default' },
}

function resolveReviewError(error: unknown, context: 'list' | 'create' | 'decide'): string | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        return context === 'create'
          ? '该成果当前已存在待审核工单，不可重复提审，请等待审核完成或先撤回现有申请。'
          : '该审核工单已被他人处理或状态已变更，已自动刷新最新工单列表。'
      case ErrorCode.APPROVAL_SELF_REVIEW:
        return context === 'create'
          ? '双人复核约束：不能指定提审人本人作为审核人。'
          : '双人复核约束：提审人不可自审，请由其他有审核权限的成员完成裁决。'
      case ErrorCode.PERMISSION_DENIED:
        return context === 'create'
          ? '当前账号无权为该成果发起审核申请。'
          : context === 'decide'
            ? '当前账号无权对该审核工单执行裁决或撤回操作。'
            : '当前账号无权查看该成果的审核记录。'
      case ErrorCode.VALIDATION_FAILED:
        return context === 'create'
          ? '提审参数未通过校验（如指定的审核人员工 ID 格式无效或超出长度限制），请核对后重试。'
          : '审核裁决参数无效，请核对后重试。'
      case ErrorCode.NOT_FOUND:
        return context === 'create' ? '目标成果或指定的审核人不存在。' : '目标审核工单不存在或已不可访问。'
      default:
        return context === 'create'
          ? '提交审核申请失败，请稍后重试。'
          : context === 'decide'
            ? '提交审核裁决失败，请稍后重试。'
            : '加载审核工单列表失败，请稍后重试。'
    }
  }
  return '网络异常，审核操作未能完成，请重试。'
}

export function DeliverableReviewsDrawer(props: DeliverableReviewsDrawerProps) {
  if (!props.isOpen) {
    return null
  }
  return <DeliverableReviewsContent key={`${props.targetKind}:${props.targetId}`} {...props} />
}

function DeliverableReviewsContent({
  targetKind,
  targetId,
  targetTitle,
  canSubmit = true,
  onClose,
}: DeliverableReviewsDrawerProps) {
  const queryClient = useQueryClient()
  const currentEmployeeId = useStore(sessionStore, (state) => state.session?.employee?.employee_id ?? null)

  const [summary, setSummary] = useState('')
  const [reviewerEmployeeId, setReviewerEmployeeId] = useState('')
  const [decisionNotes, setDecisionNotes] = useState<Record<string, string>>({})
  const [activeDecisionId, setActiveDecisionId] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const [actionSuccess, setActionSuccess] = useState<string | null>(null)

  const listParams = { target_kind: targetKind, target_id: targetId }
  const reviewsQuery = useListAnalysisDeliverableReviews(listParams, {
    query: {
      enabled: Boolean(targetId),
    },
  })

  const createMutation = useCreateAnalysisDeliverableReview()
  const decideMutation = useDecideAnalysisDeliverableReview()

  const reviews: DeliverableReviewItem[] = reviewsQuery.data?.status === 200 ? reviewsQuery.data.data.items : []
  const listErrorMessage = reviewsQuery.error ? resolveReviewError(reviewsQuery.error, 'list') : null
  const busy = createMutation.isPending || decideMutation.isPending

  const refreshReviews = async () => {
    await queryClient.invalidateQueries({
      queryKey: getListAnalysisDeliverableReviewsQueryKey(listParams),
    })
  }

  const handleCreateReview = async () => {
    if (busy || !canSubmit) {
      return
    }
    setActionError(null)
    setActionSuccess(null)
    const trimmedSummary = summary.trim()
    const trimmedReviewer = reviewerEmployeeId.trim()

    try {
      const response = await createMutation.mutateAsync({
        data: {
          target_kind: targetKind,
          target_id: targetId,
          ...(trimmedSummary ? { summary: trimmedSummary } : {}),
          ...(trimmedReviewer ? { reviewer_employee_id: trimmedReviewer } : {}),
        },
      })
      if (response.status !== 200) {
        setActionError('提交审核申请失败，请稍后重试。')
        return
      }
      setSummary('')
      setReviewerEmployeeId('')
      setActionSuccess(`已成功发起审核申请（锁定版本 v${formatNumber(response.data.target_version)}）。`)
      await refreshReviews()
    } catch (error: unknown) {
      const msg = resolveReviewError(error, 'create')
      if (msg) {
        setActionError(msg)
      }
      if (error instanceof ApiError && error.code === ErrorCode.OBJECT_VERSION_CONFLICT) {
        await refreshReviews()
      }
    }
  }

  const handleDecideReview = async (item: DeliverableReviewItem, decision: DecideDeliverableReviewRequestDecision) => {
    if (busy) {
      return
    }
    setActionError(null)
    setActionSuccess(null)
    setActiveDecisionId(item.id)
    const trimmedNote = (decisionNotes[item.id] ?? '').trim()

    try {
      const response = await decideMutation.mutateAsync({
        reviewId: item.id,
        data: {
          decision,
          expected_version: item.version,
          ...(trimmedNote ? { decision_note: trimmedNote } : {}),
        },
      })
      if (response.status !== 200) {
        setActionError('提交审核裁决失败，请稍后重试。')
        return
      }
      setDecisionNotes((prev) => Object.fromEntries(Object.entries(prev).filter(([entryKey]) => entryKey !== item.id)))
      const successLabel =
        decision === DecideDeliverableReviewRequestDecision.approved
          ? '已标记为审核通过。'
          : decision === DecideDeliverableReviewRequestDecision.changes_requested
            ? '已退回修改并通知提审人。'
            : '已撤回该审核申请。'
      setActionSuccess(successLabel)
      await refreshReviews()
    } catch (error: unknown) {
      const msg = resolveReviewError(error, 'decide')
      if (msg) {
        setActionError(msg)
      }
      if (error instanceof ApiError && error.code === ErrorCode.OBJECT_VERSION_CONFLICT) {
        await refreshReviews()
      }
    } finally {
      setActiveDecisionId(null)
    }
  }

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !busy) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog
          // React Flow 约定类名，避免底层画布拦截弹窗内的键盘输入
          // eslint-disable-next-line better-tailwindcss/no-unknown-classes
          className="nokey flex max-h-[min(85dvh,840px)] w-full max-w-[760px] flex-col overflow-hidden rounded-lg"
        >
          <Modal.CloseTrigger isDisabled={busy} />
          <Modal.Header className="shrink-0">
            <div className="flex items-center justify-between gap-2 pe-6">
              <div className="flex min-w-0 items-center gap-2.5">
                <ClipboardCheck className="size-5 shrink-0 text-accent" aria-hidden="true" />
                <div className="min-w-0">
                  <Modal.Heading className="truncate">成果审核 · {targetTitle}</Modal.Heading>
                  <p className="mt-0.5 text-xs text-muted">
                    {DELIVERABLE_KIND_LABELS[targetKind]}
                    双人复核工作台：锁定版本提审，提审人不可自审，裁决结果自动发送站内通知。
                  </p>
                </div>
              </div>
              <Button
                size="sm"
                variant="ghost"
                isDisabled={reviewsQuery.isFetching || busy}
                aria-label="刷新审核记录"
                onPress={() => {
                  void refreshReviews()
                }}
              >
                <RefreshCw className="size-3.5" aria-hidden="true" />
                刷新
              </Button>
            </div>
          </Modal.Header>

          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-sm">
            <div className="grid min-w-0 gap-4">
              {/* 错误与成功反馈 */}
              {actionError || listErrorMessage ? (
                <Alert status="danger" role="alert" data-testid="deliverable-review-error">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>操作未完成</Alert.Title>
                    <Alert.Description>{actionError ?? listErrorMessage}</Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : null}

              {actionSuccess ? (
                <Alert status="success" data-testid="deliverable-review-success">
                  <Alert.Indicator>
                    <CheckCircle2 className="size-4" aria-hidden="true" />
                  </Alert.Indicator>
                  <Alert.Content>
                    <Alert.Title>{actionSuccess}</Alert.Title>
                  </Alert.Content>
                </Alert>
              ) : null}

              {/* 发起新审核申请表单 */}
              {canSubmit ? (
                <section
                  aria-label="发起新审核申请"
                  data-testid="deliverable-review-create-form"
                  className="grid gap-3 rounded-lg border border-separator bg-surface-secondary p-3.5 text-xs"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <h3 className="font-semibold text-foreground">发起新审核申请</h3>
                    <Chip size="sm" variant="soft" color="accent">
                      {DELIVERABLE_KIND_LABELS[targetKind]}
                    </Chip>
                  </div>

                  <div className="grid gap-2.5">
                    <label className="grid gap-1">
                      <span className="font-medium text-foreground">审核说明（可选）</span>
                      <TextArea
                        aria-label="审核说明"
                        rows={2}
                        fullWidth
                        maxLength={500}
                        disabled={busy}
                        placeholder="说明本次变更要点、口径校验范围或需要复核人重点确认的事项…"
                        value={summary}
                        data-testid="review-summary-input"
                        onChange={(e) => {
                          setSummary(e.target.value)
                        }}
                      />
                    </label>

                    <label className="grid gap-1">
                      <span className="font-medium text-foreground">指定审核人员工 ID（可选）</span>
                      <Input
                        aria-label="指定审核人员工 ID"
                        fullWidth
                        disabled={busy}
                        placeholder="留空则不指定，由项目编辑或负责人复核"
                        value={reviewerEmployeeId}
                        data-testid="review-reviewer-input"
                        onChange={(e) => {
                          setReviewerEmployeeId(e.target.value)
                        }}
                      />
                    </label>
                  </div>

                  <div className="flex items-center justify-end">
                    <Button
                      size="sm"
                      variant="primary"
                      isDisabled={busy}
                      isPending={createMutation.isPending}
                      data-testid="submit-deliverable-review-btn"
                      onPress={() => {
                        void handleCreateReview()
                      }}
                    >
                      <Send className="size-3.5" aria-hidden="true" />
                      {createMutation.isPending ? '正在提交…' : '发起审核申请'}
                    </Button>
                  </div>
                </section>
              ) : null}

              {/* 审核工单历史列表 */}
              <section aria-label="审核工单历史" className="grid gap-2.5">
                <div className="flex items-center justify-between gap-2">
                  <h3 className="text-xs font-semibold text-foreground tabular-nums">
                    审核工单历史（共 {formatNumber(reviews.length)} 条）
                  </h3>
                </div>

                {reviewsQuery.isLoading ? (
                  <div className="flex items-center gap-2 rounded-lg border border-separator bg-surface-secondary px-3.5 py-5 text-xs text-muted">
                    <Spinner size="sm" />
                    <span>正在加载审核工单…</span>
                  </div>
                ) : reviews.length === 0 ? (
                  <p className="rounded-lg border border-separator bg-surface-secondary px-3.5 py-5 text-xs text-muted">
                    暂无审核工单记录。{canSubmit ? '可在上方填写说明后发起首次双人复核申请。' : ''}
                  </p>
                ) : (
                  <ul className="grid gap-3" data-testid="deliverable-reviews-list">
                    {reviews.map((item) => {
                      const statusMeta = REVIEW_STATUS_META[item.status]
                      const isPending = item.status === AnalysisDeliverableReviewStatus.pending
                      const isSelfRequester =
                        isPending &&
                        !item.can_decide &&
                        (item.can_cancel ||
                          (currentEmployeeId !== null && item.requester_employee_id === currentEmployeeId))
                      const isItemBusy = decideMutation.isPending && activeDecisionId === item.id

                      return (
                        <li
                          key={item.id}
                          data-testid={`review-item-${item.id}`}
                          className="grid gap-2.5 rounded-lg border border-separator bg-surface p-3.5 text-xs"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <Chip
                                size="sm"
                                variant="soft"
                                color={statusMeta.color}
                                data-testid={`review-status-${item.id}`}
                              >
                                {statusMeta.label}
                              </Chip>
                              <Chip size="sm" variant="soft" className="tabular-nums">
                                提审版本 v{formatNumber(item.target_version)}
                              </Chip>
                              <span className="font-medium text-foreground">{item.title}</span>
                            </div>
                            <span className="text-muted tabular-nums">{formatDateTime(item.created_at)}</span>
                          </div>

                          <dl className="grid grid-cols-1 gap-1.5 rounded-md bg-surface-secondary px-3 py-2 sm:grid-cols-2">
                            <div>
                              <dt className="inline text-muted">提审人：</dt>
                              <dd className="inline font-medium text-foreground">{item.requester_name}</dd>
                            </div>
                            <div>
                              <dt className="inline text-muted">指定审核人：</dt>
                              <dd className="inline font-medium text-foreground">
                                {item.reviewer_name ?? '不指定（项目编辑 / 负责人）'}
                              </dd>
                            </div>
                            {item.decided_at ? (
                              <div>
                                <dt className="inline text-muted">裁决时间：</dt>
                                <dd className="inline text-foreground tabular-nums">
                                  {formatDateTime(item.decided_at)}
                                </dd>
                              </div>
                            ) : null}
                            {item.decided_by_name ? (
                              <div>
                                <dt className="inline text-muted">处理人：</dt>
                                <dd className="inline font-medium text-foreground">{item.decided_by_name}</dd>
                              </div>
                            ) : null}
                          </dl>

                          {item.summary ? (
                            <div className="text-foreground">
                              <span className="text-muted">提审说明：</span>
                              <span className="whitespace-pre-wrap">{item.summary}</span>
                            </div>
                          ) : null}

                          {item.decision_note ? (
                            <div className="rounded-md border border-separator bg-surface-secondary px-2.5 py-2 text-foreground">
                              <span className="text-muted">审核批注：</span>
                              <span className="whitespace-pre-wrap">{item.decision_note}</span>
                            </div>
                          ) : null}

                          {/* 双人复核防自审提示 */}
                          {isSelfRequester ? (
                            <div
                              role="status"
                              data-testid={`review-self-constraint-${item.id}`}
                              className="flex items-center gap-1.5 rounded-md border border-warning-border bg-warning-soft px-2.5 py-1.5 text-warning-soft-foreground"
                            >
                              <ShieldAlert className="size-3.5 shrink-0" aria-hidden="true" />
                              <span>双人复核约束：提审人不可自审，请等待其他有审核权限的成员完成裁决。</span>
                            </div>
                          ) : null}

                          {/* 待审核工单操作区 */}
                          {isPending && (item.can_decide || item.can_cancel) ? (
                            <div className="grid gap-2 border-t border-separator pt-2.5">
                              {item.can_decide ? (
                                <label className="grid gap-1">
                                  <span className="font-medium text-foreground">审核批注（可选）</span>
                                  <TextArea
                                    aria-label="审核批注"
                                    rows={2}
                                    fullWidth
                                    maxLength={500}
                                    disabled={busy}
                                    placeholder="填写通过说明或需要退回修改的具体问题…"
                                    value={decisionNotes[item.id] ?? ''}
                                    data-testid={`review-decision-note-${item.id}`}
                                    onChange={(e) => {
                                      const nextVal = e.target.value
                                      setDecisionNotes((prev) => ({
                                        ...prev,
                                        [item.id]: nextVal,
                                      }))
                                    }}
                                  />
                                </label>
                              ) : null}

                              <div className="flex flex-wrap items-center justify-end gap-2">
                                {item.can_cancel ? (
                                  <Button
                                    size="sm"
                                    variant="outline"
                                    isDisabled={busy}
                                    isPending={isItemBusy}
                                    data-testid={`cancel-review-btn-${item.id}`}
                                    onPress={() => {
                                      void handleDecideReview(item, DecideDeliverableReviewRequestDecision.cancelled)
                                    }}
                                  >
                                    <RotateCcw className="size-3.5" aria-hidden="true" />
                                    撤回申请
                                  </Button>
                                ) : null}

                                {item.can_decide ? (
                                  <>
                                    <Button
                                      size="sm"
                                      variant="danger-soft"
                                      isDisabled={busy}
                                      isPending={isItemBusy}
                                      data-testid={`reject-review-btn-${item.id}`}
                                      onPress={() => {
                                        void handleDecideReview(
                                          item,
                                          DecideDeliverableReviewRequestDecision.changes_requested,
                                        )
                                      }}
                                    >
                                      <XCircle className="size-3.5" aria-hidden="true" />
                                      退回修改
                                    </Button>
                                    <Button
                                      size="sm"
                                      variant="primary"
                                      isDisabled={busy}
                                      isPending={isItemBusy}
                                      data-testid={`approve-review-btn-${item.id}`}
                                      onPress={() => {
                                        void handleDecideReview(item, DecideDeliverableReviewRequestDecision.approved)
                                      }}
                                    >
                                      <CheckCircle2 className="size-3.5" aria-hidden="true" />
                                      审核通过
                                    </Button>
                                  </>
                                ) : null}
                              </div>
                            </div>
                          ) : null}
                        </li>
                      )
                    })}
                  </ul>
                )}
              </section>
            </div>
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button variant="ghost" isDisabled={busy} onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

export default DeliverableReviewsDrawer
