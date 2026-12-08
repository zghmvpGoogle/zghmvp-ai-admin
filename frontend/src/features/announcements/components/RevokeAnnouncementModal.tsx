import { Alert, Button, Modal, TextArea } from '@heroui/react'
import { AlertTriangle } from 'lucide-react'
import { useState } from 'react'

import { type AnnouncementsWorkspace } from '@/features/announcements/constants'
import { useRevokeAnnouncementMutation } from '@/features/announcements/hooks'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'

export interface RevokeAnnouncementModalProps {
  workspace: AnnouncementsWorkspace
  announcementId: string | null
  announcementTitle: string
  isOpen: boolean
  onClose: () => void
  onRevoked: (message: string) => void
}

export function RevokeAnnouncementModal({
  workspace,
  announcementId,
  announcementTitle,
  isOpen,
  onClose,
  onRevoked,
}: RevokeAnnouncementModalProps) {
  const [reason, setReason] = useState('')
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const revokeMutation = useRevokeAnnouncementMutation(workspace)

  const trimmedReason = reason.trim()
  const isValid = trimmedReason.length >= 1 && trimmedReason.length <= 200

  const handleConfirm = async () => {
    if (!announcementId || !isValid) {
      setErrorMessage('请填写 1–200 字的撤回原因')
      return
    }
    setErrorMessage(null)
    try {
      await revokeMutation.mutateAsync({
        announcementId,
        payload: { reason: trimmedReason },
      })
      onRevoked(`已撤回公告「${announcementTitle}」`)
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }
      if (error instanceof ApiError) {
        setErrorMessage(error.response.message || '撤回公告失败，请刷新后重试')
      } else {
        setErrorMessage('网络异常，撤回公告失败')
      }
    }
  }

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      isDismissable={!revokeMutation.isPending}
      isKeyboardDismissDisabled={revokeMutation.isPending}
      onOpenChange={(open) => {
        if (!open && !revokeMutation.isPending) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[480px] rounded-lg">
          <Modal.Header className="flex flex-row items-center gap-2 border-b border-separator pb-3">
            <span
              aria-hidden="true"
              className="flex size-8 shrink-0 items-center justify-center rounded-md bg-danger-soft text-danger-soft-foreground"
            >
              <AlertTriangle className="size-4" />
            </span>
            <div className="min-w-0 flex-1">
              <Modal.Heading className="text-base font-semibold text-foreground">撤回公告</Modal.Heading>
            </div>
          </Modal.Header>
          <Modal.Body className="flex flex-col gap-3 py-4">
            <p className="text-sm leading-6 text-foreground">
              确定要撤回公告「<span className="font-semibold">{announcementTitle}</span>」吗？
            </p>
            <p className="text-xs leading-5 text-muted">
              撤回后，尚未确认的收件人遮罩与横幅将立即解除，强制门禁同步放行；已产生的阅读与确认记录将予以保留。
            </p>

            {errorMessage !== null ? (
              <Alert status="danger" role="alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>{errorMessage}</Alert.Title>
                </Alert.Content>
              </Alert>
            ) : null}

            <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground">
              <span>
                撤回原因 <span className="text-danger">*</span>
              </span>
              <TextArea
                aria-label="撤回原因"
                placeholder="请说明撤回该公告的原因（必填，1–200 字）"
                rows={3}
                maxLength={200}
                value={reason}
                onChange={(event) => {
                  setReason(event.target.value)
                  if (errorMessage) {
                    setErrorMessage(null)
                  }
                }}
              />
              <span className="text-right text-[11px] font-normal text-muted tabular-nums">
                {trimmedReason.length} / 200
              </span>
            </label>
          </Modal.Body>
          <Modal.Footer className="border-t border-separator pt-3">
            <Button variant="outline" size="sm" isDisabled={revokeMutation.isPending} onPress={onClose}>
              取消
            </Button>
            <Button
              variant="danger"
              size="sm"
              isDisabled={!isValid}
              isPending={revokeMutation.isPending}
              onPress={() => {
                void handleConfirm()
              }}
            >
              确认撤回
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
