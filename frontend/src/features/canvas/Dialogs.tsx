import { Button, Input, Modal } from '@heroui/react'
import type { ReactNode } from 'react'
import { ProSelect } from '@/components/common/ProSelect'

export function Dialog({
  title,
  close,
  children,
  action,
  submit,
  secondaryAction,
  busy = false,
  disabled = false,
  danger = false,
  large = false,
  error,
}: {
  title: string
  close: () => void
  children: ReactNode
  action?: string
  submit?: () => void
  secondaryAction?: {
    label: string
    onPress: () => void
    variant?: 'outline' | 'secondary' | 'danger-soft'
    disabled?: boolean
  }
  busy?: boolean
  disabled?: boolean
  danger?: boolean
  large?: boolean
  error?: string
}) {
  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !busy) close()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog
          // React Flow 约定类名（isInputDOMNode），防止底层画布拦截弹窗内空格/退格等键盘事件
          // eslint-disable-next-line better-tailwindcss/no-unknown-classes
          className={`nokey flex max-h-[min(85dvh,840px)] w-full flex-col overflow-hidden rounded-lg ${large ? 'max-w-[880px]' : 'max-w-[600px]'}`}
        >
          <Modal.Header className="shrink-0">
            <Modal.Heading>{title}</Modal.Heading>
          </Modal.Header>
          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-sm">
            <div className="grid min-w-0 grid-cols-1 gap-4">{children}</div>
          </Modal.Body>
          <Modal.Footer className="shrink-0 flex-wrap items-center gap-2">
            {error && (
              <p
                role="alert"
                className="me-auto min-w-0 basis-full text-start text-sm break-words text-danger sm:flex-1 sm:basis-auto"
              >
                {error}
              </p>
            )}
            <Button variant="ghost" isDisabled={busy} onPress={close}>
              {action ? '取消' : '关闭'}
            </Button>
            {secondaryAction && (
              <Button
                variant={secondaryAction.variant ?? 'outline'}
                isDisabled={busy || secondaryAction.disabled}
                onPress={secondaryAction.onPress}
              >
                {secondaryAction.label}
              </Button>
            )}
            {action && (
              <Button
                isDisabled={disabled || busy}
                isPending={busy}
                variant={danger ? 'danger' : 'primary'}
                onPress={submit}
              >
                {action}
              </Button>
            )}
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
export function Text({
  label,
  value,
  change,
  maxLength = 63,
  disabled = false,
}: {
  label: string
  value: string
  change: (v: string) => void
  maxLength?: number
  disabled?: boolean
}) {
  return (
    <label className="grid min-w-0 gap-1 break-all">
      {label}
      <Input
        aria-label={label}
        value={value}
        disabled={disabled}
        onChange={(e) => {
          change(e.target.value)
        }}
        maxLength={maxLength}
      />
    </label>
  )
}
export function Choice<T extends string>({
  label,
  value,
  options,
  disabledOption,
  disabled = false,
  change,
}: {
  label: string
  value: T
  disabledOption?: T
  disabled?: boolean
  options: Partial<Record<T, string>>
  change: (v: T) => void
}) {
  return (
    <ProSelect
      label={label}
      value={value}
      disabled={disabled}
      options={Object.keys(options).map((key) => ({
        value: key,
        label: String(options[key as T]),
        disabled: key === disabledOption,
      }))}
      onChange={(v) => {
        change(v as T)
      }}
    />
  )
}
