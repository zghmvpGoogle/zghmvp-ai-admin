import { Alert, AlertDialog, Button } from '@heroui/react'
import { Download } from 'lucide-react'

export interface AuditExportConfirmDialogProps {
  isOpen: boolean
  isPending: boolean
  scopeLabel: string
  dateRangeText: string
  errorMessage: string | null
  onCancel: () => void
  onConfirm: () => void
}

export function AuditExportConfirmDialog({
  isOpen,
  isPending,
  scopeLabel,
  dateRangeText,
  errorMessage,
  onCancel,
  onConfirm,
}: AuditExportConfirmDialogProps) {
  return (
    <AlertDialog.Backdrop
      isOpen={isOpen}
      isDismissable={!isPending}
      isKeyboardDismissDisabled={isPending}
      onOpenChange={(open) => {
        if (!open && !isPending) {
          onCancel()
        }
      }}
    >
      <AlertDialog.Container placement="center">
        <AlertDialog.Dialog className="w-full max-w-[480px]">
          <AlertDialog.Header>
            <AlertDialog.Icon status="warning" />
            <AlertDialog.Heading>确认导出{scopeLabel}</AlertDialog.Heading>
          </AlertDialog.Header>

          <AlertDialog.Body className="flex flex-col gap-3 text-xs leading-5 text-muted">
            <p className="text-sm text-foreground">
              本次导出将按当前筛选条件同步生成 Excel 文件，导出将记入审计并加水印。
            </p>
            <div className="rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-foreground">
              <span className="text-muted">导出时间范围：</span>
              <span className="font-medium tabular-nums">{dateRangeText}</span>
            </div>
            <p>
              导出的工作表将在页眉、页脚与首行嵌入您的账号与导出时间水印，同时自动写入一条审计记录。如记录数超出上限，请缩小时间或筛选范围。
            </p>
            {errorMessage !== null ? (
              <Alert status="danger" role="alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>{errorMessage}</Alert.Title>
                </Alert.Content>
              </Alert>
            ) : null}
          </AlertDialog.Body>

          <AlertDialog.Footer>
            <Button type="button" size="sm" variant="outline" isDisabled={isPending} onPress={onCancel}>
              取消
            </Button>
            <Button type="button" size="sm" variant="primary" isPending={isPending} onPress={onConfirm}>
              <Download className="size-3.5" aria-hidden="true" />
              确认导出
            </Button>
          </AlertDialog.Footer>
        </AlertDialog.Dialog>
      </AlertDialog.Container>
    </AlertDialog.Backdrop>
  )
}
