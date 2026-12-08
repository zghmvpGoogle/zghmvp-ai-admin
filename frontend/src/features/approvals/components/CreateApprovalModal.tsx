import { Alert, Button, Modal, TextArea } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import { ShieldAlert } from 'lucide-react'
import { useState } from 'react'

import { PlatformApprovalActionInput, TenantApprovalActionInput, type ApprovalDetail } from '@/api/generated/model'
import { FormField } from '@/components/common/FormField'
import { ProChip } from '@/components/common/ProChip'
import { APPROVAL_MODE_META } from '@/features/approvals/constants'
import { useCreatePlatformApproval, useCreateTenantApproval } from '@/features/approvals/hooks'
import { resolveApprovalError } from '@/features/approvals/utils/approval-helpers'

export type CreateApprovalTarget =
  | {
      surface: 'platform'
      action: typeof PlatformApprovalActionInput.ban_platform_account
      targetId: string
      targetLabel: string
    }
  | {
      surface: 'platform'
      action: typeof PlatformApprovalActionInput.delete_tenant
      targetId: string
      targetLabel: string
    }
  | {
      surface: 'tenant'
      action: typeof TenantApprovalActionInput.grant_tenant_admin
      employeeId: string
      targetLabel: string
    }
  | {
      surface: 'tenant'
      action: typeof TenantApprovalActionInput.tenant_full_export
      dataSource: string
      targetLabel: string
    }

export interface CreateApprovalModalProps {
  target: CreateApprovalTarget | null
  onClose: () => void
  onCreated?: (approval: ApprovalDetail) => void
}

function getModalCopy(target: CreateApprovalTarget): {
  heading: string
  description: string
  actionLabel: string
  placeholder: string
  isDanger: boolean
} {
  switch (target.action) {
    case PlatformApprovalActionInput.ban_platform_account:
      return {
        heading: '发起封禁平台账号审批',
        description: '封禁平台账号属于平台一级高危操作，审批通过后将立即撤销该账号的全部会话并阻止登录。',
        actionLabel: '提交封禁审批',
        placeholder: '请说明封禁该平台账号的具体原因（1–200 字）',
        isDanger: true,
      }
    case PlatformApprovalActionInput.delete_tenant:
      return {
        heading: '发起删除租户审批',
        description: '删除已停用租户属于平台一级高危操作，审批通过后将永久删除该租户物理数据库并清理成员关系。',
        actionLabel: '提交删除审批',
        placeholder: '请说明删除该已停用租户的具体原因（1–200 字）',
        isDanger: true,
      }
    case TenantApprovalActionInput.grant_tenant_admin:
      return {
        heading: '发起授予租户管理员审批',
        description:
          '授予租户管理员属于高危操作，须经双人复核（单租户管理员状态将由平台管理员跨层级复核）通过后方可生效。',
        actionLabel: '提交授权审批',
        placeholder: '请说明授予该员工租户管理员角色的原因（1–200 字）',
        isDanger: false,
      }
    case TenantApprovalActionInput.tenant_full_export:
      return {
        heading: '发起租户全量归档导出审批',
        description: '全量归档导出须经另一名租户管理员复核通过后由后台异步生成，且仅限发起人在有效期内下载一次。',
        actionLabel: '提交全量导出审批',
        placeholder: '请说明申请全量归档导出的业务原因（1–200 字）',
        isDanger: false,
      }
  }
}

