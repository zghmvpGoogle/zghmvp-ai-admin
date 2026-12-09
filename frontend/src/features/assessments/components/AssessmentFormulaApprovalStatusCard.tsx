import { Alert, Button, Card } from '@heroui/react'
import { ExternalLink, ShieldAlert } from 'lucide-react'

import {
  ApprovalStatus,
  AssessmentFormulaVersionStatus,
  type ApprovalDetail,
  type ApprovalListItem,
  type AssessmentFormulaVersionItem,
} from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { APPROVAL_MODE_META, APPROVAL_STATUS_META } from '@/features/approvals/constants'
import { resolveCannotApproveReason } from '@/features/approvals/utils/approval-helpers'
import { EMPTY_DISPLAY, formatDateTime, formatRemainingDuration } from '@/lib/format'

export interface AssessmentFormulaApprovalStatusCardProps {
  version: AssessmentFormulaVersionItem
  approvalDetail: ApprovalDetail | null
  approvalFallbackItem: ApprovalListItem | null
  canReadApprovals: boolean
  onOpenApprovalCenter: (approvalId?: string | null) => void
}

export function AssessmentFormulaApprovalStatusCard({
  version,
  approvalDetail,
  approvalFallbackItem,
  canReadApprovals,
  onOpenApprovalCenter,
}: AssessmentFormulaApprovalStatusCardProps) {
  const approval = approvalDetail ?? approvalFallbackItem
  const linkedApprovalId = version.pending_approval_id ?? version.published_approval_id ?? approval?.approval_id ?? null

  const shouldRender =
    version.status === AssessmentFormulaVersionStatus.pending_approval ||
    version.status === AssessmentFormulaVersionStatus.published ||
    version.status === AssessmentFormulaVersionStatus.superseded ||
    approval !== null

  if (!shouldRender) {
    return null
  }

  const approvalStatus = approval?.status ?? null
  const statusMeta = approvalStatus ? APPROVAL_STATUS_META[approvalStatus] : null
  const modeMeta = approval ? APPROVAL_MODE_META[approval.mode] : null
  const isPendingApproval = approvalStatus === ApprovalStatus.pending
  const decidedBy = approvalDetail?.decided_by ?? null
  const decidedAt = approvalDetail?.decided_at ?? null
  const decisionComment = approvalDetail?.decision_comment ?? null
  const failureReason = approvalDetail?.failure_reason ?? null

  return (
    <Card className="rounded-lg border border-separator bg-surface p-4" data-testid="formula-approval-status-card">
      <div className="flex flex-col gap-3">
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
          <div className="flex flex-wrap items-center gap-2">
            <ShieldAlert className="size-4 text-accent" aria-hidden="true" />
            <span className="text-sm font-semibold text-foreground">发布审批状态</span>
            {statusMeta ? (
              <ProChip tone={statusMeta.tone}>{statusMeta.label}</ProChip>
            ) : version.status === AssessmentFormulaVersionStatus.pending_approval ? (
              <ProChip tone="warning">待审批</ProChip>
            ) : version.status === AssessmentFormulaVersionStatus.published ? (
              <ProChip tone="success">已审批发布</ProChip>
            ) : version.status === AssessmentFormulaVersionStatus.superseded ? (
              <ProChip tone="default">已发布（已被新版本替代）</ProChip>
            ) : null}
            {modeMeta ? <ProChip tone={modeMeta.tone}>{modeMeta.label}</ProChip> : null}
            {isPendingApproval && approval?.can_approve ? <ProChip tone="accent">当前账号可复核</ProChip> : null}
          </div>

          {canReadApprovals ? (
            <Button
              type="button"
              size="sm"
              variant={isPendingApproval && approval?.can_approve ? 'primary' : 'outline'}
              onPress={() => {
                onOpenApprovalCenter(linkedApprovalId)
              }}
            >
              <ExternalLink className="size-3.5" aria-hidden="true" />
              {isPendingApproval && approval?.can_approve ? '前往审批中心复核' : '前往审批中心查看'}
            </Button>
          ) : null}
        </div>

        {approval ? (
          <dl className="grid grid-cols-1 gap-x-6 gap-y-2 rounded-md border border-separator bg-surface-secondary px-3.5 py-3 text-xs sm:grid-cols-2 lg:grid-cols-4">
            <div className="min-w-0">
              <dt className="text-muted">发起人</dt>
              <dd className="mt-0.5 font-medium text-foreground">
                {approval.initiator.display_name}（
                <span className="font-mono text-muted">{approval.initiator.username}</span>）
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="text-muted">发起时间</dt>
              <dd className="mt-0.5 text-foreground tabular-nums">{formatDateTime(approval.created_at)}</dd>
            </div>
            {decidedBy || version.published_at ? (
              <div className="min-w-0">
                <dt className="text-muted">复核审批人</dt>
                <dd className="mt-0.5 font-medium text-foreground">
                  {decidedBy ? (
                    <>
                      {decidedBy.display_name}（<span className="font-mono text-muted">{decidedBy.username}</span>）
                    </>
                  ) : (
                    EMPTY_DISPLAY
                  )}
                </dd>
              </div>
            ) : (
              <div className="min-w-0">
                <dt className="text-muted">审批有效期至</dt>
                <dd className="mt-0.5 text-foreground tabular-nums">
                  {formatDateTime(approval.expires_at)}
                  {isPendingApproval ? (
                    <span className="ml-1 text-muted">（{formatRemainingDuration(approval.expires_at)}）</span>
                  ) : null}
                </dd>
              </div>
            )}
            <div className="min-w-0">
              <dt className="text-muted">{version.published_at ? '发布生效时间' : '复核时间'}</dt>
              <dd className="mt-0.5 text-foreground tabular-nums">
                {formatDateTime(version.published_at ?? decidedAt, { emptyText: EMPTY_DISPLAY })}
              </dd>
            </div>
            {decisionComment ? (
              <div className="min-w-0 sm:col-span-2 lg:col-span-4">
                <dt className="text-muted">复核意见</dt>
                <dd className="mt-0.5 whitespace-pre-wrap text-foreground">{decisionComment}</dd>
              </div>
            ) : null}
          </dl>
        ) : (
          <p className="text-xs text-muted">
            {version.status === AssessmentFormulaVersionStatus.pending_approval
              ? '该公式版本已提交至租户高危审批中心等待第二名可用租户管理员复核；如需查看审批详情请联系具备审批查看权限的管理员。'
              : `该公式版本已于 ${formatDateTime(version.published_at, { emptyText: EMPTY_DISPLAY })} 经高危双人审批发布。`}
          </p>
        )}

        {isPendingApproval && approval && !approval.can_approve ? (
          <Alert status="warning" role="status">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title className="text-xs font-semibold">独立性复核限制</Alert.Title>
              <Alert.Description className="text-xs">
                {resolveCannotApproveReason(approval.cannot_approve_reason)}
              </Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}

        {approvalStatus === ApprovalStatus.rejected ? (
          <Alert status="danger" role="status">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title className="text-xs font-semibold">最近一次发布审批已被驳回</Alert.Title>
              <Alert.Description className="text-xs">
                公式版本已自动解锁，可按复核意见调整指标、重新确认并试算后再次发起发布审批。
              </Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}

        {approvalStatus === ApprovalStatus.failed && failureReason ? (
          <Alert status="danger" role="alert">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title className="text-xs font-semibold">发布审批执行失败</Alert.Title>
              <Alert.Description className="text-xs">{failureReason}</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}
      </div>
    </Card>
  )
}
