import { Alert, Button, Input, Modal } from '@heroui/react'
import { ClipboardCheck } from 'lucide-react'
import { useState } from 'react'

import type { AccessReviewCampaignDetail } from '@/api/generated/model'
import { FormField } from '@/components/common/FormField'
import { buildDefaultQuarterPeriodCode, resolveAccessReviewError } from '@/features/access-reviews/constants'
import { useCreateAccessReviewCampaign } from '@/features/access-reviews/hooks'

export interface CreateAccessReviewModalProps {
  isOpen: boolean
  onClose: () => void
  onCreated: (campaign: AccessReviewCampaignDetail) => void
}

function CreateAccessReviewModalContent({ onClose, onCreated }: Omit<CreateAccessReviewModalProps, 'isOpen'>) {
  const defaultPeriod = buildDefaultQuarterPeriodCode()
  const [periodCode, setPeriodCode] = useState(defaultPeriod)
  const [title, setTitle] = useState(`${defaultPeriod} 权限复核`)
  const [fieldErrors, setFieldErrors] = useState<{ period_code?: string; title?: string }>({})
  const [submitError, setSubmitError] = useState<string | null>(null)

  const createMutation = useCreateAccessReviewCampaign()
  const isSubmitting = createMutation.isPending

  const handleSubmit = async () => {
    const trimmedPeriod = periodCode.trim()
    const trimmedTitle = title.trim()
    const nextErrors: { period_code?: string; title?: string } = {}
    if (!trimmedPeriod) {
      nextErrors.period_code = '请填写复核周期编码'
    } else if (trimmedPeriod.length > 32) {
      nextErrors.period_code = '复核周期编码最多 32 个字符'
    }
    if (!trimmedTitle) {
      nextErrors.title = '请填写复核批次标题'
    } else if (trimmedTitle.length > 120) {
      nextErrors.title = '复核批次标题最多 120 个字符'
    }

    if (Object.keys(nextErrors).length > 0) {
      setFieldErrors(nextErrors)
      return
    }

    setFieldErrors({})
    setSubmitError(null)
    try {
      const response = await createMutation.mutateAsync({
        data: {
          period_code: trimmedPeriod,
          title: trimmedTitle,
        },
      })
      if (response.status === 201) {
        onCreated(response.data)
      }
    } catch (error) {
      setSubmitError(resolveAccessReviewError(error, '发起权限复核批次失败，请稍后重试'))
    }
  }

  return (
    <>
      <Modal.Header className="shrink-0">
        <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
          <ClipboardCheck className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <Modal.Heading>发起权限复核批次</Modal.Heading>
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain">
        <p className="text-xs leading-relaxed text-muted">
          发起后将自动快照当前生效的角色授权、用户组成员与未过期直接授权，并向管辖范围内的复核负责人发送站内提醒。若本租户当前仅剩一名可用租户管理员，其内置管理员角色将自动保底保留。
        </p>

        {submitError ? (
          <div role="alert">
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Description>{submitError}</Alert.Description>
              </Alert.Content>
            </Alert>
          </div>
        ) : null}

        <FormField
          htmlFor="access-review-period-code"
          label="复核周期编码"
          required
          description="建议使用季度编码（如 2026-Q4）或专项编码（如 2026-Q4-专项），最多 32 字符"
          error={fieldErrors.period_code}
        >
          <Input
            id="access-review-period-code"
            value={periodCode}
            disabled={isSubmitting}
            maxLength={32}
            placeholder="例如：2026-Q4"
            onChange={(event) => {
              setPeriodCode(event.target.value)
              setFieldErrors((prev) => ({ ...prev, period_code: undefined }))
            }}
          />
        </FormField>

        <FormField
          htmlFor="access-review-title"
          label="复核批次标题"
          required
          description="用于在批次清单与站内提醒通知中展示，最多 120 字符"
          error={fieldErrors.title}
        >
          <Input
            id="access-review-title"
            value={title}
            disabled={isSubmitting}
            maxLength={120}
            placeholder="例如：2026 年第四季度例行权限复核"
            onChange={(event) => {
              setTitle(event.target.value)
              setFieldErrors((prev) => ({ ...prev, title: undefined }))
            }}
          />
        </FormField>
      </Modal.Body>

      <Modal.Footer className="shrink-0">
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
          立即发起复核
        </Button>
      </Modal.Footer>
    </>
  )
}

export function CreateAccessReviewModal(props: CreateAccessReviewModalProps) {
  const { isOpen, onClose } = props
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
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[560px] flex-col overflow-hidden rounded-lg">
          {isOpen ? <CreateAccessReviewModalContent {...props} /> : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
