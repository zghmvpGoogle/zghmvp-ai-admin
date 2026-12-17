import type { KeyboardEvent as ReactKeyboardEvent, PointerEvent as ReactPointerEvent } from 'react'
import { useCallback, useEffect, useRef } from 'react'

export const CANVAS_PANEL_WIDTHS_STORAGE_KEY = 'zghmvp:ui:canvas-panel-widths:v1'
export const DEFAULT_LEFT_PANEL_WIDTH = 216
export const MIN_LEFT_PANEL_WIDTH = 180
export const MAX_LEFT_PANEL_WIDTH = 320

export const DEFAULT_RIGHT_PANEL_WIDTH = 340
export const MIN_RIGHT_PANEL_WIDTH = 280
export const MAX_RIGHT_PANEL_WIDTH = 520

export const MIN_CENTER_CANVAS_WIDTH = 360
const RESIZER_TRACK_WIDTH = 6

export interface CanvasPanelWidths {
  left: number
  right: number
}

export interface EffectivePanelBounds {
  left: number
  right: number
  maxLeft: number
  maxRight: number
}

/** 按当前容器宽度动态约束左右侧栏最大宽度，确保中等宽屏（约 1024px）仍留出 >= 360px 可操作中央画布。 */
export function resolveEffectivePanelWidths(params: {
  containerWidth: number
  leftVisible: boolean
  rightVisible: boolean
  desiredLeft: number
  desiredRight: number
}): EffectivePanelBounds {
  const { containerWidth, leftVisible, rightVisible, desiredLeft, desiredRight } = params
  const baseLeft = clampWidth(desiredLeft, MIN_LEFT_PANEL_WIDTH, MAX_LEFT_PANEL_WIDTH, DEFAULT_LEFT_PANEL_WIDTH)
  const baseRight = clampWidth(desiredRight, MIN_RIGHT_PANEL_WIDTH, MAX_RIGHT_PANEL_WIDTH, DEFAULT_RIGHT_PANEL_WIDTH)

  if (!Number.isFinite(containerWidth) || containerWidth <= 0) {
    return {
      left: baseLeft,
      right: baseRight,
      maxLeft: MAX_LEFT_PANEL_WIDTH,
      maxRight: MAX_RIGHT_PANEL_WIDTH,
    }
  }

  const resizerAllowance = (leftVisible ? RESIZER_TRACK_WIDTH : 0) + (rightVisible ? RESIZER_TRACK_WIDTH : 0)
  const availableSideBudget = Math.floor(containerWidth - MIN_CENTER_CANVAS_WIDTH - resizerAllowance)

  if (leftVisible && !rightVisible) {
    const maxLeft = Math.max(MIN_LEFT_PANEL_WIDTH, Math.min(MAX_LEFT_PANEL_WIDTH, availableSideBudget))
    return {
      left: clampWidth(baseLeft, MIN_LEFT_PANEL_WIDTH, maxLeft, DEFAULT_LEFT_PANEL_WIDTH),
      right: baseRight,
      maxLeft,
      maxRight: MAX_RIGHT_PANEL_WIDTH,
    }
  }

  if (!leftVisible && rightVisible) {
    const maxRight = Math.max(MIN_RIGHT_PANEL_WIDTH, Math.min(MAX_RIGHT_PANEL_WIDTH, availableSideBudget))
    return {
      left: baseLeft,
      right: clampWidth(baseRight, MIN_RIGHT_PANEL_WIDTH, maxRight, DEFAULT_RIGHT_PANEL_WIDTH),
      maxLeft: MAX_LEFT_PANEL_WIDTH,
      maxRight,
    }
  }

  if (!leftVisible && !rightVisible) {
    return {
      left: baseLeft,
      right: baseRight,
      maxLeft: MAX_LEFT_PANEL_WIDTH,
      maxRight: MAX_RIGHT_PANEL_WIDTH,
    }
  }

  // 左右两侧栏同时展开：保证 left + right <= sideBudget，不挤压中央画布
  const sideBudget = Math.max(MIN_LEFT_PANEL_WIDTH + MIN_RIGHT_PANEL_WIDTH, availableSideBudget)
  let left = baseLeft
  let right = baseRight
  if (left + right > sideBudget) {
    const overflow = left + right - sideBudget
    const shrinkRight = Math.min(right - MIN_RIGHT_PANEL_WIDTH, overflow)
    right -= shrinkRight
    const remainOverflow = overflow - shrinkRight
    if (remainOverflow > 0) {
      left = Math.max(MIN_LEFT_PANEL_WIDTH, left - remainOverflow)
    }
  }
  const maxLeft = Math.max(MIN_LEFT_PANEL_WIDTH, Math.min(MAX_LEFT_PANEL_WIDTH, sideBudget - right))
  const maxRight = Math.max(MIN_RIGHT_PANEL_WIDTH, Math.min(MAX_RIGHT_PANEL_WIDTH, sideBudget - left))
  return { left, right, maxLeft, maxRight }
}

function clampWidth(raw: unknown, min: number, max: number, fallback: number): number {
  if (typeof raw !== 'number' || !Number.isFinite(raw)) return fallback
  return Math.max(min, Math.min(max, Math.round(raw)))
}

