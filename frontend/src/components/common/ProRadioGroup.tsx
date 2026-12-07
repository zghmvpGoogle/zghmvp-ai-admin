import { Label, Radio, RadioGroup } from '@heroui/react'
import type { ReactNode } from 'react'

export interface ProRadioOption {
  value: string
  label: ReactNode
  description?: ReactNode
  disabled?: boolean
}

export interface ProRadioGroupProps {
  id?: string
  name?: string
  label?: ReactNode
  value: string
  onChange: (value: string) => void
  options: readonly ProRadioOption[]
  orientation?: 'horizontal' | 'vertical'
  disabled?: boolean
  isInvalid?: boolean
  className?: string
  'aria-label'?: string
  'aria-labelledby'?: string
  'data-testid'?: string
}

export function ProRadioGroup({
  id,
  name,
  label,
  value,
  onChange,
  options,
  orientation = 'vertical',
  disabled = false,
  isInvalid = false,
  className = '',
  'aria-label': ariaLabel,
  'aria-labelledby': ariaLabelledBy,
  'data-testid': testId,
}: ProRadioGroupProps) {
  return (
    <RadioGroup
      id={id}
      name={name}
      value={value}
      onChange={onChange}
      orientation={orientation}
      isDisabled={disabled}
      isInvalid={isInvalid}
      aria-label={ariaLabel}
      aria-labelledby={ariaLabelledBy}
      data-testid={testId}
      className={className}
    >
      {label !== undefined && label !== null && label !== '' ? (
        <Label className="text-xs font-medium text-foreground">{label}</Label>
      ) : null}
      {options.map((opt) => {
        const hasDesc = opt.description !== undefined && opt.description !== null && opt.description !== ''
        return (
          <Radio
            key={opt.value}
            value={opt.value}
            isDisabled={opt.disabled}
            className={
              hasDesc ? 'items-start gap-2 rounded-md px-2 py-1.5 data-[selected=true]:bg-accent-soft' : undefined
            }
          >
            <Radio.Control>
              <Radio.Indicator />
            </Radio.Control>
            <Radio.Content className="flex flex-col gap-0.5 text-xs text-foreground sm:text-sm">
              <span>{opt.label}</span>
              {hasDesc ? <span className="text-xs text-muted">{opt.description}</span> : null}
            </Radio.Content>
          </Radio>
        )
      })}
    </RadioGroup>
  )
}
