import { Alert, AlertDialog, Button, Modal, Spinner, TextArea } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { useRouter } from '@tanstack/react-router'
import { Check, CheckCircle2, Copy, Download, ExternalLink, ShieldAlert, Terminal, Undo2, XCircle } from 'lucide-react'
import { useState } from 'react'
import { useStore } from 'zustand'

import { ApprovalAction, ApprovalMode, ApprovalStatus, type ApprovalDetail } from '@/api/generated/model'
import {
  getGetAssessmentFormulaVersionQueryKey,
  getListAssessmentFormulaVersionsQueryKey,
} from '@/api/generated/react-query/assessments/assessments'
import { FormField } from '@/components/common/FormField'
import { ProChip } from '@/components/common/ProChip'
import {
  APPROVAL_ACTION_LABELS,
  APPROVAL_CHANNEL_LABELS,
  APPROVAL_MODE_META,
  APPROVAL_SCOPE_LABELS,
  APPROVAL_STATUS_META,
  buildApproveHighRiskCliCommand,
  EXPORT_DOWNLOAD_STATUS_LABELS,
} from '@/features/approvals/constants'
import {
  useApprovePlatformApproval,
  useApproveTenantApproval,
  useCancelPlatformApproval,
  useCancelTenantApproval,
  useDownloadArchiveExportMutation,
  usePlatformApprovalDetailQuery,
  useRejectPlatformApproval,
  useRejectTenantApproval,
  useTenantApprovalDetailQuery,
} from '@/features/approvals/hooks'
import {
  formatApprovalTargetSummary,
  resolveApprovalError,
  resolveCannotApproveReason,
} from '@/features/approvals/utils/approval-helpers'
import { EMPTY_DISPLAY, formatDateTime, formatNumber, formatRemainingDuration } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface ApprovalDetailModalProps {
  surface: 'platform' | 'tenant'
  approvalId: string | null
  sessionManager?: SessionManager
  onClose: () => void
  onChanged: (message: string, updated?: ApprovalDetail) => void
  onRefreshNeeded: (message?: string) => void
}

type ConfirmDecisionAction = 'approve' | 'reject' | 'cancel'

