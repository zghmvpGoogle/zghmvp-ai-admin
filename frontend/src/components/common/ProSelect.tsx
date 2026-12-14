import {
  Autocomplete,
  Description,
  FieldError,
  Label,
  ListBox,
  SearchField,
  Select,
  useFilter,
  type Key,
} from '@heroui/react'
import { type ReactNode, useMemo, useRef, useState } from 'react'

const EMPTY_OPTION_SENTINEL = '__pro_select_empty__'

export interface ProSelectOption {
  value: string
  label: string
  meta?: string
  description?: string
  disabled?: boolean
}

export interface ProSelectProps {
  id?: string
  name?: string
  label?: ReactNode
  description?: ReactNode
  errorMessage?: ReactNode
  value: string
  onChange: (value: string) => void
  options: readonly ProSelectOption[]
  placeholder?: string
  emptyText?: string
  disabled?: boolean
  isInvalid?: boolean
  required?: boolean
  /** 默认在选项数超过 8 个时自动启用搜索过滤；显式传入 true/false 可覆盖 */
  searchable?: boolean
  searchPlaceholder?: string
  clearable?: boolean
  size?: 'sm' | 'md'
  fullWidth?: boolean
  className?: string
  triggerClassName?: string
  popoverClassName?: string
  'aria-label'?: string
  'aria-labelledby'?: string
  'aria-describedby'?: string
  'data-testid'?: string
}

function resolveEmptySentinel(options: readonly ProSelectOption[]): string {
  let candidate = EMPTY_OPTION_SENTINEL
  const used = new Set(options.map((opt) => opt.value))
  while (used.has(candidate)) {
    candidate = `${candidate}_`
  }
  return candidate
}

