import { Description, Label, Radio, RadioGroup } from '@heroui/react'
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
      {options.map((opt) => (
        <Radio key={opt.value} value={opt.value} isDisabled={opt.disabled}>
          <Radio.Content className="inline-flex items-center gap-2 text-xs text-foreground sm:text-sm">
            <Radio.Control>
              <Radio.Indicator />
            </Radio.Control>
            <span>{opt.label}</span>
          </Radio.Content>
          {opt.description !== undefined && opt.description !== null && opt.description !== '' ? (
            <Description className="text-xs text-muted">{opt.description}</Description>
          ) : null}
        </Radio>
      ))}
    </RadioGroup>
  )
}
