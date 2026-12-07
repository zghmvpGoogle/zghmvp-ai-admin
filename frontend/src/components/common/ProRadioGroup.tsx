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

/**
 * Antd 风格通用单选组组件。
 * 当组内包含带辅助说明（description）的纵向卡片式选项时，整组统一启用卡片行高亮态（data-[selected=true]:bg-accent-soft）；
 * 纯标签紧凑单选组则仅通过单选圆点指示器表达选中态，保持表单行内视觉克制一致。
 */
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
  const useCardRowStyle =
    orientation === 'vertical' &&
    options.some((opt) => opt.description !== undefined && opt.description !== null && opt.description !== '')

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
              useCardRowStyle
                ? 'items-start gap-2 rounded-md px-2 py-1.5 transition-colors data-[selected=true]:bg-accent-soft motion-reduce:transition-none'
                : undefined
            }
          >
            <Radio.Control>
              <Radio.Indicator />
            </Radio.Control>
            <Radio.Content className="flex flex-col gap-0.5 text-xs text-foreground sm:text-sm">
              <Label className="text-xs font-normal text-current sm:text-sm">{opt.label}</Label>
              {hasDesc ? <Description className="text-xs text-muted">{opt.description}</Description> : null}
            </Radio.Content>
          </Radio>
        )
      })}
    </RadioGroup>
  )
}
