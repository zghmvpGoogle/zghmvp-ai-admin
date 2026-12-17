import type { DashboardWidget, DashboardWidgetPosition } from '@/api/generated/model'

export const DASHBOARD_GRID_COLUMNS = 12
export const MIN_WIDGET_WIDTH = 3
export const MAX_WIDGET_WIDTH = 12
export const MIN_WIDGET_HEIGHT = 2
export const MAX_WIDGET_HEIGHT = 12

export function clampWidgetPosition(pos: DashboardWidgetPosition | undefined): DashboardWidgetPosition {
  const w = Math.max(MIN_WIDGET_WIDTH, Math.min(MAX_WIDGET_WIDTH, Math.round(pos?.w ?? 6)))
  const h = Math.max(MIN_WIDGET_HEIGHT, Math.min(MAX_WIDGET_HEIGHT, Math.round(pos?.h ?? 4)))
  const x = Math.max(0, Math.min(DASHBOARD_GRID_COLUMNS - w, Math.round(pos?.x ?? 0)))
  const y = Math.max(0, Math.round(pos?.y ?? 0))
  return { x, y, w, h }
}

export function positionsOverlap(a: DashboardWidgetPosition, b: DashboardWidgetPosition): boolean {
  const ax = a.x ?? 0
  const ay = a.y ?? 0
  const aw = a.w ?? 6
  const ah = a.h ?? 4
  const bx = b.x ?? 0
  const by = b.y ?? 0
  const bw = b.w ?? 6
  const bh = b.h ?? 4
  return ax < bx + bw && ax + aw > bx && ay < by + bh && ay + ah > by
}

/**
 * 确定性 12 列防重叠解算器：保持 pinnedId 的坐标，将与之碰撞的组件顺势下移，确保结果零重叠且合法。
 */
export function resolveDashboardCollisions(
  widgets: readonly DashboardWidget[],
  pinnedWidgetId?: string,
): DashboardWidget[] {
  const cloned = widgets.map((w) => ({
    ...w,
    position: clampWidgetPosition(w.position),
  }))

  const orderedIndices = cloned
    .map((w, idx) => ({ idx, w }))
    .sort((a, b) => {
      if (a.w.widget_id === pinnedWidgetId) return -1
      if (b.w.widget_id === pinnedWidgetId) return 1
      const dy = (a.w.position.y ?? 0) - (b.w.position.y ?? 0)
      if (dy !== 0) return dy
      return (a.w.position.x ?? 0) - (b.w.position.x ?? 0)
    })

  const placed: DashboardWidgetPosition[] = []
  for (const entry of orderedIndices) {
    const widget = cloned[entry.idx]
    if (!widget) continue
    let candidate = clampWidgetPosition(widget.position)
    let guard = 0
    while (placed.some((other) => positionsOverlap(candidate, other)) && guard < 200) {
      let nextY = (candidate.y ?? 0) + 1
      for (const other of placed) {
        if (positionsOverlap(candidate, other)) {
          nextY = Math.max(nextY, (other.y ?? 0) + (other.h ?? 4))
        }
      }
      candidate = { ...candidate, y: nextY }
      guard += 1
    }
    widget.position = candidate
    placed.push(candidate)
  }

  return cloned
}

/** 将指定组件移动到新网格坐标 (nextX, nextY)，并自动解算碰撞。 */
export function moveWidgetToGrid(
  widgets: readonly DashboardWidget[],
  widgetId: string,
  nextX: number,
  nextY: number,
): DashboardWidget[] {
  const updated = widgets.map((w) => {
    if (w.widget_id !== widgetId) return w
    const pos = clampWidgetPosition(w.position)
    return {
      ...w,
      position: clampWidgetPosition({
        ...pos,
        x: nextX,
        y: nextY,
      }),
    }
  })
  return resolveDashboardCollisions(updated, widgetId)
}

