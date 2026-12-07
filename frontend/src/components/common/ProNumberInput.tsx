import { Label, NumberField } from '@heroui/react'
import { Minus, Plus } from 'lucide-react'
import type { ReactNode } from 'react'
import { I18nProvider } from 'react-aria-components'

export interface ProNumberInputProps {
  id?: string
  name?: string
  label?: ReactNode
  value: number | null
  onChange: (value: number | null) => void
  min?: number
  max?: number
  step?: number
  formatOptions?: Intl.NumberFormatOptions
  placeholder?: string
  disabled?: boolean
  isInvalid?: boolean
  required?: boolean
  size?: 'sm' | 'md'
  fullWidth?: boolean
  className?: string
  inputClassName?: string
  'aria-label'?: string
  'aria-labelledby'?: string
  'aria-describedby'?: string
  'data-testid'?: string
}

export function ProNumberInput({
  id,
  name,
  label,
  value,
  onChange,
  min,
  max,
  step = 1,
  formatOptions,
  placeholder,
  disabled = false,
  isInvalid = false,
  required = false,
  size = 'md',
  fullWidth = true,
  className = '',
  inputClassName = '',
  'aria-label': ariaLabel,
  'aria-labelledby': ariaLabelledBy,
  'aria-describedby': ariaDescribedBy,
  'data-testid': testId,
}: ProNumberInputProps) {
  const numericValue = value === null || Number.isNaN(value) ? Number.NaN : value
  const groupHeightClass = size === 'sm' ? 'h-7 min-h-7 text-xs' : 'h-8 min-h-8 text-sm'

  return (
    <I18nProvider locale="zh-CN">
      <NumberField
        name={name}
        fullWidth={fullWidth}
        value={numericValue}
        minValue={min}
        maxValue={max}
        step={step}
        formatOptions={formatOptions ?? { useGrouping: false }}
        isDisabled={disabled}
        isInvalid={isInvalid}
        isRequired={required}
        onChange={(next) => {
          onChange(Number.isNaN(next) ? null : next)
        }}
        aria-label={ariaLabel}
        aria-labelledby={ariaLabelledBy}
        aria-describedby={ariaDescribedBy}
        className={className}
      >
        {label !== undefined && label !== null && label !== '' ? (
          <Label className="text-xs font-medium text-foreground">{label}</Label>
        ) : null}
        <NumberField.Group className={`rounded-md border border-border bg-surface ${groupHeightClass}`.trim()}>
          <NumberField.DecrementButton aria-label="减少">
            <Minus className="size-3.5" aria-hidden="true" />
          </NumberField.DecrementButton>
          <NumberField.Input
            id={id}
            data-testid={testId}
            placeholder={placeholder}
            className={`tabular-nums ${size === 'sm' ? 'px-2 py-0.5 text-xs' : 'px-2.5 py-1 text-sm'} ${inputClassName}`.trim()}
          />
          <NumberField.IncrementButton aria-label="增加">
            <Plus className="size-3.5" aria-hidden="true" />
          </NumberField.IncrementButton>
        </NumberField.Group>
      </NumberField>
    </I18nProvider>
  )
}
