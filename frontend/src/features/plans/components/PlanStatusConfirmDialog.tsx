import { AlertDialog, Button } from '@heroui/react'

import { PlanStatus, type PlanListItem } from '@/api/generated/model'

export interface PlanStatusConfirmAction {
  plan: PlanListItem
  nextStatus: PlanStatus
}

export interface PlanStatusConfirmDialogProps {
  action: PlanStatusConfirmAction | null
  isSubmitting: boolean
  onCancel: () => void
  onConfirm: () => void
}

interface ConfirmSpec {
  title: string
  description: string
  confirmLabel: string
  confirmVariant: 'primary' | 'danger'
  iconStatus: 'accent' | 'warning'
}

function getConfirmSpec(action: PlanStatusConfirmAction): ConfirmSpec {
  const planLabel = `${action.plan.name}（${action.plan.code}）`

  if (action.nextStatus === PlanStatus.disabled) {
    return {
      title: '确认停用功能套餐',
      description: `确定要停用功能套餐「${planLabel}」吗？停用后，新开通租户或修改租户套餐时将不能再选择该套餐；已绑定该套餐的租户不受影响。`,
      confirmLabel: '确认停用',
      confirmVariant: 'danger',
      iconStatus: 'warning',
    }
  }

  return {
    title: '确认启用功能套餐',
    description: `确定要启用功能套餐「${planLabel}」吗？启用后，新开通租户或修改租户套餐时可重新选择该套餐。`,
    confirmLabel: '确认启用',
    confirmVariant: 'primary',
    iconStatus: 'accent',
  }
}

export function PlanStatusConfirmDialog({ action, isSubmitting, onCancel, onConfirm }: PlanStatusConfirmDialogProps) {
  const spec = action !== null ? getConfirmSpec(action) : null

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
