import { ApprovalAction, ApprovalChannel, ApprovalMode, ApprovalScope, ApprovalStatus } from '@/api/generated/model'
import type { ProChipColor } from '@/components/common/ProChip'

export const APPROVAL_PERMISSIONS = {
  platformRead: 'platform:approval:read',
  platformBanAccount: 'platform:account:ban',
  platformDeleteTenant: 'platform:tenant:delete',
  tenantRead: 'approval:request:read',
  tenantExport: 'user:employee:export',
} as const

export const APPROVALS_DEFAULT_PAGE = 1
export const APPROVALS_DEFAULT_PAGE_SIZE = 20
export const APPROVALS_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

export const APPROVAL_ACTION_LABELS: Readonly<Record<ApprovalAction, string>> = {
  [ApprovalAction.ban_platform_account]: '封禁平台账号',
  [ApprovalAction.delete_tenant]: '删除已停用租户',
  [ApprovalAction.grant_tenant_admin]: '授予租户管理员',
  [ApprovalAction.tenant_full_export]: '租户全量归档导出',
  [ApprovalAction.publish_assessment_formula]: '发布考核公式',
}

export const APPROVAL_SCOPE_LABELS: Readonly<Record<ApprovalScope, string>> = {
  [ApprovalScope.platform]: '平台一级',
  [ApprovalScope.tenant]: '租户级',
}

export const APPROVAL_MODE_META: Readonly<
  Record<ApprovalMode, { label: string; tone: ProChipColor; description: string }>
> = {
  [ApprovalMode.platform_web_dual]: {
    label: '平台双人网页复核',
    tone: 'accent',
    description: '发起时平台存在多名可用平台管理员，须由另一名满足 24 小时独立性要求的平台管理员在网页端复核。',
  },
  [ApprovalMode.platform_cli_single]: {
    label: '单首管命令行复核',
    tone: 'warning',
    description:
      '发起时平台仅存 1 名可用平台管理员，网页端不可审批；须由具备服务器运维权限的复核人执行 CLI 命令完成第二层复核。',
  },
  [ApprovalMode.tenant_dual]: {
    label: '租户双人复核',
    tone: 'accent',
    description: '本租户存在多名可用租户管理员，须由另一名满足 24 小时独立性要求的租户管理员在租户审批中心复核。',
  },
  [ApprovalMode.tenant_cross_platform]: {
    label: '跨层级平台复核',
    tone: 'warning',
    description:
      '发起时本租户仅存 1 名可用租户管理员，此补位申请须由另一名可用平台管理员在平台高危审批中心跨层级复核。',
  },
}

export const APPROVAL_STATUS_META: Readonly<Record<ApprovalStatus, { label: string; tone: ProChipColor }>> = {
  [ApprovalStatus.pending]: { label: '待审批', tone: 'warning' },
  [ApprovalStatus.executed]: { label: '已执行', tone: 'success' },
  [ApprovalStatus.rejected]: { label: '已驳回', tone: 'danger' },
  [ApprovalStatus.cancelled]: { label: '已撤回', tone: 'default' },
  [ApprovalStatus.expired]: { label: '已过期', tone: 'default' },
  [ApprovalStatus.failed]: { label: '执行失败', tone: 'danger' },
}

export const APPROVAL_CHANNEL_LABELS: Readonly<Record<ApprovalChannel, string>> = {
  [ApprovalChannel.web]: '网页端复核',
  [ApprovalChannel.cli]: '服务器命令复核',
}

export const CANNOT_APPROVE_REASON_LABELS: Readonly<Record<string, string>> = {
  same_account: '严禁自审：发起人不得审批自己提交的高危申请，请由其他管理员复核。',
  enabled_by_initiator: '不满足 24 小时独立性要求：发起人在窗口期内曾启用过您的账号或成员关系，不可复核此单。',
  password_reset_by_initiator: '不满足 24 小时独立性要求：发起人在窗口期内曾重置过您的密码，不可复核此单。',
  cli_required: '网页端不可审批：该单锁定为单首管命令行复核模式，请使用下方服务器命令完成复核。',
  platform_review_required: '当前为跨层级补位审批单，仅允许由另一名平台管理员在平台高危审批中心复核。',
  not_eligible_approver: '当前账号不具备该审批单要求的复核管理员资格。',
  expired: '该审批单已超过有效期，无法继续审批。',
  not_pending: '该审批单已结束，不可重复处理。',
}

export const EXPORT_DOWNLOAD_STATUS_LABELS: Readonly<Record<string, string>> = {
  queued: '排队生成中',
  running: '后台生成中',
  ready: '已就绪（可下载）',
  empty: '无可导出记录',
  failed: '生成失败',
  expired: '文件已过期',
}

export function buildApproveHighRiskCliCommand(approvalId: string): string {
  return `uv run python -m app.cli platform approve-high-risk ${approvalId} --operator "<执行人姓名>" --reason "<复核原因>"`
}
