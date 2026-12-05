import { Alert, Button, Modal } from '@heroui/react'
import { Check, Copy, KeyRound } from 'lucide-react'
import { useState } from 'react'

import type { TenantListItem } from '@/api/generated/model'

export interface InitialAdminPasswordPayload {
  tenant: TenantListItem
  adminUsername: string
  adminDisplayName: string
  initialPassword: string
}

export interface InitialAdminPasswordModalProps {
  payload: InitialAdminPasswordPayload | null
  onClose: () => void
}

interface InitialAdminPasswordModalContentProps {
  payload: InitialAdminPasswordPayload
  onClose: () => void
}

function InitialAdminPasswordModalContent({ payload, onClose }: InitialAdminPasswordModalContentProps) {
  const [copied, setCopied] = useState(false)
  const [copyError, setCopyError] = useState(false)

  const handleCopy = async () => {
    setCopyError(false)
    try {
      await navigator.clipboard.writeText(payload.initialPassword)
      setCopied(true)
    } catch {
      setCopied(false)
      setCopyError(true)
    }
  }

  return (
    <>
      <Modal.Header>
        <Modal.Icon className="bg-warning-soft text-warning-soft-foreground">
          <KeyRound className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <Modal.Heading>初始管理员密码已生成</Modal.Heading>
      </Modal.Header>

      <Modal.Body className="flex flex-col gap-3">
        <p className="text-sm leading-6 text-foreground">
          已为租户 <span className="font-medium">「{payload.tenant.name}」</span>（
          <span className="font-mono">{payload.tenant.code}</span>）提交开通任务，并为新建初始管理员{' '}
          <span className="font-medium">{payload.adminDisplayName}</span>（
          <span className="font-mono">{payload.adminUsername}</span>）生成一次性初始密码。
        </p>

        <Alert status="warning">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>初始密码仅展示这一次，关闭后无法再次查看</Alert.Title>
            <Alert.Description>
              请立即复制并通过安全渠道告知该管理员；对方首次登录时必须修改密码。关闭后将立即销毁此密码并打开开通进度视图。
            </Alert.Description>
          </Alert.Content>
        </Alert>

        <div className="flex items-center justify-between gap-2 rounded-md border border-border bg-surface-secondary px-3 py-2">
          <code
            data-testid="initial-admin-password-value"
            className="min-w-0 flex-1 font-mono text-sm font-semibold break-all text-foreground select-all"
          >
            {payload.initialPassword}
          </code>
          <Button
            size="sm"
            variant="primary"
            onPress={() => {
              void handleCopy()
            }}
          >
            {copied ? (
              <>
                <Check className="size-3.5" aria-hidden="true" />
                已复制
              </>
            ) : (
              <>
                <Copy className="size-3.5" aria-hidden="true" />
                复制密码
              </>
            )}
          </Button>
        </div>

        {copyError ? (
          <p role="alert" className="text-xs text-danger">
            自动复制失败，请手动选中上方初始密码进行复制。
          </p>
        ) : null}
      </Modal.Body>

      <Modal.Footer>
        <Button variant="primary" onPress={onClose}>
          我已保存，关闭
        </Button>
      </Modal.Footer>
    </>
  )
}

export function InitialAdminPasswordModal({ payload, onClose }: InitialAdminPasswordModalProps) {
  return (
    <Modal.Backdrop
      isOpen={payload !== null}
      isDismissable={false}
      isKeyboardDismissDisabled={true}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Modal.Container>
        <Modal.Dialog className="sm:max-w-[480px]">
          {payload !== null ? (
            <InitialAdminPasswordModalContent key={payload.tenant.tenant_id} payload={payload} onClose={onClose} />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
