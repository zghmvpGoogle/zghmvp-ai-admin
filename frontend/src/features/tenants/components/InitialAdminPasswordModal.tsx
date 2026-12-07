import { Alert, Button, Modal } from '@heroui/react'
import { Check, Copy, KeyRound } from 'lucide-react'
import { useLayoutEffect, useRef, useState } from 'react'

import type { TenantListItem } from '@/api/generated/model'

export interface InitialAdminPasswordPayload {
  tenant: TenantListItem
  adminUsername: string
  adminDisplayName: string
}

export interface InitialAdminPasswordModalProps {
  payload: InitialAdminPasswordPayload | null
  readPassword: () => string | null
  onClose: () => void
}

interface InitialAdminPasswordModalContentProps {
  payload: InitialAdminPasswordPayload
  readPassword: () => string | null
  onClose: () => void
}

function InitialAdminPasswordModalContent({ payload, readPassword, onClose }: InitialAdminPasswordModalContentProps) {
  const passwordCodeRef = useRef<HTMLElement | null>(null)
  const [copied, setCopied] = useState(false)
  const [copyError, setCopyError] = useState(false)

  // 通过命令式 DOM 写入展示一次性明文密码，避免明文进入 React props/state 或 current/alternate Fiber
  useLayoutEffect(() => {
    const node = passwordCodeRef.current
    if (node !== null) {
      node.textContent = readPassword() ?? ''
    }
    return () => {
      if (node !== null) {
        node.textContent = ''
      }
    }
  }, [readPassword])

  const handleCopy = async () => {
    const secret = readPassword()
    if (!secret) {
      setCopied(false)
      setCopyError(true)
      return
    }
    setCopyError(false)
    try {
      await navigator.clipboard.writeText(secret)
      setCopied(true)
    } catch {
      setCopied(false)
      setCopyError(true)
    }
  }

  const handleClose = () => {
    if (passwordCodeRef.current !== null) {
      passwordCodeRef.current.textContent = ''
    }
    onClose()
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

        <div className="flex items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2">
          <code
            ref={passwordCodeRef}
            data-testid="initial-admin-password-value"
            className="min-w-0 flex-1 font-mono text-sm font-semibold break-all text-foreground select-all"
          />
          <Button
            size="sm"
            variant="outline"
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
        <Button variant="primary" onPress={handleClose}>
          我已保存，关闭
        </Button>
      </Modal.Footer>
    </>
  )
}

export function InitialAdminPasswordModal({ payload, readPassword, onClose }: InitialAdminPasswordModalProps) {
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
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[480px]">
          {payload !== null ? (
            <InitialAdminPasswordModalContent
              key={payload.tenant.tenant_id}
              payload={payload}
              readPassword={readPassword}
              onClose={onClose}
            />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