export function CreateApprovalModal({ target, onClose, onCreated }: CreateApprovalModalProps) {
  const router = useRouter({ warn: false })
  const createPlatformMutation = useCreatePlatformApproval()
  const createTenantMutation = useCreateTenantApproval()

  const [reason, setReason] = useState('')
  const [fieldError, setFieldError] = useState<string | null>(null)
  const [submitError, setSubmitError] = useState<string | null>(null)
  const [createdApproval, setCreatedApproval] = useState<ApprovalDetail | null>(null)

  if (target === null) {
    return null
  }

  const copy = getModalCopy(target)
  const isPending = createPlatformMutation.isPending || createTenantMutation.isPending
  const approvalsRoute = target.surface === 'platform' ? '/platform/approvals' : '/system/approvals'

  const handleClose = () => {
    if (isPending) {
      return
    }
    setReason('')
    setFieldError(null)
    setSubmitError(null)
    setCreatedApproval(null)
    onClose()
  }

  const handleSubmit = async () => {
    const trimmed = reason.trim()
    if (trimmed.length === 0 || trimmed.length > 200) {
      setFieldError('请填写 1–200 个字符的申请原因')
      return
    }
    setFieldError(null)
    setSubmitError(null)

    try {
      if (target.surface === 'platform') {
        const res = await createPlatformMutation.mutateAsync({
          data: {
            action: target.action,
            target_id: target.targetId,
            reason: trimmed,
          },
        })
        if (res.status === 201) {
          setCreatedApproval(res.data)
          onCreated?.(res.data)
        }
        return
      }

      const res = await createTenantMutation.mutateAsync({
        data:
          target.action === TenantApprovalActionInput.grant_tenant_admin
            ? {
                action: TenantApprovalActionInput.grant_tenant_admin,
                employee_id: target.employeeId,
                reason: trimmed,
              }
            : {
                action: TenantApprovalActionInput.tenant_full_export,
                data_source: target.dataSource,
                reason: trimmed,
              },
      })
      if (res.status === 201) {
        setCreatedApproval(res.data)
        onCreated?.(res.data)
      }
    } catch (error) {
      const resolved = resolveApprovalError(error)
      if (resolved !== null) {
        setSubmitError(resolved.message)
      }
    }
  }

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open) {
          handleClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[480px]">
          <Modal.CloseTrigger />
          <Modal.Header>
            <Modal.Icon
              className={
                copy.isDanger
                  ? 'bg-danger-soft text-danger-soft-foreground'
                  : 'bg-warning-soft text-warning-soft-foreground'
              }
            >
              <ShieldAlert className="size-5" aria-hidden="true" />
            </Modal.Icon>
            <Modal.Heading>{copy.heading}</Modal.Heading>
          </Modal.Header>

          <Modal.Body className="flex flex-col gap-3.5">
            {createdApproval !== null ? (
              <div className="flex flex-col gap-3">
                <Alert status="success" role="status">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>高危审批单已提交</Alert.Title>
                    <Alert.Description>
                      审批单编号：<span className="font-mono">{createdApproval.approval_id}</span>
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
                <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface-secondary p-3 text-xs">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-muted">复核模式</span>
                    <ProChip tone={APPROVAL_MODE_META[createdApproval.mode].tone}>
                      {APPROVAL_MODE_META[createdApproval.mode].label}
                    </ProChip>
                  </div>
                  <p className="leading-5 text-muted">{APPROVAL_MODE_META[createdApproval.mode].description}</p>
                </div>
              </div>
            ) : (
              <>
                <p className="text-xs leading-5 text-muted">{copy.description}</p>

                <div className="flex items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs">
                  <span className="text-muted">操作目标</span>
                  <span className="font-medium text-foreground">{target.targetLabel}</span>
                </div>

                {submitError !== null ? (
                  <Alert status="danger" role="alert">
                    <Alert.Indicator />
                    <Alert.Content>
                      <Alert.Description>{submitError}</Alert.Description>
                    </Alert.Content>
                  </Alert>
                ) : null}

                <FormField label="申请原因" htmlFor="create-approval-reason" required error={fieldError ?? undefined}>
                  <TextArea
                    id="create-approval-reason"
                    rows={3}
                    value={reason}
                    disabled={isPending}
                    placeholder={copy.placeholder}
                    onChange={(event) => {
                      setReason(event.target.value)
                      if (fieldError) {
                        setFieldError(null)
                      }
                    }}
                  />
                </FormField>
              </>
            )}
          </Modal.Body>

          <Modal.Footer>
            {createdApproval !== null ? (
              <>
                <Button type="button" size="sm" variant="outline" onPress={handleClose}>
                  留在当前页
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="primary"
                  onPress={() => {
                    handleClose()
                    if (typeof router.navigate === 'function') {
                      void router.navigate({ href: approvalsRoute })
                    }
                  }}
                >
                  前往高危审批中心
                </Button>
              </>
            ) : (
              <>
                <Button type="button" size="sm" variant="outline" isDisabled={isPending} onPress={handleClose}>
                  取消
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant={copy.isDanger ? 'danger-soft' : 'primary'}
                  isPending={isPending}
                  onPress={() => {
                    void handleSubmit()
                  }}
                >
                  {copy.actionLabel}
                </Button>
              </>
            )}
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
