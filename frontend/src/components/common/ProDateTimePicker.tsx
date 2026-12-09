import { Button, Calendar, DateField, DatePicker, Description, FieldError, Label, Popover } from '@heroui/react'
import {
  CalendarDate,
  CalendarDateTime,
  now,
  parseDate,
  parseDateTime,
  toCalendarDate,
  today,
  type DateValue,
} from '@internationalized/date'
import { Calendar as CalendarIcon, ChevronLeft, ChevronRight, Clock, X } from 'lucide-react'
import { type ComponentProps, type ReactNode, use, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { DateFieldStateContext, DatePickerStateContext, I18nProvider } from 'react-aria-components'

import { DEFAULT_TIME_ZONE } from '@/lib/format'

const HOURS = Array.from({ length: 24 }, (_, idx) => idx)

/** 可选日期时间字段分段未填完整时的统一中文校验提示 */
export const INCOMPLETE_DATETIME_ERROR = '请填写完整的日期和时间，或清空该项'
const MINUTES = Array.from({ length: 60 }, (_, idx) => idx)
const SECONDS = Array.from({ length: 60 }, (_, idx) => idx)
const MONTHS = Array.from({ length: 12 }, (_, idx) => idx + 1)

function pad2(num: number): string {
  return String(num).padStart(2, '0')
}

export function getCurrentShanghaiDateTimeString(): string {
  const current = now(DEFAULT_TIME_ZONE)
  return `${String(current.year)}-${pad2(current.month)}-${pad2(current.day)}T${pad2(current.hour)}:${pad2(current.minute)}`
}

export function getCurrentShanghaiDateString(): string {
  const current = today(DEFAULT_TIME_ZONE)
  return `${String(current.year)}-${pad2(current.month)}-${pad2(current.day)}`
}

export function getCurrentShanghaiMonthString(): string {
  const current = today(DEFAULT_TIME_ZONE)
  return `${String(current.year)}-${pad2(current.month)}`
}

function parseToDateValue(
  raw: string | undefined,
  mode: 'datetime' | 'date',
  granularity: 'minute' | 'second',
): DateValue | null {
  if (!raw) {
    return null
  }
  const trimmed = raw.trim()
  if (trimmed === '') {
    return null
  }
  try {
    if (mode === 'date') {
      const dateOnly = trimmed.slice(0, 10)
      return parseDate(dateOnly)
    }
    const normalized = trimmed.includes(' ') ? trimmed.replace(' ', 'T') : trimmed
    if (/^\d{4}-\d{2}-\d{2}$/.test(normalized)) {
      return parseDateTime(`${normalized}T00:00:00`)
    }
    const match = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})(?::(\d{2}))?/.exec(normalized)
    if (match?.[1]) {
      const sec = granularity === 'second' && match[2] ? match[2] : '00'
      return parseDateTime(`${match[1]}:${sec}`)
    }
    return parseDateTime(normalized)
  } catch {
    return null
  }
}

function formatDateValueOutput(value: DateValue, mode: 'datetime' | 'date', granularity: 'minute' | 'second'): string {
  const dateStr = `${String(value.year)}-${pad2(value.month)}-${pad2(value.day)}`
  if (mode === 'date') {
    return dateStr
  }
  const hour = 'hour' in value ? value.hour : 0
  const minute = 'minute' in value ? value.minute : 0
  if (granularity === 'second') {
    const second = 'second' in value ? value.second : 0
    return `${dateStr}T${pad2(hour)}:${pad2(minute)}:${pad2(second)}`
  }
  return `${dateStr}T${pad2(hour)}:${pad2(minute)}`
}

function ObservedDateSegment({
  segment,
  observeCompleteness,
  onIncompleteChange,
}: {
  segment: ComponentProps<typeof DateField.Segment>['segment']
  observeCompleteness: boolean
  onIncompleteChange: (incomplete: boolean) => void
}) {
  const fieldState = use(DateFieldStateContext)
  const editableSegments = observeCompleteness ? (fieldState?.segments.filter((item) => item.isEditable) ?? []) : []
  const filledCount = editableSegments.filter((item) => !item.isPlaceholder).length
  const incomplete = observeCompleteness && filledCount > 0 && filledCount < editableSegments.length

  useEffect(() => {
    if (!observeCompleteness) {
      return
    }
    onIncompleteChange(incomplete)
  }, [incomplete, observeCompleteness, onIncompleteChange])

  const normalizedSegment = segment.type === 'literal' && segment.text === '/' ? { ...segment, text: '-' } : segment
  return <DateField.Segment segment={normalizedSegment} />
}

