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
                ? 'w-full rounded-md px-2.5 py-2 transition-colors data-[selected=true]:bg-accent-soft motion-reduce:transition-none'
                : undefined
            }
          >
            <Radio.Content
              className={
                useCardRowStyle
                  ? 'w-full text-xs leading-5 font-normal text-foreground sm:text-sm sm:leading-5'
                  : 'text-xs leading-5 font-normal text-foreground sm:text-sm sm:leading-5'
              }
            >
              <Radio.Control>
                <Radio.Indicator />
              </Radio.Control>
              <Label className="text-xs leading-5 font-normal text-current sm:text-sm sm:leading-5">{opt.label}</Label>
            </Radio.Content>
            {hasDesc ? <Description className="text-xs text-muted">{opt.description}</Description> : null}
          </Radio>
        )
      })}
    </RadioGroup>
  )
}
