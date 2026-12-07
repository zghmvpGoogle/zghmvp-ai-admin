import { AlertDialog, Button } from '@heroui/react'

import type { TenantListItem } from '@/api/generated/model'

export type TenantStatusConfirmAction =
  | {
      type: 'disable'
      tenant: TenantListItem
    }
  | {
      type: 'enable'
      tenant: TenantListItem
    }
  | {
      type: 'abandon'
      tenant: TenantListItem
    }

export interface TenantStatusConfirmDialogProps {
  action: TenantStatusConfirmAction | null
  isSubmitting: boolean
  onCancel: () => void
  onConfirm: () => void
}

interface ConfirmDialogSpec {
  title: string
  description: string
  confirmLabel: string
  confirmVariant: 'primary' | 'danger'
  iconStatus: 'accent' | 'danger'
}

function getConfirmDialogSpec(action: TenantStatusConfirmAction): ConfirmDialogSpec {
  const tenantLabel = `「${action.tenant.name}」（${action.tenant.code}）`

  if (action.type === 'abandon') {
    return {
      title: '确认放弃开通租户',
      description: `确定要放弃开通租户${tenantLabel}吗？此操作将删除该租户的数据库并清除登记，不可恢复。`,
      confirmLabel: '确认放弃开通',
      confirmVariant: 'danger',
      iconStatus: 'danger',
    }
  }

  if (action.type === 'disable') {
    return {
      title: '确认停用租户',
      description: `确定要停用租户${tenantLabel}吗？停用后该租户不再接收任何业务请求和租户任务。`,
      confirmLabel: '确认停用',
      confirmVariant: 'danger',
      iconStatus: 'danger',
    }
  }

  return {
    title: '确认启用租户',
    description: `确定要启用租户${tenantLabel}吗？启用后该租户将按当前迁移状态恢复服务。`,
    confirmLabel: '确认启用',
    confirmVariant: 'primary',
    iconStatus: 'accent',
  }
}

export function TenantStatusConfirmDialog({
  action,
  isSubmitting,
  onCancel,
  onConfirm,
}: TenantStatusConfirmDialogProps) {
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
