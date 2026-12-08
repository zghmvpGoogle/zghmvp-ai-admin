import { type RefObject, useEffect, useState } from 'react'

export interface TableScrollPingState {
  pingLeft: boolean
  pingRight: boolean
}

const SCROLL_EPSILON_PX = 1

/**
 * 监听表格横向滚动容器的溢出与滚动位置，返回左右固定列阴影开关状态：
 * - `pingLeft`: `scrollLeft > 1`（左侧存在已滚出的隐藏列）
 * - `pingRight`: `scrollLeft + clientWidth < scrollWidth - 1`（右侧仍存在未滚到的隐藏列）
 */
export function useTableScrollPing(
  scrollContainerRef: RefObject<HTMLElement | null>,
  measureKey?: string | number,
): TableScrollPingState {
  const [state, setState] = useState<TableScrollPingState>({
    pingLeft: false,
    pingRight: false,
  })

  useEffect(() => {
    const el = scrollContainerRef.current
    if (!el) {
      return
    }

    const measure = () => {
      const nextLeft = el.scrollLeft > SCROLL_EPSILON_PX
      const nextRight = el.scrollLeft + el.clientWidth < el.scrollWidth - SCROLL_EPSILON_PX
      setState((prev) =>
        prev.pingLeft === nextLeft && prev.pingRight === nextRight
          ? prev
          : { pingLeft: nextLeft, pingRight: nextRight },
      )
    }

    measure()
    const rafId = typeof requestAnimationFrame === 'function' ? requestAnimationFrame(measure) : 0

    el.addEventListener('scroll', measure, { passive: true })
    window.addEventListener('resize', measure, { passive: true })

    let resizeObserver: ResizeObserver | null = null
    if (typeof ResizeObserver !== 'undefined') {
      resizeObserver = new ResizeObserver(measure)
      resizeObserver.observe(el)
      if (el.firstElementChild) {
        resizeObserver.observe(el.firstElementChild)
      }
    }

    return () => {
      if (rafId !== 0 && typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(rafId)
      }
      el.removeEventListener('scroll', measure)
      window.removeEventListener('resize', measure)
      resizeObserver?.disconnect()
    }
  }, [scrollContainerRef, measureKey])

  return state
}
