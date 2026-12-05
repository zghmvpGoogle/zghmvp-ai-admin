import { Label } from '@heroui/react'
import { type ReactNode, useId } from 'react'

export interface FormFieldProps {
  label: ReactNode
  htmlFor?: string
  required?: boolean
  description?: ReactNode
  error?: string | null
  className?: string
  children:
    ReactNode | ((context: { id: string; errorId?: string; descriptionId?: string; isInvalid: boolean }) => ReactNode)
}

export function FormField({
  label,
  htmlFor,
  required = false,
  description,
  error,
  className = '',
  children,
}: FormFieldProps) {
  const generatedId = useId()
  const controlId = htmlFor ?? generatedId
  const hasError = typeof error === 'string' && error.trim().length > 0
  const hasDescription = description !== undefined && description !== null && description !== ''
  const errorId = hasError ? `${controlId}-error` : undefined
  const descriptionId = hasDescription ? `${controlId}-desc` : undefined

  return (
    <div className={`flex flex-col gap-1.5 ${className}`.trim()}>
      <Label htmlFor={controlId} className="text-xs font-medium text-foreground">
        {label}
        {required ? (
          <span aria-hidden="true" className="ml-0.5 text-danger">
            *
          </span>
        ) : null}
      </Label>

      {typeof children === 'function'
        ? children({
            id: controlId,
            errorId,
            descriptionId,
            isInvalid: hasError,
          })
        : children}

      {hasDescription ? (
        <p id={descriptionId} className="text-xs leading-4 text-muted">
          {description}
        </p>
      ) : null}

      {hasError ? (
        <p id={errorId} role="alert" className="text-xs leading-4 text-danger">
          {error}
        </p>
      ) : null}
    </div>
  )
}