/** 仅读取本地纯数值布局偏好（不含任何租户或业务数据），异常或超限时自动回退与限幅。 */
export function loadCanvasPanelWidths(): CanvasPanelWidths {
  try {
    const raw = window.localStorage.getItem(CANVAS_PANEL_WIDTHS_STORAGE_KEY)
    if (!raw) return { left: DEFAULT_LEFT_PANEL_WIDTH, right: DEFAULT_RIGHT_PANEL_WIDTH }
    const parsed: unknown = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object') {
      return { left: DEFAULT_LEFT_PANEL_WIDTH, right: DEFAULT_RIGHT_PANEL_WIDTH }
    }
    const record = parsed as { left?: unknown; right?: unknown }
    return {
      left: clampWidth(record.left, MIN_LEFT_PANEL_WIDTH, MAX_LEFT_PANEL_WIDTH, DEFAULT_LEFT_PANEL_WIDTH),
      right: clampWidth(record.right, MIN_RIGHT_PANEL_WIDTH, MAX_RIGHT_PANEL_WIDTH, DEFAULT_RIGHT_PANEL_WIDTH),
    }
  } catch {
    return { left: DEFAULT_LEFT_PANEL_WIDTH, right: DEFAULT_RIGHT_PANEL_WIDTH }
  }
}

/** 仅持久化纯数值侧栏宽度偏好（自动限幅，静默容忍无存储权限环境）。 */
export function saveCanvasPanelWidths(widths: CanvasPanelWidths): void {
  const safe: CanvasPanelWidths = {
    left: clampWidth(widths.left, MIN_LEFT_PANEL_WIDTH, MAX_LEFT_PANEL_WIDTH, DEFAULT_LEFT_PANEL_WIDTH),
    right: clampWidth(widths.right, MIN_RIGHT_PANEL_WIDTH, MAX_RIGHT_PANEL_WIDTH, DEFAULT_RIGHT_PANEL_WIDTH),
  }
  try {
    window.localStorage.setItem(CANVAS_PANEL_WIDTHS_STORAGE_KEY, JSON.stringify(safe))
  } catch {
    // 隐私模式或禁用存储时降级为仅本次会话内存态
  }
}

export interface CanvasPanelResizerProps {
  side: 'left' | 'right'
  value: number
  min: number
  max: number
  defaultWidth: number
  label: string
  testId: string
  className?: string
  onChange: (nextWidth: number) => void
  onCommit?: (finalWidth: number) => void
}

export function CanvasPanelResizer({
  side,
  value,
  min,
  max,
  defaultWidth,
  label,
  testId,
  className = '',
  onChange,
  onCommit,
}: CanvasPanelResizerProps) {
  const dragRef = useRef<{ startX: number; startWidth: number; latestWidth: number } | null>(null)
  const cleanupRef = useRef<(() => void) | null>(null)

  useEffect(
    () => () => {
      cleanupRef.current?.()
      cleanupRef.current = null
    },
    [],
  )

  const handlePointerDown = useCallback(
    (event: ReactPointerEvent<HTMLDivElement>) => {
      if (event.button !== 0 && event.pointerType === 'mouse') return
      event.preventDefault()
      cleanupRef.current?.()
      const startX = event.clientX
      const startWidth = value
      dragRef.current = { startX, startWidth, latestWidth: startWidth }

      const onMove = (moveEvent: PointerEvent) => {
        const drag = dragRef.current
        if (!drag) return
        const delta = moveEvent.clientX - drag.startX
        const rawNext = side === 'left' ? drag.startWidth + delta : drag.startWidth - delta
        const clamped = Math.max(min, Math.min(max, Math.round(rawNext)))
        if (clamped !== drag.latestWidth) {
          drag.latestWidth = clamped
          onChange(clamped)
        }
      }

      const finish = () => {
        const drag = dragRef.current
        dragRef.current = null
        window.removeEventListener('pointermove', onMove)
        window.removeEventListener('pointerup', finish)
        window.removeEventListener('pointercancel', finish)
        cleanupRef.current = null
        if (drag) onCommit?.(drag.latestWidth)
      }

      window.addEventListener('pointermove', onMove)
      window.addEventListener('pointerup', finish)
      window.addEventListener('pointercancel', finish)
      cleanupRef.current = finish
    },
    [max, min, onChange, onCommit, side, value],
  )

  const handleKeyDown = useCallback(
    (event: ReactKeyboardEvent<HTMLDivElement>) => {
      const step = event.shiftKey ? 32 : 16
      let next: number | null = null
      if (event.key === 'ArrowRight') {
        next = side === 'left' ? value + step : value - step
      } else if (event.key === 'ArrowLeft') {
        next = side === 'left' ? value - step : value + step
      } else if (event.key === 'Home') {
        next = min
      } else if (event.key === 'End') {
        next = max
      } else if (event.key === 'Enter' || event.key === '0') {
        next = defaultWidth
      }
      if (next === null) return
      event.preventDefault()
      const clamped = Math.max(min, Math.min(max, Math.round(next)))
      onChange(clamped)
      onCommit?.(clamped)
    },
    [defaultWidth, max, min, onChange, onCommit, side, value],
  )

  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label={label}
      aria-valuemin={min}
      aria-valuemax={max}
      aria-valuenow={value}
      tabIndex={0}
      data-testid={testId}
      title={`${label}（拖拽或按方向键调整，双击重置）`}
      onPointerDown={handlePointerDown}
      onKeyDown={handleKeyDown}
      onDoubleClick={() => {
        onChange(defaultWidth)
        onCommit?.(defaultWidth)
      }}
      className={`group relative z-10 w-1.5 shrink-0 cursor-col-resize items-center justify-center bg-transparent transition-colors select-none hover:bg-accent/20 focus-visible:bg-accent/30 focus-visible:outline-none ${className}`}
    >
      <span
        aria-hidden
        className="pointer-events-none h-full w-px bg-separator transition-colors group-hover:bg-accent group-focus-visible:bg-accent"
      />
    </div>
  )
}