interface PopoverBodyProps {
  mode: 'datetime' | 'date'
  granularity: 'minute' | 'second'
  clearable: boolean
  required: boolean
  onClear: () => void
}

function DatePickerPopoverBody({ mode, granularity, clearable, required, onClear }: PopoverBodyProps) {
  const pickerState = use(DatePickerStateContext)

  const activeHour =
    pickerState?.timeValue?.hour ?? (pickerState?.value && 'hour' in pickerState.value ? pickerState.value.hour : 0)
  const activeMinute =
    pickerState?.timeValue?.minute ??
    (pickerState?.value && 'minute' in pickerState.value ? pickerState.value.minute : 0)
  const activeSecond =
    pickerState?.timeValue?.second ??
    (pickerState?.value && 'second' in pickerState.value ? pickerState.value.second : 0)

  const handleSelectHour = (nextHour: number) => {
    if (!pickerState) {
      return
    }
    const baseDate = pickerState.dateValue ?? today(DEFAULT_TIME_ZONE)
    pickerState.setValue(
      new CalendarDateTime(
        baseDate.year,
        baseDate.month,
        baseDate.day,
        nextHour,
        activeMinute,
        granularity === 'second' ? activeSecond : 0,
      ),
    )
  }

  const handleSelectMinute = (nextMinute: number) => {
    if (!pickerState) {
      return
    }
    const baseDate = pickerState.dateValue ?? today(DEFAULT_TIME_ZONE)
    pickerState.setValue(
      new CalendarDateTime(
        baseDate.year,
        baseDate.month,
        baseDate.day,
        activeHour,
        nextMinute,
        granularity === 'second' ? activeSecond : 0,
      ),
    )
  }

  const handleSelectSecond = (nextSecond: number) => {
    if (!pickerState) {
      return
    }
    const baseDate = pickerState.dateValue ?? today(DEFAULT_TIME_ZONE)
    pickerState.setValue(
      new CalendarDateTime(baseDate.year, baseDate.month, baseDate.day, activeHour, activeMinute, nextSecond),
    )
  }

  const handleSetNowOrToday = () => {
    if (!pickerState) {
      return
    }
    if (mode === 'datetime') {
      const shanghaiNow = now(DEFAULT_TIME_ZONE)
      pickerState.setValue(
        new CalendarDateTime(
          shanghaiNow.year,
          shanghaiNow.month,
          shanghaiNow.day,
          shanghaiNow.hour,
          shanghaiNow.minute,
          granularity === 'second' ? shanghaiNow.second : 0,
        ),
      )
    } else {
      pickerState.setValue(today(DEFAULT_TIME_ZONE))
    }
    pickerState.close()
  }

  const handleConfirm = () => {
    if (!pickerState) {
      return
    }
    const baseDate = pickerState.dateValue ?? today(DEFAULT_TIME_ZONE)
    if (mode === 'datetime') {
      pickerState.setValue(
        new CalendarDateTime(
          baseDate.year,
          baseDate.month,
          baseDate.day,
          activeHour,
          activeMinute,
          granularity === 'second' ? activeSecond : 0,
        ),
      )
    } else {
      pickerState.setValue(toCalendarDate(baseDate))
    }
    pickerState.close()
  }

  return (
    <div className="flex flex-col">
      <div className="flex items-stretch">
        <div className="p-3">
          <Calendar aria-label={mode === 'datetime' ? '选择日期' : '选择日期'}>
            <Calendar.Header>
              <Calendar.YearPickerTrigger>
                <Calendar.YearPickerTriggerHeading />
                <Calendar.YearPickerTriggerIndicator />
              </Calendar.YearPickerTrigger>
              <Calendar.NavButton slot="previous" aria-label="上一月" />
              <Calendar.NavButton slot="next" aria-label="下一月" />
            </Calendar.Header>
            <Calendar.Grid>
              <Calendar.GridHeader>{(day) => <Calendar.HeaderCell>{day}</Calendar.HeaderCell>}</Calendar.GridHeader>
              <Calendar.GridBody>{(date) => <Calendar.Cell date={date} />}</Calendar.GridBody>
            </Calendar.Grid>
            <Calendar.YearPickerGrid>
              <Calendar.YearPickerGridBody>
                {({ year }) => <Calendar.YearPickerCell year={year} />}
              </Calendar.YearPickerGridBody>
            </Calendar.YearPickerGrid>
          </Calendar>
        </div>

        {mode === 'datetime' ? (
          <div className="flex flex-col border-l border-separator">
            <div className="flex items-center justify-center gap-1 border-b border-separator px-2 py-2 text-xs font-medium text-muted">
              <Clock className="size-3.5" aria-hidden="true" />
              <span className="tabular-nums">
                {pad2(activeHour)}:{pad2(activeMinute)}
                {granularity === 'second' ? `:${pad2(activeSecond)}` : ''}
              </span>
            </div>
            <div
              className={`grid divide-x divide-separator ${granularity === 'second' ? 'grid-cols-3' : 'grid-cols-2'}`}
            >
              <div
                role="listbox"
                aria-label="选择小时"
                className="flex h-[228px] w-14 flex-col gap-0.5 overflow-y-auto overscroll-contain p-1"
              >
                <span className="px-1 py-0.5 text-center text-[11px] font-medium text-muted">时</span>
                {HOURS.map((hour) => {
                  const selected = hour === activeHour
                  return (
                    <button
                      key={hour}
                      type="button"
                      role="option"
                      aria-selected={selected}
                      onClick={() => {
                        handleSelectHour(hour)
                      }}
                      className={`flex h-7 shrink-0 items-center justify-center rounded-md text-xs tabular-nums transition-colors focus-visible:outline-2 focus-visible:outline-accent motion-reduce:transition-none ${
                        selected
                          ? 'bg-accent-soft font-medium text-accent-soft-foreground'
                          : 'text-foreground hover:bg-surface-secondary'
                      }`}
                    >
                      {pad2(hour)}
                    </button>
                  )
                })}
              </div>
              <div
                role="listbox"
                aria-label="选择分钟"
                className="flex h-[228px] w-14 flex-col gap-0.5 overflow-y-auto overscroll-contain p-1"
              >
                <span className="px-1 py-0.5 text-center text-[11px] font-medium text-muted">分</span>
                {MINUTES.map((minute) => {
                  const selected = minute === activeMinute
                  return (
                    <button
                      key={minute}
                      type="button"
                      role="option"
                      aria-selected={selected}
                      onClick={() => {
                        handleSelectMinute(minute)
                      }}
                      className={`flex h-7 shrink-0 items-center justify-center rounded-md text-xs tabular-nums transition-colors focus-visible:outline-2 focus-visible:outline-accent motion-reduce:transition-none ${
                        selected
                          ? 'bg-accent-soft font-medium text-accent-soft-foreground'
                          : 'text-foreground hover:bg-surface-secondary'
                      }`}
                    >
                      {pad2(minute)}
                    </button>
                  )
                })}
              </div>
              {granularity === 'second' ? (
                <div
                  role="listbox"
                  aria-label="选择秒"
                  className="flex h-[228px] w-14 flex-col gap-0.5 overflow-y-auto overscroll-contain p-1"
                >
                  <span className="px-1 py-0.5 text-center text-[11px] font-medium text-muted">秒</span>
                  {SECONDS.map((second) => {
                    const selected = second === activeSecond
                    return (
                      <button
                        key={second}
                        type="button"
                        role="option"
                        aria-selected={selected}
                        onClick={() => {
                          handleSelectSecond(second)
                        }}
                        className={`flex h-7 shrink-0 items-center justify-center rounded-md text-xs tabular-nums transition-colors focus-visible:outline-2 focus-visible:outline-accent motion-reduce:transition-none ${
                          selected
                            ? 'bg-accent-soft font-medium text-accent-soft-foreground'
                            : 'text-foreground hover:bg-surface-secondary'
                        }`}
                      >
                        {pad2(second)}
                      </button>
                    )
                  })}
                </div>
              ) : null}
            </div>
          </div>
        ) : null}
      </div>

      <div className="flex items-center justify-between gap-2 border-t border-separator px-3 py-2">
        <Button type="button" size="sm" variant="ghost" className="text-link" onPress={handleSetNowOrToday}>
          {mode === 'datetime' ? '此刻' : '今天'}
        </Button>
        <div className="flex items-center gap-1.5">
          {clearable && !required ? (
            <Button type="button" size="sm" variant="outline" onPress={onClear}>
              清空
            </Button>
          ) : null}
          <Button type="button" size="sm" variant="primary" onPress={handleConfirm}>
            确定
          </Button>
        </div>
      </div>
    </div>
  )
}

