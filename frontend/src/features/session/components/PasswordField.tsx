import { Button, Description, FieldError, InputGroup, Label, TextField } from '@heroui/react'
import { Eye, EyeOff } from 'lucide-react'
import { useState, type Ref } from 'react'

export interface PasswordFieldProps {
  name: string
  label: string
  placeholder: string
  value: string
  onChange: (value: string) => void
  onBlur: () => void
  inputRef?: Ref<HTMLInputElement>
  autoComplete?: string
  description?: string
  errorMessage?: string
  isDisabled?: boolean
  isRequired?: boolean
}

export function PasswordField({
  name,
  label,
  placeholder,
  value,
  onChange,
  onBlur,
  inputRef,
  autoComplete,
  description,
  errorMessage,
  isDisabled = false,
  isRequired = true,
}: PasswordFieldProps) {
  const [isVisible, setIsVisible] = useState(false)
  const isInvalid = Boolean(errorMessage)

  return (
    <TextField
      fullWidth
      name={name}
      value={value}
      onChange={onChange}
      onBlur={onBlur}
      isDisabled={isDisabled}
      isInvalid={isInvalid}
      isRequired={isRequired}
      validationBehavior="aria"
    >
      <Label className="text-sm font-medium text-foreground">{label}</Label>
      <InputGroup fullWidth>
        <InputGroup.Input
          ref={inputRef}
          type={isVisible ? 'text' : 'password'}
          placeholder={placeholder}
          autoComplete={autoComplete}
        />
        <InputGroup.Suffix className="border-s-0 px-1">
          <Button
            type="button"
            isIconOnly
            size="sm"
            variant="ghost"
            isDisabled={isDisabled}
            aria-label={isVisible ? '隐藏明文' : '显示明文'}
            aria-pressed={isVisible}
            onPress={() => {
              setIsVisible((prev) => !prev)
            }}
          >
            {isVisible ? (
              <EyeOff className="size-3.5 text-muted" aria-hidden="true" />
            ) : (
              <Eye className="size-3.5 text-muted" aria-hidden="true" />
            )}
          </Button>
        </InputGroup.Suffix>
      </InputGroup>
      {description ? <Description className="text-xs leading-5 text-muted">{description}</Description> : null}
      {errorMessage ? <FieldError>{errorMessage}</FieldError> : null}
    </TextField>
  )
}
