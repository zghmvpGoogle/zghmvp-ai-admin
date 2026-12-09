import { Alert, Button, CloseButton, Modal, TextArea } from '@heroui/react'
import { CheckCircle2, Send, ShieldAlert } from 'lucide-react'
import { useId, useState } from 'react'

import type { ApprovalDetail, AssessmentFormulaVersionItem, AssessmentSchemeItem } from '@/api/generated/model'
import { FormField } from '@/components/common/FormField'
import { ProChip } from '@/components/common/ProChip'
import { useRequestAssessmentFormulaPublish } from '@/features/assessments/hooks'
import { resolveAssessmentActionError } from '@/features/assessments/utils/assessment-helpers'
import { formatNumber } from '@/lib/format'

export interface AssessmentPublishApprovalModalProps {
  isOpen: boolean
  scheme: AssessmentSchemeItem
  version: AssessmentFormulaVersionItem
  confirmedMetricCount: number
  onClose: () => void
  onSubmitted: (approval: ApprovalDetail) => void
  onRefreshNeeded: () => void
}

const MAX_REASON_LENGTH = 200

function PublishApprovalModalBody({
  scheme,
  version,
  confirmedMetricCount,
  onClose,
  onSubmitted,
  onRefreshNeeded,
}: Omit<AssessmentPublishApprovalModalProps, 'isOpen'>) {
  const reasonFieldId = useId()
  const [reason, setReason] = useState<string>('')
  const [formError, setFormError] = useState<string | null>(null)

  const requestPublishMutation = useRequestAssessmentFormulaPublish()
  const isSubmitting = requestPublishMutation.isPending
  const trimmedLength = reason.trim().length

  const handleSubmit = async () => {
    setFormError(null)
    const trimmed = reason.trim()
    if (!trimmed) {
      setFormError('请填写申请发布原因（1–200 字），便于第二复核人核验。')
      return
    }
    if (trimmed.length > MAX_REASON_LENGTH) {
      setFormError(`申请发布原因不能超过 ${formatNumber(MAX_REASON_LENGTH)} 字。`)
      return
    }

    try {
      const res = await requestPublishMutation.mutateAsync({
        schemeId: scheme.id,
        versionId: version.id,
        data: {
          expected_row_version: version.row_version,
          reason: trimmed,
        },
      })
      if (res.status === 201) {
        onSubmitted(res.data)
      }
    } catch (error) {
      const resolved = resolveAssessmentActionError(error, {
        expectedVersion: version.row_version,
        context: 'publish',
      })
      if (resolved) {
        setFormError(resolved.message)
        if (resolved.shouldRefresh) {
          onRefreshNeeded()
        }
      }
    }
  }

  return (
    <>
      <Modal.Header className="flex shrink-0 items-center justify-between border-b border-separator px-5 py-3.5">
        <div className="flex items-center gap-2">
          <Send className="size-4 text-accent" aria-hidden="true" />
          <Modal.Heading className="text-sm font-semibold text-foreground">发起考核公式发布审批</Modal.Heading>
        </div>
        <CloseButton aria-label="关闭发起发布审批弹窗" isDisabled={isSubmitting} onPress={onClose} />
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain px-5 py-4">
        <div className="rounded-md border border-separator bg-surface-secondary p-3.5">
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-semibold text-foreground">即将锁定的发布快照</span>
            <ProChip tone="success" className="tabular-nums">
              <CheckCircle2 className="mr-1 inline size-3" aria-hidden="true" />
              {formatNumber(confirmedMetricCount)} 项指标已确认 · 试算通过
            </ProChip>
          </div>
          <dl className="grid grid-cols-1 gap-x-4 gap-y-2 text-xs sm:grid-cols-2">
            <div className="min-w-0">
              <dt className="text-muted">所属考核方案</dt>
              <dd className="mt-0.5 font-medium break-words text-foreground">
                {scheme.name}（<span className="font-mono text-muted">{scheme.code}</span>）
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="text-muted">生效月份与版本</dt>
              <dd className="mt-0.5 font-mono font-medium text-foreground tabular-nums">
                {version.effective_month} v{formatNumber(version.version_no)}（r{formatNumber(version.row_version)}）
              </dd>
            </div>
            {version.definition_hash ? (
              <div className="min-w-0 sm:col-span-2">
                <dt className="text-muted">公式定义防篡改摘要（SHA-256）</dt>
                <dd className="mt-0.5 font-mono text-[11px] break-all text-foreground">{version.definition_hash}</dd>
              </div>
            ) : null}
          </dl>
        </div>

        <Alert status="accent">
          <ShieldAlert className="size-4 shrink-0 text-accent-soft-foreground" aria-hidden="true" />
          <Alert.Content>
            <Alert.Title className="text-xs font-semibold">高危双人复核与职责分离说明</Alert.Title>
            <Alert.Description className="text-xs leading-relaxed">
              提交后该公式版本将立即锁定为「审批中」，不可再编辑或修改。审批单须由另一名满足 24
              小时独立性要求的可用租户管理员在「高危审批中心」复核批准（严禁自审）；批准后同月既有已发布版本将自动流转为「已被替代」。
            </Alert.Description>
          </Alert.Content>
        </Alert>

        {formError ? (
          <div role="alert">
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Description className="text-xs">{formError}</Alert.Description>
              </Alert.Content>
            </Alert>
          </div>
        ) : null}

        <FormField
          htmlFor={reasonFieldId}
          label="申请发布原因"
          required
          description={`说明本月公式调整要点与试算核验情况（${formatNumber(trimmedLength)} / ${formatNumber(MAX_REASON_LENGTH)} 字）`}
        >
          <TextArea
            id={reasonFieldId}
            aria-label="申请发布原因"
            rows={4}
            maxLength={MAX_REASON_LENGTH}
            value={reason}
            disabled={isSubmitting}
            placeholder="例如：12 月销售考核指标已对照原文逐条确认，并通过 5 名代表员工标准答案试算，申请双人复核发布。"
            onChange={(event) => {
              setReason(event.target.value)
              setFormError(null)
            }}
          />
        </FormField>
      </Modal.Body>

      <Modal.Footer className="flex shrink-0 items-center justify-end gap-2 border-t border-separator px-5 py-3">
        <Button type="button" size="sm" variant="outline" isDisabled={isSubmitting} onPress={onClose}>
          取消
        </Button>
        <Button
          type="button"
          size="sm"
          variant="primary"
          isPending={isSubmitting}
          onPress={() => {
            void handleSubmit()
          }}
        >
          <Send className="size-3.5" aria-hidden="true" />
          提交发布审批
        </Button>
      </Modal.Footer>
    </>
  )
}

export function AssessmentPublishApprovalModal({ isOpen, ...rest }: AssessmentPublishApprovalModalProps) {
  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) {
          rest.onClose()
        }
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[600px] flex-col overflow-hidden rounded-lg p-0">
          {isOpen ? <PublishApprovalModalBody {...rest} /> : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