export interface ProDateTimePickerProps {
  id?: string
  name?: string
  label?: ReactNode
  description?: ReactNode
  error?: string | null
  mode?: 'datetime' | 'date'
  granularity?: 'minute' | 'second'
  value: string
  onChange: (value: string) => void
  onIncompleteChange?: (incomplete: boolean) => void
  onBlur?: () => void
  minValue?: string
  maxValue?: string
  disabled?: boolean
  required?: boolean
  clearable?: boolean
  isInvalid?: boolean
  size?: 'sm' | 'md'
  fullWidth?: boolean
  className?: string
  'aria-label'?: string
  'aria-labelledby'?: string
  'aria-describedby'?: string
  'data-testid'?: string
}

export function ProDateTimePicker({
  id,
  name,
  label,
  description,
  error,
  mode = 'datetime',
  granularity = 'minute',
  value,
  onChange,
  onIncompleteChange,
  onBlur,
  minValue,
  maxValue,
  disabled = false,
  required = false,
  clearable = true,
  isInvalid = false,
  size = 'md',
  fullWidth = true,
  className = '',
  'aria-label': ariaLabel,
  'aria-labelledby': ariaLabelledBy,
  'aria-describedby': ariaDescribedBy,
  'data-testid': testId,
}: ProDateTimePickerProps) {
  const [isOpen, setIsOpen] = useState(false)
  const [resetEpoch, setResetEpoch] = useState(0)
  const [isIncomplete, setIsIncomplete] = useState(false)
  const [prevValue, setPrevValue] = useState(value)
  const [selfEmittedEmpty, setSelfEmittedEmpty] = useState(false)

  if (value !== prevValue) {
    setPrevValue(value)
    if (value === '' && !selfEmittedEmpty) {
      setResetEpoch((prev) => prev + 1)
      setIsIncomplete(false)
    } else if (value !== '') {
      setSelfEmittedEmpty(false)
      setIsIncomplete(false)
    }
  }

  const parsedValue = useMemo(() => parseToDateValue(value, mode, granularity), [granularity, mode, value])
  const parsedMin = useMemo(
    () => parseToDateValue(minValue, mode, granularity) ?? undefined,
    [granularity, minValue, mode],
  )
  const parsedMax = useMemo(
    () => parseToDateValue(maxValue, mode, granularity) ?? undefined,
    [granularity, maxValue, mode],
  )

  const placeholderValue = useMemo<DateValue>(() => {
    const shanghaiNow = now(DEFAULT_TIME_ZONE)
    if (mode === 'date') {
      return new CalendarDate(shanghaiNow.year, shanghaiNow.month, shanghaiNow.day)
    }
    return new CalendarDateTime(shanghaiNow.year, shanghaiNow.month, shanghaiNow.day, 0, 0)
  }, [mode])

  const onIncompleteChangeRef = useRef(onIncompleteChange)
  useEffect(() => {
    onIncompleteChangeRef.current = onIncompleteChange
  }, [onIncompleteChange])
  const lastReportedIncompleteRef = useRef(false)

  const handleIncompleteObserved = useCallback((nextIncomplete: boolean) => {
    setIsIncomplete((prev) => (prev === nextIncomplete ? prev : nextIncomplete))
    if (lastReportedIncompleteRef.current !== nextIncomplete) {
      lastReportedIncompleteRef.current = nextIncomplete
      onIncompleteChangeRef.current?.(nextIncomplete)
    }
  }, [])

  const handleDateChange = (next: DateValue | null) => {
    if (next === null) {
      setSelfEmittedEmpty(true)
      onChange('')
      return
    }
    setSelfEmittedEmpty(false)
    handleIncompleteObserved(false)
    onChange(formatDateValueOutput(next, mode, granularity))
  }

  const handleClear = () => {
    setSelfEmittedEmpty(false)
    setResetEpoch((prev) => prev + 1)
    handleIncompleteObserved(false)
    onChange('')
    setIsOpen(false)
  }

  const hasErrorText = typeof error === 'string' && error.trim().length > 0
  const effectiveInvalid = isInvalid || hasErrorText || isIncomplete
  const showInlineClear = clearable && !required && !disabled && (value.trim() !== '' || isIncomplete)
  const groupHeightClass = size === 'sm' ? 'h-7 min-h-7 text-xs' : 'h-8 min-h-8 text-sm'

  return (
    <I18nProvider locale="zh-CN">
      <DatePicker
        key={resetEpoch}
        id={id}
        name={name}
        value={parsedValue}
        placeholderValue={placeholderValue}
        minValue={parsedMin}
        maxValue={parsedMax}
        granularity={mode === 'date' ? 'day' : granularity}
        hourCycle={24}
        shouldForceLeadingZeros
        shouldCloseOnSelect={mode === 'date'}
        isOpen={isOpen}
        onOpenChange={setIsOpen}
        onChange={handleDateChange}
        onBlur={onBlur}
        isDisabled={disabled}
        isRequired={required}
        isInvalid={effectiveInvalid}
        validationBehavior="aria"
        aria-label={ariaLabel}
        aria-labelledby={ariaLabelledBy}
        aria-describedby={ariaDescribedBy}
        data-testid={testId}
        data-value={value}
        data-incomplete={isIncomplete ? 'true' : 'false'}
        className={`${fullWidth ? 'w-full' : ''} ${className}`.trim()}
      >
        {label !== undefined && label !== null && label !== '' ? (
          <Label className="text-xs font-medium text-foreground">{label}</Label>
        ) : null}

        <DateField.Group
          fullWidth={fullWidth}
          className={`rounded-md border border-border bg-surface ${groupHeightClass}`.trim()}
        >
          <DateField.Input className="tabular-nums">
            {(segment) => (
              <ObservedDateSegment
                segment={segment}
                observeCompleteness={segment.type === 'year'}
                onIncompleteChange={handleIncompleteObserved}
              />
            )}
          </DateField.Input>
          <DateField.Suffix className="flex items-center gap-0.5">
            {showInlineClear ? (
              <button
                type="button"
                aria-label={mode === 'datetime' ? '清空日期时间' : '清空日期'}
                onClick={(event) => {
                  event.stopPropagation()
                  handleClear()
                }}
                className="inline-flex size-5 items-center justify-center rounded-sm text-muted transition-colors hover:bg-surface-secondary hover:text-foreground focus-visible:outline-2 focus-visible:outline-accent motion-reduce:transition-none"
              >
                <X className="size-3.5" aria-hidden="true" />
              </button>
            ) : null}
            <DatePicker.Trigger aria-label={mode === 'datetime' ? '打开日期时间选择器' : '打开日期选择器'}>
              <DatePicker.TriggerIndicator>
                <CalendarIcon className="size-3.5 text-muted" aria-hidden="true" />
              </DatePicker.TriggerIndicator>
            </DatePicker.Trigger>
          </DateField.Suffix>
        </DateField.Group>

        {hasErrorText ? (
          <FieldError>{error}</FieldError>
        ) : description !== undefined && description !== null && description !== '' ? (
          <Description>{description}</Description>
        ) : null}

        <DatePicker.Popover className="rounded-lg border border-separator bg-overlay p-0 shadow-overlay">
          <DatePickerPopoverBody
            mode={mode}
            granularity={granularity}
            clearable={clearable}
            required={required}
            onClear={handleClear}
          />
        </DatePicker.Popover>
      </DatePicker>
    </I18nProvider>
  )
}

