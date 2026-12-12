import { Button, Input, Modal } from '@heroui/react'
import type { ReactNode } from 'react'
import { ProSelect } from '@/components/common/ProSelect'

export function Dialog({
  title,
  close,
  children,
  action,
  submit,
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
          className={`flex max-h-[min(85dvh,840px)] w-full flex-col overflow-hidden rounded-lg ${large ? 'max-w-[880px]' : 'max-w-[600px]'}`}
        >
          <Modal.Header className="shrink-0">
            <Modal.Heading>{title}</Modal.Heading>
          </Modal.Header>
          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-sm">
            <div className="grid min-w-0 grid-cols-1 gap-4">
              {children}
              {error && (
                <p role="alert" className="text-danger">
                  {error}
                </p>
              )}
            </div>
          </Modal.Body>
          <Modal.Footer className="shrink-0">
            <Button variant="ghost" isDisabled={busy} onPress={close}>
              {action ? '取消' : '关闭'}
            </Button>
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
}: {
  label: string
  value: string
  change: (v: string) => void
  maxLength?: number
}) {
  return (
    <label className="grid min-w-0 gap-1 break-all">
      {label}
      <Input
        aria-label={label}
        value={value}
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
  change,
}: {
  label: string
  value: T
  disabledOption?: T
  options: Partial<Record<T, string>>
  change: (v: T) => void
}) {
  return (
    <ProSelect
      label={label}
      value={value}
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