/** 调整指定组件网格宽高 (nextW, nextH)，并自动解算碰撞。 */
export function resizeWidgetToGrid(
  widgets: readonly DashboardWidget[],
  widgetId: string,
  nextW: number,
  nextH: number,
): DashboardWidget[] {
  const updated = widgets.map((w) => {
    if (w.widget_id !== widgetId) return w
    const pos = clampWidgetPosition(w.position)
    const clampedW = Math.max(MIN_WIDGET_WIDTH, Math.min(MAX_WIDGET_WIDTH, Math.round(nextW)))
    const clampedH = Math.max(MIN_WIDGET_HEIGHT, Math.min(MAX_WIDGET_HEIGHT, Math.round(nextH)))
    const clampedX = Math.max(0, Math.min(DASHBOARD_GRID_COLUMNS - clampedW, pos.x ?? 0))
    return {
      ...w,
      position: { x: clampedX, y: pos.y ?? 0, w: clampedW, h: clampedH },
    }
  })
  return resolveDashboardCollisions(updated, widgetId)
}

/** 键盘无障碍微调：方向键移动位置，Shift+方向键缩放宽高。 */
export function nudgeWidgetWithKeyboard(
  widgets: readonly DashboardWidget[],
  widgetId: string,
  key: 'ArrowLeft' | 'ArrowRight' | 'ArrowUp' | 'ArrowDown',
  resize: boolean,
): { widgets: DashboardWidget[]; announcement: string } | null {
  const target = widgets.find((w) => w.widget_id === widgetId)
  if (!target) return null
  const pos = clampWidgetPosition(target.position)
  const curX = pos.x ?? 0
  const curY = pos.y ?? 0
  const curW = pos.w ?? 6
  const curH = pos.h ?? 4

  if (resize) {
    const nextW = key === 'ArrowRight' ? curW + 1 : key === 'ArrowLeft' ? curW - 1 : curW
    const nextH = key === 'ArrowDown' ? curH + 1 : key === 'ArrowUp' ? curH - 1 : curH
    const next = resizeWidgetToGrid(widgets, widgetId, nextW, nextH)
    const after = next.find((w) => w.widget_id === widgetId)?.position ?? pos
    return {
      widgets: next,
      announcement: `已调整组件「${target.title}」尺寸为 ${String(after.w ?? curW)} 列 × ${String(after.h ?? curH)} 行`,
    }
  }

  const nextX = key === 'ArrowRight' ? curX + 1 : key === 'ArrowLeft' ? curX - 1 : curX
  const nextY = key === 'ArrowDown' ? curY + 1 : key === 'ArrowUp' ? curY - 1 : curY
  const next = moveWidgetToGrid(widgets, widgetId, nextX, nextY)
  const after = next.find((w) => w.widget_id === widgetId)?.position ?? pos
  return {
    widgets: next,
    announcement: `已移动组件「${target.title}」至第 ${String((after.x ?? 0) + 1)} 列、第 ${String((after.y ?? 0) + 1)} 行`,
  }
}

/** 一键自动紧凑重排 12 列网格布局（消除空白行并保持从左到右流畅阅读序）。 */
export function autoPackDashboardWidgets(widgets: readonly DashboardWidget[]): DashboardWidget[] {
  let cursorX = 0
  let cursorY = 0
  let rowMaxH = 0
  return widgets.map((w) => {
    const pos = clampWidgetPosition(w.position)
    const width = pos.w ?? 6
    const height = pos.h ?? 4
    if (cursorX + width > DASHBOARD_GRID_COLUMNS) {
      cursorX = 0
      cursorY += Math.max(rowMaxH, MIN_WIDGET_HEIGHT)
      rowMaxH = 0
    }
    const placed: DashboardWidgetPosition = { x: cursorX, y: cursorY, w: width, h: height }
    cursorX += width
    rowMaxH = Math.max(rowMaxH, height)
    return { ...w, position: placed }
  })
}
