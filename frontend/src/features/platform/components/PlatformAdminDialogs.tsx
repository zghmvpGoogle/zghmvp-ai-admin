import { Alert, AlertDialog, Button, Modal } from '@heroui/react'
import { Check, Copy, KeyRound } from 'lucide-react'
import { useLayoutEffect, useRef, useState } from 'react'

import { PlatformAdminStatus, type PlatformAdminListItem } from '@/api/generated/model'

export type PlatformAdminConfirmAction =
  | {
      type: 'reset_password'
      admin: PlatformAdminListItem
    }
  | {
      type: 'force_logout'
      admin: PlatformAdminListItem
    }
  | {
      type: 'update_status'
      admin: PlatformAdminListItem
      nextStatus: PlatformAdminStatus
    }

export interface TemporaryPasswordPayload {
  username: string
  displayName: string
  isSelfTarget: boolean
}

export interface PlatformAdminConfirmDialogProps {
  action: PlatformAdminConfirmAction | null
  isSubmitting: boolean
  onCancel: () => void
  onConfirm: () => void
}

interface ConfirmDialogSpec {
  title: string
  description: string
  confirmLabel: string
  confirmVariant: 'primary' | 'danger'
  iconStatus: 'accent' | 'warning' | 'danger'
}

function getConfirmDialogSpec(action: PlatformAdminConfirmAction): ConfirmDialogSpec {
  const adminLabel = `${action.admin.display_name}（${action.admin.username}）`

  switch (action.type) {
    case 'reset_password':
      return {
        title: '确认重置密码',
        description: `确定要重置管理员 ${adminLabel} 的登录密码吗？执行后将立即撤销该管理员的全部活跃会话，并强制其在下次登录时修改密码。`,
        confirmLabel: '确认重置',
        confirmVariant: 'primary',
        iconStatus: 'warning',
      }
    case 'force_logout':
      return {
        title: '确认强制下线',
        description: `确定要强制管理员 ${adminLabel} 下线吗？执行后将立即吊销该管理员的全部访问令牌与刷新令牌，对方需重新登录。`,
        confirmLabel: '确认强制下线',
        confirmVariant: 'danger',
        iconStatus: 'warning',
      }
    case 'update_status':
      if (action.nextStatus === PlatformAdminStatus.disabled) {
        return {
          title: '确认禁用平台管理员',
          description: `确定要禁用管理员 ${adminLabel} 吗？禁用后将立即撤销其平台管理会话，且该账号无法再进入平台管理工作区。`,
          confirmLabel: '确认禁用',
          confirmVariant: 'danger',
          iconStatus: 'danger',
        }
      }
      return {
        title: '确认启用平台管理员',
        description: `确定要启用管理员 ${adminLabel} 吗？启用后该账号将恢复进入平台管理工作区的资格。`,
        confirmLabel: '确认启用',
        confirmVariant: 'primary',
        iconStatus: 'accent',
      }
  }
}

export function PlatformAdminConfirmDialog({
  action,
  isSubmitting,
  onCancel,
  onConfirm,
}: PlatformAdminConfirmDialogProps) {
  const spec = action ? getConfirmDialogSpec(action) : null

  return (
    <AlertDialog.Backdrop
      isOpen={action !== null}
      isDismissable={false}
      isKeyboardDismissDisabled={isSubmitting}
      onOpenChange={(open) => {
        if (!open && !isSubmitting) {
          onCancel()
        }
      }}
    >
      <AlertDialog.Container placement="center">
        <AlertDialog.Dialog className="w-full max-w-[480px]">
          {spec !== null ? (
            <>
              <AlertDialog.Header>
                <AlertDialog.Icon status={spec.iconStatus} />
                <AlertDialog.Heading>{spec.title}</AlertDialog.Heading>
              </AlertDialog.Header>
              <AlertDialog.Body>
                <p className="text-sm leading-6 text-foreground">{spec.description}</p>
              </AlertDialog.Body>
              <AlertDialog.Footer>
                <Button variant="outline" isDisabled={isSubmitting} onPress={onCancel}>
                  取消
                </Button>
                <Button variant={spec.confirmVariant} isPending={isSubmitting} onPress={onConfirm}>
                  {spec.confirmLabel}
                </Button>
              </AlertDialog.Footer>
            </>
          ) : null}
        </AlertDialog.Dialog>
      </AlertDialog.Container>
    </AlertDialog.Backdrop>
  )
}

export interface TemporaryPasswordModalProps {
  payload: TemporaryPasswordPayload | null
  readPassword: () => string | null
  onClose: () => void
}

interface TemporaryPasswordModalContentProps {
  payload: TemporaryPasswordPayload
  readPassword: () => string | null
  onClose: () => void
}

function TemporaryPasswordModalContent({ payload, readPassword, onClose }: TemporaryPasswordModalContentProps) {
  const passwordCodeRef = useRef<HTMLElement | null>(null)
  const [copied, setCopied] = useState(false)
  const [copyError, setCopyError] = useState(false)

  // 通过命令式 DOM 写入展示一次性明文临时密码，杜绝明文进入 React props/state 或 Fiber 树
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

  const handleClose = () => {
    if (passwordCodeRef.current !== null) {
      passwordCodeRef.current.textContent = ''
    }
    setCopied(false)
    setCopyError(false)
    onClose()
  }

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

  return (
    <>
      <Modal.CloseTrigger aria-label="关闭临时密码弹窗" />
      <Modal.Header>
        <Modal.Icon className="bg-warning-soft text-warning-soft-foreground">
          <KeyRound className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <Modal.Heading>临时密码已生成</Modal.Heading>
      </Modal.Header>
      <Modal.Body className="flex flex-col gap-3">
        <p className="text-sm leading-6 text-foreground">
          已为平台管理员 <span className="font-medium">{payload.displayName}</span>（{payload.username}
          ）重置登录密码。
        </p>

        <Alert status="warning">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>临时密码仅显示这一次，关闭后无法再次查看</Alert.Title>
            <Alert.Description>
              {payload.isSelfTarget
                ? '请立即复制并妥善保存。您的当前会话已撤销，关闭此窗口后将返回登录页，请使用该临时密码重新登录并修改密码。'
                : '请立即复制并通过安全渠道告知该管理员；对方下次登录时必须修改密码。'}
            </Alert.Description>
          </Alert.Content>
        </Alert>

        <div className="flex items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2">
          <code
            ref={passwordCodeRef}
            data-testid="temporary-password-value"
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
            自动复制失败，请手动选中上方临时密码进行复制。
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

export function TemporaryPasswordModal({ payload, readPassword, onClose }: TemporaryPasswordModalProps) {
  return (
    <Modal.Backdrop
      isOpen={payload !== null}
      isDismissable={false}
      isKeyboardDismissDisabled={false}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[480px]">
          {payload !== null ? (
            <TemporaryPasswordModalContent payload={payload} readPassword={readPassword} onClose={onClose} />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