function triggerBrowserBlobDownload(blob: Blob, fileName: string): void {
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

export function ApprovalDetailModal({
  surface,
  approvalId,
  sessionManager = defaultSessionManager,
  onClose,
  onChanged,
  onRefreshNeeded,
}: ApprovalDetailModalProps) {
  const router = useRouter()
  const queryClient = useQueryClient()
  const currentAccountId = useStore(sessionManager.store, (state) => state.session?.account.account_id ?? null)

  const platformDetailQuery = usePlatformApprovalDetailQuery(approvalId, {
    enabled: surface === 'platform' && approvalId !== null,
  })
  const tenantDetailQuery = useTenantApprovalDetailQuery(approvalId, sessionManager, {
    enabled: surface === 'tenant' && approvalId !== null,
  })

  const detailQuery = surface === 'platform' ? platformDetailQuery : tenantDetailQuery
  const detail: ApprovalDetail | null = detailQuery.data?.status === 200 ? detailQuery.data.data : null

  const approvePlatformMutation = useApprovePlatformApproval()
  const rejectPlatformMutation = useRejectPlatformApproval()
  const cancelPlatformMutation = useCancelPlatformApproval()
  const approveTenantMutation = useApproveTenantApproval()
  const rejectTenantMutation = useRejectTenantApproval()
  const cancelTenantMutation = useCancelTenantApproval()
  const downloadArchiveMutation = useDownloadArchiveExportMutation()

  const [confirmAction, setConfirmAction] = useState<ConfirmDecisionAction | null>(null)
  const [comment, setComment] = useState('')
  const [actionError, setActionError] = useState<string | null>(null)
  const [downloadFeedback, setDownloadFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(
    null,
  )
  const [copiedCli, setCopiedCli] = useState(false)

  const isMutating =
    approvePlatformMutation.isPending ||
    rejectPlatformMutation.isPending ||
    cancelPlatformMutation.isPending ||
    approveTenantMutation.isPending ||
    rejectTenantMutation.isPending ||
    cancelTenantMutation.isPending

  const isPendingStatus = detail?.status === ApprovalStatus.pending
  const isInitiator = detail !== null && currentAccountId !== null && detail.initiator.account_id === currentAccountId
  const cliCommand = detail ? buildApproveHighRiskCliCommand(detail.approval_id) : ''

  const handleCopyCli = async () => {
    if (!cliCommand || typeof navigator === 'undefined') {
      return
    }
    try {
      await navigator.clipboard.writeText(cliCommand)
      setCopiedCli(true)
      setTimeout(() => {
        setCopiedCli(false)
      }, 2_000)
    } catch {
      // 浏览器禁用剪贴板时静默回退为手动复制
    }
  }

  const invalidateFormulaQueriesIfApplicable = (target: ApprovalDetail) => {
    if (target.action !== ApprovalAction.publish_assessment_formula) {
      return
    }
    const snap = target.target_snapshot as Record<string, unknown>
    const payload = target.payload as Record<string, unknown>
    const schemeId =
      (typeof snap.scheme_id === 'string' && snap.scheme_id) ||
      (typeof payload.scheme_id === 'string' && payload.scheme_id) ||
      null
    const versionId =
      (typeof snap.formula_version_id === 'string' && snap.formula_version_id) ||
      (typeof payload.formula_version_id === 'string' && payload.formula_version_id) ||
      null
    if (schemeId) {
      void queryClient.invalidateQueries({ queryKey: getListAssessmentFormulaVersionsQueryKey(schemeId) })
      if (versionId) {
        void queryClient.invalidateQueries({ queryKey: getGetAssessmentFormulaVersionQueryKey(schemeId, versionId) })
      }
    }
  }

  const handleExecuteDecision = async () => {
    if (!detail || !confirmAction) {
      return
    }
    setActionError(null)
    const trimmedComment = comment.trim()

    try {
      if (confirmAction === 'approve') {
        const res =
          surface === 'platform'
            ? await approvePlatformMutation.mutateAsync({
                approvalId: detail.approval_id,
                data: { version: detail.version, comment: trimmedComment || null },
              })
            : await approveTenantMutation.mutateAsync({
                approvalId: detail.approval_id,
                data: { version: detail.version, comment: trimmedComment || null },
              })
        if (res.status === 200) {
          setConfirmAction(null)
          setComment('')
          const msg =
            res.data.status === ApprovalStatus.failed
              ? `审批已通过但执行失败：${res.data.failure_reason ?? '前置条件未满足'}`
              : '已批准高危审批单并完成执行'
          onChanged(msg, res.data)
          invalidateFormulaQueriesIfApplicable(res.data)
          void detailQuery.refetch()
        }
        return
      }

      if (confirmAction === 'reject') {
        const res =
          surface === 'platform'
            ? await rejectPlatformMutation.mutateAsync({
                approvalId: detail.approval_id,
                data: { version: detail.version, comment: trimmedComment || null },
              })
            : await rejectTenantMutation.mutateAsync({
                approvalId: detail.approval_id,
                data: { version: detail.version, comment: trimmedComment || null },
              })
        if (res.status === 200) {
          setConfirmAction(null)
          setComment('')
          onChanged('已驳回该高危审批单', res.data)
          invalidateFormulaQueriesIfApplicable(res.data)
          void detailQuery.refetch()
        }
        return
      }

      const res =
        surface === 'platform'
          ? await cancelPlatformMutation.mutateAsync({
              approvalId: detail.approval_id,
              data: { version: detail.version },
            })
          : await cancelTenantMutation.mutateAsync({
              approvalId: detail.approval_id,
              data: { version: detail.version },
            })
      if (res.status === 200) {
        setConfirmAction(null)
        setComment('')
        onChanged('已撤回该高危审批单', res.data)
        invalidateFormulaQueriesIfApplicable(res.data)
        void detailQuery.refetch()
      }
    } catch (error) {
      setConfirmAction(null)
      const resolved = resolveApprovalError(error)
      if (resolved === null) {
        return
      }
      setActionError(resolved.message)
      if (resolved.shouldRefresh) {
        void detailQuery.refetch()
        onRefreshNeeded(resolved.message)
      }
    }
  }

  const handleDownloadArchive = async (exportId: string) => {
    setDownloadFeedback(null)
    try {
      const payload = await downloadArchiveMutation.mutateAsync(exportId)
      triggerBrowserBlobDownload(payload.blob, payload.fileName)
      setDownloadFeedback({
        status: 'success',
        message: `已开始下载全量归档文件：${payload.fileName}（本文件仅限一次性下载）`,
      })
      void detailQuery.refetch()
      onRefreshNeeded()
    } catch (error) {
      const resolved = resolveApprovalError(error)
      if (resolved === null) {
        return
      }
      setDownloadFeedback({ status: 'danger', message: resolved.message })
      if (resolved.shouldRefresh) {
        void detailQuery.refetch()
        onRefreshNeeded()
      }
    }
  }

  const exportInfo = detail?.export_download ?? null
  const alreadyDownloaded =
    exportInfo !== null &&
    exportInfo.max_downloads !== null &&
    exportInfo.max_downloads !== undefined &&
    (exportInfo.download_count ?? 0) >= exportInfo.max_downloads

  return (
    <>
      <Modal.Backdrop
        isOpen={approvalId !== null}
        onOpenChange={(open) => {
          if (!open && !isMutating) {
            setActionError(null)
            setDownloadFeedback(null)
            onClose()
          }
        }}
      >
        <Modal.Container placement="center">
          <Modal.Dialog className="w-full max-w-[760px]">
            <Modal.CloseTrigger />
            <Modal.Header className="border-b border-separator pb-3">
              <Modal.Heading className="flex items-center gap-2 text-base font-semibold text-foreground">
                <ShieldAlert className="size-4 shrink-0 text-accent" aria-hidden="true" />
                高危审批单详情
              </Modal.Heading>
            </Modal.Header>

            <Modal.Body className="py-3">
              {detailQuery.isPending ? (
                <div className="flex min-h-56 flex-col items-center justify-center gap-3">
                  <Spinner size="md" />
                  <p className="text-sm text-muted">正在加载审批单详情…</p>
                </div>
              ) : detailQuery.isError || !detail ? (
                <Alert status="danger" role="alert">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>无法加载审批单详情</Alert.Title>
                    <Alert.Description>该审批单可能不存在或当前无权查看，请刷新列表后重试。</Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : (
                <div className="flex flex-col gap-4">
                  <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary px-3.5 py-3">
                    <div className="flex flex-wrap items-center gap-2">
                      <ProChip tone={APPROVAL_STATUS_META[detail.status].tone}>
                        {APPROVAL_STATUS_META[detail.status].label}
                      </ProChip>
                      <ProChip tone={APPROVAL_MODE_META[detail.mode].tone}>
                        {APPROVAL_MODE_META[detail.mode].label}
                      </ProChip>
                      <ProChip tone="default">{APPROVAL_SCOPE_LABELS[detail.scope]}</ProChip>
                    </div>
                    <span className="font-mono text-xs text-muted">{detail.approval_id}</span>
                  </div>

                  {actionError !== null ? (
                    <Alert status="danger" role="alert">
                      <Alert.Indicator />
                      <Alert.Content>
                        <Alert.Description>{actionError}</Alert.Description>
                      </Alert.Content>
                    </Alert>
                  ) : null}

                  <section aria-label="审批模式说明" className="rounded-md border border-separator bg-surface p-3.5">
                    <h3 className="text-xs font-semibold text-foreground">复核模式说明</h3>
                    <p className="mt-1 text-xs leading-5 text-muted">{APPROVAL_MODE_META[detail.mode].description}</p>
                  </section>

                  {isPendingStatus && detail.mode === ApprovalMode.platform_cli_single ? (
                    <Alert status="warning" role="status">
                      <Terminal className="size-4 shrink-0 text-warning-soft-foreground" aria-hidden="true" />
                      <Alert.Content className="flex flex-col gap-2">
                        <Alert.Title>网页端不可审批（单首管命令行复核模式）</Alert.Title>
                        <Alert.Description>
                          请由具备服务器运维权限的复核人在后端目录执行以下命令完成第二层复核：
                        </Alert.Description>
                        <div className="flex items-start justify-between gap-2 rounded-md border border-separator bg-surface px-2.5 py-2">
                          <code
                            data-testid="cli-approval-command"
                            className="font-mono text-xs break-all text-foreground"
                          >
                            {cliCommand}
                          </code>
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            aria-label="复制 CLI 复核命令"
                            onPress={() => {
                              void handleCopyCli()
                            }}
                          >
                            {copiedCli ? (
                              <>
                                <Check className="size-3.5" aria-hidden="true" />
                                已复制
                              </>
                            ) : (
                              <>
                                <Copy className="size-3.5" aria-hidden="true" />
                                复制
                              </>
                            )}
                          </Button>
                        </div>
                      </Alert.Content>
                    </Alert>
                  ) : null}

                  {isPendingStatus && !detail.can_approve && detail.mode !== ApprovalMode.platform_cli_single ? (
                    <Alert status="warning" role="status" data-testid="cannot-approve-notice">
                      <Alert.Indicator />
                      <Alert.Content>
                        <Alert.Title>当前账号不可审批</Alert.Title>
                        <Alert.Description>
                          {resolveCannotApproveReason(detail.cannot_approve_reason)}
                        </Alert.Description>
                      </Alert.Content>
                    </Alert>
                  ) : null}

                  <section aria-label="申请基本信息" className="flex flex-col gap-2">
                    <h3 className="text-sm font-semibold text-foreground">申请详情</h3>
                    <div className="grid grid-cols-1 gap-3 rounded-md border border-separator bg-surface-secondary p-3.5 sm:grid-cols-2">
                      <div>
                        <span className="text-xs text-muted">高危动作</span>
                        <p className="mt-0.5 text-sm font-semibold text-foreground">
                          {APPROVAL_ACTION_LABELS[detail.action]}
                        </p>
                      </div>
                      <div>
                        <span className="text-xs text-muted">操作目标</span>
                        <p className="mt-0.5 text-sm font-medium text-foreground">
                          {formatApprovalTargetSummary(detail)}
                        </p>
                      </div>
                      {detail.tenant_name || detail.tenant_code ? (
                        <div>
                          <span className="text-xs text-muted">所属租户</span>
                          <p className="mt-0.5 text-xs text-foreground">
                            {detail.tenant_name ?? EMPTY_DISPLAY}
                            {detail.tenant_code ? (
                              <span className="ml-1 font-mono text-muted">({detail.tenant_code})</span>
                            ) : null}
                          </p>
                        </div>
                      ) : null}
                      <div>
                        <span className="text-xs text-muted">发起人</span>
                        <p className="mt-0.5 text-xs text-foreground">
                          {detail.initiator.display_name}（
                          <span className="font-mono">{detail.initiator.username}</span>）
                        </p>
                      </div>
                      <div>
                        <span className="text-xs text-muted">发起时间（Asia/Shanghai）</span>
                        <p className="mt-0.5 text-xs text-foreground tabular-nums">
                          {formatDateTime(detail.created_at)}
                        </p>
                      </div>
                      <div>
                        <span className="text-xs text-muted">有效期至</span>
                        <p className="mt-0.5 text-xs text-foreground tabular-nums">
                          {formatDateTime(detail.expires_at)}
                          {isPendingStatus ? (
                            <span className="ml-1.5 text-muted">（{formatRemainingDuration(detail.expires_at)}）</span>
                          ) : null}
                        </p>
                      </div>
                      <div className="sm:col-span-2">
                        <span className="text-xs text-muted">申请原因</span>
                        <p className="mt-0.5 text-xs leading-5 whitespace-pre-wrap text-foreground">{detail.reason}</p>
                      </div>
                    </div>
                  </section>

                  {detail.decided_at || detail.decision_channel || detail.cli_operator ? (
                    <section aria-label="审批决定信息" className="flex flex-col gap-2">
                      <h3 className="text-sm font-semibold text-foreground">复核决定</h3>
                      <div className="grid grid-cols-1 gap-3 rounded-md border border-separator bg-surface-secondary p-3.5 sm:grid-cols-2">
                        <div>
                          <span className="text-xs text-muted">审批渠道</span>
                          <p className="mt-0.5 text-xs font-medium text-foreground">
                            {detail.decision_channel ? APPROVAL_CHANNEL_LABELS[detail.decision_channel] : EMPTY_DISPLAY}
                          </p>
                        </div>
                        <div>
                          <span className="text-xs text-muted">决定时间</span>
                          <p className="mt-0.5 text-xs text-foreground tabular-nums">
                            {formatDateTime(detail.decided_at)}
                          </p>
                        </div>
                        {detail.decided_by ? (
                          <div>
                            <span className="text-xs text-muted">审批人</span>
                            <p className="mt-0.5 text-xs text-foreground">
                              {detail.decided_by.display_name}（
                              <span className="font-mono">{detail.decided_by.username}</span>）
                            </p>
                          </div>
                        ) : null}
                        {detail.cli_operator ? (
                          <>
                            <div>
                              <span className="text-xs text-muted">CLI 复核署名</span>
                              <p className="mt-0.5 text-xs font-medium text-foreground">{detail.cli_operator}</p>
                            </div>
                            <div>
                              <span className="text-xs text-muted">操作系统用户 / 主机</span>
                              <p className="mt-0.5 font-mono text-xs text-foreground">
                                {detail.cli_os_user ?? EMPTY_DISPLAY}@{detail.cli_hostname ?? EMPTY_DISPLAY}
                              </p>
                            </div>
                          </>
                        ) : null}
                        {detail.decision_comment ? (
                          <div className="sm:col-span-2">
                            <span className="text-xs text-muted">复核意见</span>
                            <p className="mt-0.5 text-xs whitespace-pre-wrap text-foreground">
                              {detail.decision_comment}
                            </p>
                          </div>
                        ) : null}
                      </div>
                    </section>
                  ) : null}

                  {detail.status === ApprovalStatus.failed && detail.failure_reason ? (
                    <Alert status="danger" role="alert">
                      <Alert.Indicator />
                      <Alert.Content>
                        <Alert.Title>执行失败原因</Alert.Title>
                        <Alert.Description>{detail.failure_reason}</Alert.Description>
                      </Alert.Content>
                    </Alert>
                  ) : null}

                  {detail.action === ApprovalAction.publish_assessment_formula
                    ? (() => {
                        const snap = detail.target_snapshot as Record<string, unknown>
                        const payload = detail.payload as Record<string, unknown>
                        const schemeName = typeof snap.scheme_name === 'string' ? snap.scheme_name : EMPTY_DISPLAY
                        const schemeCode = typeof snap.scheme_code === 'string' ? snap.scheme_code : ''
                        const effectiveMonth =
                          typeof snap.effective_month === 'string' ? snap.effective_month : EMPTY_DISPLAY
                        const versionNo = typeof snap.version_no === 'number' ? snap.version_no : null
                        const defHash =
                          (typeof snap.definition_hash === 'string' && snap.definition_hash) ||
                          (typeof payload.expected_definition_hash === 'string' && payload.expected_definition_hash) ||
                          null
                        const schemeId =
                          (typeof snap.scheme_id === 'string' && snap.scheme_id) ||
                          (typeof payload.scheme_id === 'string' && payload.scheme_id) ||
                          null
                        const formulaVersionId =
                          (typeof snap.formula_version_id === 'string' && snap.formula_version_id) ||
                          (typeof payload.formula_version_id === 'string' && payload.formula_version_id) ||
                          null

                        return (
                          <section
                            aria-label="考核公式发布快照"
                            data-testid="approval-formula-snapshot"
                            className="flex flex-col gap-2"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <h3 className="text-sm font-semibold text-foreground">考核公式发布快照</h3>
                              {surface === 'tenant' && schemeId && formulaVersionId ? (
                                <Button
                                  type="button"
                                  size="sm"
                                  variant="outline"
                                  onPress={() => {
                                    onClose()
                                    void router.navigate({
                                      to: '/assessment/schemes/$schemeId/versions/$versionId',
                                      params: { schemeId, versionId: formulaVersionId },
                                    })
                                  }}
                                >
                                  <ExternalLink className="size-3.5" aria-hidden="true" />
                                  打开公式工作台
                                </Button>
                              ) : null}
                            </div>
                            <div className="grid grid-cols-1 gap-3 rounded-md border border-separator bg-surface-secondary p-3.5 text-xs sm:grid-cols-2">
                              <div>
                                <span className="text-muted">考核方案</span>
                                <p className="mt-0.5 font-medium text-foreground">
                                  {schemeName}
                                  {schemeCode ? (
                                    <span className="ml-1 font-mono text-muted">({schemeCode})</span>
                                  ) : null}
                                </p>
                              </div>
                              <div>
                                <span className="text-muted">生效月份与公式版本</span>
                                <p className="mt-0.5 font-mono font-medium text-foreground tabular-nums">
                                  {effectiveMonth}
                                  {versionNo !== null ? ` v${formatNumber(versionNo)}` : ''}
                                </p>
                              </div>
                              {defHash ? (
                                <div className="sm:col-span-2">
                                  <span className="text-muted">锁定公式定义摘要（防篡改校验）</span>
                                  <p className="mt-0.5 font-mono text-[11px] break-all text-foreground">{defHash}</p>
                                </div>
                              ) : null}
                            </div>
                          </section>
                        )
                      })()
                    : null}

                  {detail.action === ApprovalAction.tenant_full_export &&
                  detail.status === ApprovalStatus.executed &&
                  exportInfo !== null ? (
                    <section aria-label="全量归档导出下载" className="flex flex-col gap-2">
                      <h3 className="text-sm font-semibold text-foreground">全量归档导出文件（一次性下载）</h3>
                      <div className="flex flex-col gap-3 rounded-md border border-separator bg-surface-secondary p-3.5 text-xs">
                        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                          <div>
                            <span className="text-muted">导出任务状态</span>
                            <p className="mt-0.5 font-medium text-foreground">
                              {EXPORT_DOWNLOAD_STATUS_LABELS[exportInfo.status] ?? exportInfo.status}
                            </p>
                          </div>
                          <div>
                            <span className="text-muted">已下载次数 / 上限</span>
                            <p className="mt-0.5 font-medium text-foreground tabular-nums">
                              {String(exportInfo.download_count ?? 0)} / {String(exportInfo.max_downloads ?? 1)} 次
                            </p>
                          </div>
                          {exportInfo.expires_at ? (
                            <div>
                              <span className="text-muted">文件有效期至</span>
                              <p className="mt-0.5 text-foreground tabular-nums">
                                {formatDateTime(exportInfo.expires_at)}（
                                {formatRemainingDuration(exportInfo.expires_at)}）
                              </p>
                            </div>
                          ) : null}
                          {exportInfo.first_downloaded_at ? (
                            <div>
                              <span className="text-muted">首次下载时间</span>
                              <p className="mt-0.5 text-foreground tabular-nums">
                                {formatDateTime(exportInfo.first_downloaded_at)}
                              </p>
                            </div>
                          ) : null}
                        </div>

                        {downloadFeedback !== null ? (
                          <Alert
                            status={downloadFeedback.status}
                            role={downloadFeedback.status === 'danger' ? 'alert' : 'status'}
                          >
                            <Alert.Indicator />
                            <Alert.Content>
                              <Alert.Description>{downloadFeedback.message}</Alert.Description>
                            </Alert.Content>
                          </Alert>
                        ) : null}

                        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-separator pt-2.5">
                          <span className="text-muted">
                            {alreadyDownloaded
                              ? '该文件已完成一次性下载，不可重复下载。'
                              : isInitiator
                                ? '仅发起人可在有效期内下载一次。'
                                : '仅该审批单的发起人本人可下载此归档文件。'}
                          </span>
                          <div className="flex items-center gap-2">
                            <Button
                              type="button"
                              size="sm"
                              variant="outline"
                              isPending={detailQuery.isFetching}
                              onPress={() => {
                                void detailQuery.refetch()
                              }}
                            >
                              刷新状态
                            </Button>
                            {isInitiator ? (
                              <Button
                                type="button"
                                size="sm"
                                variant="primary"
                                data-testid="archive-export-download-btn"
                                isDisabled={exportInfo.status !== 'ready'}
                                isPending={downloadArchiveMutation.isPending}
                                onPress={() => {
                                  void handleDownloadArchive(exportInfo.export_id)
                                }}
                              >
                                <Download className="size-3.5" aria-hidden="true" />
                                {alreadyDownloaded ? '已下载（再次校验）' : '下载导出文件'}
                              </Button>
                            ) : null}
                          </div>
                        </div>
                      </div>
                    </section>
                  ) : null}
                </div>
              )}
            </Modal.Body>

            <Modal.Footer className="flex flex-wrap items-center justify-between gap-2 border-t border-separator pt-3">
              <div className="flex items-center gap-2">
                {isPendingStatus && isInitiator ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="danger-soft"
                    isDisabled={isMutating}
                    onPress={() => {
                      setActionError(null)
                      setComment('')
                      setConfirmAction('cancel')
                    }}
                  >
                    <Undo2 className="size-3.5" aria-hidden="true" />
                    撤回申请
                  </Button>
                ) : null}
              </div>

              <div className="flex items-center gap-2">
                <Button type="button" size="sm" variant="outline" isDisabled={isMutating} onPress={onClose}>
                  关闭
                </Button>
                {isPendingStatus && detail.can_approve ? (
                  <>
                    <Button
                      type="button"
                      size="sm"
                      variant="danger-soft"
                      isDisabled={isMutating}
                      onPress={() => {
                        setActionError(null)
                        setComment('')
                        setConfirmAction('reject')
                      }}
                    >
                      <XCircle className="size-3.5" aria-hidden="true" />
                      驳回
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="primary"
                      isDisabled={isMutating}
                      onPress={() => {
                        setActionError(null)
                        setComment('')
                        setConfirmAction('approve')
                      }}
                    >
                      <CheckCircle2 className="size-3.5" aria-hidden="true" />
                      批准并执行
                    </Button>
                  </>
                ) : null}
              </div>
            </Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>

      <AlertDialog.Backdrop
        isOpen={confirmAction !== null}
        onOpenChange={(open) => {
          if (!open && !isMutating) {
            setConfirmAction(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px]">
            <AlertDialog.Header>
              <AlertDialog.Icon status={confirmAction === 'approve' ? 'warning' : 'danger'} />
              <AlertDialog.Heading>
                {confirmAction === 'approve'
                  ? '确认批准并执行该高危操作'
                  : confirmAction === 'reject'
                    ? '确认驳回该高危审批单'
                    : '确认撤回该高危审批单'}
              </AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body className="flex flex-col gap-3">
              <p className="text-xs leading-5 text-muted">
                {confirmAction === 'approve'
                  ? '批准后将立即校验全部前置条件并执行对应高危操作，操作结果不可逆，请确认您已完整核对申请信息。'
                  : confirmAction === 'reject'
                    ? '驳回后该高危审批单将终止，如需执行需重新发起申请。'
                    : '撤回后该高危审批单将变为已撤回状态，不可再继续审批。'}
              </p>
              {confirmAction === 'approve' || confirmAction === 'reject' ? (
                <FormField label="审批意见（选填）" htmlFor="approval-decision-comment">
                  <TextArea
                    id="approval-decision-comment"
                    rows={3}
                    value={comment}
                    disabled={isMutating}
                    placeholder="可填写复核意见（最多 200 字）"
                    onChange={(event) => {
                      setComment(event.target.value)
                    }}
                  />
                </FormField>
              ) : null}
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                isDisabled={isMutating}
                onPress={() => {
                  setConfirmAction(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant={confirmAction === 'approve' ? 'primary' : 'danger-soft'}
                isPending={isMutating}
                onPress={() => {
                  void handleExecuteDecision()
                }}
              >
                {confirmAction === 'approve' ? '确认批准' : confirmAction === 'reject' ? '确认驳回' : '确认撤回'}
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </>
  )
}
