import { Checkbox, Description } from '@heroui/react'
import type { ReactNode } from 'react'

export interface ProCheckboxProps {
  id?: string
  name?: string
  checked: boolean
  onChange: (checked: boolean) => void
  indeterminate?: boolean
  disabled?: boolean
  isInvalid?: boolean
  label?: ReactNode
  description?: ReactNode
  className?: string
  'aria-label'?: string
  'aria-labelledby'?: string
  'data-testid'?: string
}

export function ProCheckbox({
  id,
  name,
  checked,
  onChange,
  indeterminate = false,
  disabled = false,
  isInvalid = false,
  label,
  description,
  className = '',
  'aria-label': ariaLabel,
  'aria-labelledby': ariaLabelledBy,
  'data-testid': testId,
}: ProCheckboxProps) {
  return (
    <Checkbox
      id={id}
      name={name}
      isSelected={checked}
      isIndeterminate={indeterminate}
      isDisabled={disabled}
      isInvalid={isInvalid}
      onChange={onChange}
      aria-label={ariaLabel}
      aria-labelledby={ariaLabelledBy}
      data-testid={testId}
      className={className}
    >
      <Checkbox.Content className="inline-flex items-center gap-2 text-xs text-foreground sm:text-sm">
        <Checkbox.Control className="rounded-[4px] before:rounded-[4px]">
          <Checkbox.Indicator />
        </Checkbox.Control>
        {label !== undefined && label !== null && label !== '' ? <span>{label}</span> : null}
      </Checkbox.Content>
      {description !== undefined && description !== null && description !== '' ? (
        <Description className="text-xs text-muted">{description}</Description>
      ) : null}
    </Checkbox>
  )
}