export function ProSelect({
  id,
  name,
  label,
  description,
  errorMessage,
  value,
  onChange,
  options,
  placeholder = '请选择',
  emptyText = '暂无匹配选项',
  disabled = false,
  isInvalid = false,
  required = false,
  searchable,
  searchPlaceholder = '搜索选项…',
  clearable = false,
  size = 'md',
  fullWidth = true,
  className = '',
  triggerClassName = '',
  popoverClassName = '',
  'aria-label': ariaLabel,
  'aria-labelledby': ariaLabelledBy,
  'aria-describedby': ariaDescribedBy,
  'data-testid': testId,
}: ProSelectProps) {
  const { contains } = useFilter({ sensitivity: 'base' })
  const popover = useRef<HTMLDivElement>(null)
  const [popoverKey, setPopoverKey] = useState(0)

  const emptySentinel = useMemo(() => resolveEmptySentinel(options), [options])
  const hasEmptyOption = useMemo(() => options.some((opt) => opt.value === ''), [options])

  const encodedOptions = useMemo(
    () =>
      options.map((opt) => ({
        ...opt,
        key: opt.value === '' ? emptySentinel : opt.value,
      })),
    [emptySentinel, options],
  )

  const disabledKeys = useMemo(
    () => encodedOptions.filter((opt) => opt.disabled).map((opt) => opt.key),
    [encodedOptions],
  )

  const selectedKey: Key | null = useMemo(() => {
    if (value === '') {
      return hasEmptyOption ? emptySentinel : null
    }
    return value
  }, [emptySentinel, hasEmptyOption, value])

  const selectedOption = useMemo(
    () => (selectedKey === null ? undefined : encodedOptions.find((opt) => opt.key === selectedKey)),
    [encodedOptions, selectedKey],
  )

  const isSearchable = searchable ?? options.length > 8
  const showClearButton = clearable && !disabled && value !== ''

  const handleSelectionChange = (nextKey: Key | null) => {
    if (nextKey === null) {
      onChange('')
      return
    }
    const raw = String(nextKey)
    onChange(raw === emptySentinel ? '' : raw)
  }

  const triggerSizeClass =
    size === 'sm'
      ? 'h-7 min-h-7 items-center gap-1 py-0.5 ps-2 pe-7 text-xs'
      : 'h-8 min-h-8 items-center gap-1 py-1 ps-2.5 pe-8 text-sm'

  const listBoxNode = (
    <ListBox
      aria-label={ariaLabel ?? (typeof label === 'string' ? label : '选项列表')}
      className="max-h-64 overflow-y-auto overscroll-contain p-1"
      renderEmptyState={() => <div className="px-3 py-4 text-center text-xs text-muted">{emptyText}</div>}
    >
      {encodedOptions.map((opt) => (
        <ListBox.Item
          key={opt.key}
          id={opt.key}
          textValue={
            opt.meta ? `${opt.label} ${opt.meta}` : opt.description ? `${opt.label} ${opt.description}` : opt.label
          }
          className="min-h-8 rounded-md py-1.5 ps-2.5 pe-8 text-xs sm:text-sm"
        >
          {opt.meta ? (
            <div className="flex min-w-0 flex-1 items-center justify-between gap-2">
              <span className="truncate">{opt.label}</span>
              <span className="shrink-0 font-mono text-xs text-muted">{opt.meta}</span>
            </div>
          ) : opt.description ? (
            <div className="flex min-w-0 flex-col">
              <Label className="truncate font-normal text-current">{opt.label}</Label>
              <Description className="truncate text-xs text-muted">{opt.description}</Description>
            </div>
          ) : (
            <span className="truncate">{opt.label}</span>
          )}
          <ListBox.ItemIndicator />
        </ListBox.Item>
      ))}
    </ListBox>
  )

  return (
    <Select
      name={name}
      fullWidth={fullWidth}
      isDisabled={disabled}
      isInvalid={isInvalid}
      isRequired={required}
      validationBehavior="aria"
      disabledKeys={disabledKeys}
      placeholder={placeholder}
      value={selectedKey}
      onChange={handleSelectionChange}
      onOpenChange={(open) => {
        // 退出动画还未结束就重新打开时，复用旧弹层会丢失焦点，导致 Escape 无效。
        if (open && popover.current) setPopoverKey((key) => key + 1)
      }}
      onClear={() => {
        onChange('')
      }}
      aria-label={ariaLabel}
      aria-labelledby={ariaLabelledBy}
      aria-describedby={ariaDescribedBy}
      className={`min-w-0 ${className}`.trim()}
    >
      {label !== undefined && label !== null && label !== '' ? (
        <Label className="text-xs font-medium text-foreground">{label}</Label>
      ) : null}

      <Select.Trigger
        id={id}
        data-testid={testId}
        data-value={value}
        className={`w-full max-w-full min-w-0 rounded-md border border-border bg-surface text-foreground transition-colors motion-reduce:transition-none ${triggerSizeClass} ${triggerClassName}`.trim()}
      >
        <Select.Value className="block min-w-0 flex-1 truncate">
          {({ defaultChildren, isPlaceholder }) => {
            if (isPlaceholder) {
              return defaultChildren
            }
            if (selectedOption !== undefined) {
              return (
                <span className="block truncate" title={selectedOption.label}>
                  {selectedOption.label}
                </span>
              )
            }
            return defaultChildren
          }}
        </Select.Value>
        {showClearButton ? <Select.ClearButton className={size === 'sm' ? 'size-4 p-0.5' : undefined} /> : null}
        <Select.Indicator className={size === 'sm' ? 'size-3.5' : undefined} />
      </Select.Trigger>

      <Select.Popover
        key={popoverKey}
        ref={popover}
        className={`min-w-[var(--trigger-width)] rounded-lg border border-separator bg-overlay shadow-overlay ${popoverClassName}`.trim()}
      >
        {isSearchable ? (
          <Autocomplete.Filter filter={contains}>
            <div className="border-b border-separator p-1.5">
              <SearchField aria-label="搜索选项" autoFocus variant="secondary">
                <SearchField.Group className="h-8 min-h-8 rounded-md border border-border bg-surface">
                  <SearchField.SearchIcon />
                  <SearchField.Input placeholder={searchPlaceholder} className="text-xs" />
                  <SearchField.ClearButton />
                </SearchField.Group>
              </SearchField>
            </div>
            {listBoxNode}
          </Autocomplete.Filter>
        ) : (
          listBoxNode
        )}
      </Select.Popover>

      {errorMessage !== undefined && errorMessage !== null && errorMessage !== '' ? (
        <FieldError>{errorMessage}</FieldError>
      ) : description !== undefined && description !== null && description !== '' ? (
        <Description>{description}</Description>
      ) : null}
    </Select>
  )
}