export interface ProMonthPickerProps {
  id?: string
  value: string
  onChange: (value: string) => void
  disabled?: boolean
  clearable?: boolean
  placeholder?: string
  size?: 'sm' | 'md'
  className?: string
  'aria-label'?: string
  'data-testid'?: string
}

function parseYearMonth(raw: string): { year: number; month: number } {
  const match = /^(\d{4})-(\d{2})$/.exec(raw.trim())
  if (match?.[1] && match[2]) {
    const year = Number.parseInt(match[1], 10)
    const month = Number.parseInt(match[2], 10)
    if (year >= 1970 && year <= 2100 && month >= 1 && month <= 12) {
      return { year, month }
    }
  }
  const current = today(DEFAULT_TIME_ZONE)
  return { year: current.year, month: current.month }
}

function isValidYearMonth(raw: string): boolean {
  const match = /^(\d{4})-(\d{2})$/.exec(raw.trim())
  if (!match?.[1] || !match[2]) {
    return false
  }
  const year = Number.parseInt(match[1], 10)
  const month = Number.parseInt(match[2], 10)
  return year >= 1970 && year <= 2100 && month >= 1 && month <= 12
}

export function ProMonthPicker({
  id,
  value,
  onChange,
  disabled = false,
  clearable = false,
  placeholder = '全部月份',
  size = 'md',
  className = '',
  'aria-label': ariaLabel = '选择统计月份',
  'data-testid': testId,
}: ProMonthPickerProps) {
  const hasValue = isValidYearMonth(value)
  const parsed = useMemo(() => parseYearMonth(value), [value])
  const [isOpen, setIsOpen] = useState(false)
  const [viewYear, setViewYear] = useState(parsed.year)

  const currentShanghai = today(DEFAULT_TIME_ZONE)
  const sizeClass = size === 'sm' ? 'h-7 px-2 text-xs' : 'h-8 px-2.5 text-xs sm:text-sm'

  const handleOpenChange = (nextOpen: boolean) => {
    if (nextOpen) {
      setViewYear(parsed.year)
    }
    setIsOpen(nextOpen)
  }

  return (
    <Popover isOpen={isOpen} onOpenChange={handleOpenChange}>
      <Button
        id={id}
        type="button"
        variant="outline"
        isDisabled={disabled}
        aria-label={ariaLabel}
        data-testid={testId}
        data-value={value}
        className={`inline-flex items-center justify-between gap-2 rounded-md border border-border bg-surface font-normal text-foreground tabular-nums ${sizeClass} ${className}`.trim()}
      >
        {clearable && !hasValue ? (
          <span className="text-muted">{placeholder}</span>
        ) : (
          <span>
            {parsed.year}年{pad2(parsed.month)}月
          </span>
        )}
        <CalendarIcon className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
      </Button>

      <Popover.Content
        placement="bottom start"
        offset={6}
        className="w-60 rounded-lg border border-separator bg-overlay p-0 shadow-overlay"
      >
        <Popover.Dialog className="p-0" aria-label={ariaLabel}>
          <div className="flex items-center justify-between border-b border-separator px-2.5 py-2">
            <Button
              isIconOnly
              size="sm"
              variant="ghost"
              aria-label="上一年"
              onPress={() => {
                setViewYear((prev) => prev - 1)
              }}
            >
              <ChevronLeft className="size-4" aria-hidden="true" />
            </Button>
            <span className="text-sm font-medium text-foreground tabular-nums">{viewYear}年</span>
            <Button
              isIconOnly
              size="sm"
              variant="ghost"
              aria-label="下一年"
              onPress={() => {
                setViewYear((prev) => prev + 1)
              }}
            >
              <ChevronRight className="size-4" aria-hidden="true" />
            </Button>
          </div>

          <div className="grid grid-cols-3 gap-1.5 p-2.5">
            {MONTHS.map((month) => {
              const isSelected = (!clearable || hasValue) && viewYear === parsed.year && month === parsed.month
              const isCurrent = viewYear === currentShanghai.year && month === currentShanghai.month
              return (
                <button
                  key={month}
                  type="button"
                  onClick={() => {
                    onChange(`${String(viewYear)}-${pad2(month)}`)
                    setIsOpen(false)
                  }}
                  className={`h-8 rounded-md text-xs tabular-nums transition-colors focus-visible:outline-2 focus-visible:outline-accent motion-reduce:transition-none ${
                    isSelected
                      ? 'bg-accent font-medium text-accent-foreground'
                      : isCurrent
                        ? 'border border-accent text-accent-soft-foreground hover:bg-accent-soft'
                        : 'text-foreground hover:bg-surface-secondary'
                  }`}
                >
                  {month}月
                </button>
              )
            })}
          </div>

          <div className="flex items-center justify-between border-t border-separator px-2.5 py-1.5">
            {clearable && hasValue ? (
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  onChange('')
                  setIsOpen(false)
                }}
              >
                清空
              </Button>
            ) : (
              <span />
            )}
            <Button
              type="button"
              size="sm"
              variant="ghost"
              className="text-link"
              onPress={() => {
                onChange(getCurrentShanghaiMonthString())
                setIsOpen(false)
              }}
            >
              本月
            </Button>
          </div>
        </Popover.Dialog>
      </Popover.Content>
    </Popover>
  )
}
