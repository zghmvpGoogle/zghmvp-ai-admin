import { Button, Modal } from '@heroui/react'
import { KeyRound } from 'lucide-react'

import { ChangePasswordForm } from '@/features/session/components/ChangePasswordForm'
import { setPendingProfileNotice } from '@/features/profile/utils/flash'
import type { SessionManager } from '@/lib/session-manager'

export interface ChangePasswordDialogProps {
  isOpen: boolean
  sessionManager: SessionManager
  onClose: () => void
  onPasswordChanged: (notice: string) => void
}

const PASSWORD_CHANGED_SUCCESS_MESSAGE = '密码已修改，已退出其他设备上的登录'

export function ChangePasswordDialog({
  isOpen,
  sessionManager,
  onClose,
  onPasswordChanged,
}: ChangePasswordDialogProps) {
  return (
    <Modal.Backdrop
      isOpen={isOpen}
      isDismissable={false}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[480px]">
          <Modal.CloseTrigger aria-label="关闭修改密码弹窗" />
          <Modal.Header>
            <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
              <KeyRound className="size-5" aria-hidden="true" />
            </Modal.Icon>
            <Modal.Heading>修改登录密码</Modal.Heading>
          </Modal.Header>
          <Modal.Body>
            <p className="mb-3 text-xs leading-5 text-muted">
              修改成功后，当前设备保持登录，其他浏览器或设备上的全部活跃会话（含平台管理与各租户工作区）将立即失效。
            </p>
            <ChangePasswordForm
              sessionManager={sessionManager}
              submitLabel="确认修改密码"
              secondaryAction={
                <Button type="button" variant="outline" onPress={onClose}>
                  取消
                </Button>
              }
              onSuccess={async (data) => {
                setPendingProfileNotice(sessionManager, PASSWORD_CHANGED_SUCCESS_MESSAGE)
                await sessionManager.switchSession({
                  accessToken: data.access_token,
                  expiresIn: data.expires_in,
                  tokenMeta: {
                    sessionType: data.session_type,
                    sessionVersion: data.session_version,
                    tenantId: data.tenant_id ?? null,
                  },
                  navigateToWorkspaceHome: false,
                  broadcast: true,
                })
                onPasswordChanged(PASSWORD_CHANGED_SUCCESS_MESSAGE)
              }}
            />
          </Modal.Body>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
