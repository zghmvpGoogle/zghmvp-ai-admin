import { useEffect, useId, useRef, useState } from 'react'
import { useStore } from 'zustand'

import type { WatermarkDisplayInfo } from '@/api/generated/model'
import { formatDateTimeMinute } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

const SVG_NS = 'http://www.w3.org/2000/svg'
const WATERMARK_CLASS_NAME = 'page-watermark-overlay'
const WATERMARK_TICK_INTERVAL_MS = 60_000

export interface PageWatermarkProps {
  sessionManager?: SessionManager
  /** 仅用于单测覆盖，业务布局直接读取当前会话的 display.watermark */
  watermarkOverride?: WatermarkDisplayInfo | null
  now?: () => Date
}

function buildWatermarkOverlayElement(fullText: string, patternId: string): HTMLDivElement {
  const overlay = document.createElement('div')
  overlay.setAttribute('data-testid', 'page-watermark')
  overlay.setAttribute('data-watermark-text', fullText)
  overlay.setAttribute('aria-hidden', 'true')
  overlay.className = WATERMARK_CLASS_NAME

  const svg = document.createElementNS(SVG_NS, 'svg')
  svg.setAttribute('width', '100%')
  svg.setAttribute('height', '100%')
  svg.setAttribute('aria-hidden', 'true')
  svg.setAttribute('focusable', 'false')

  const defs = document.createElementNS(SVG_NS, 'defs')
  const pattern = document.createElementNS(SVG_NS, 'pattern')
  pattern.setAttribute('id', patternId)
  pattern.setAttribute('patternUnits', 'userSpaceOnUse')
  pattern.setAttribute('width', '340')
  pattern.setAttribute('height', '180')

  const text = document.createElementNS(SVG_NS, 'text')
  text.setAttribute('x', '170')
  text.setAttribute('y', '95')
  text.setAttribute('text-anchor', 'middle')
  text.setAttribute('dominant-baseline', 'middle')
  text.setAttribute('fill', 'currentColor')
  text.setAttribute('font-size', '14')
  text.setAttribute('font-weight', '500')
  text.setAttribute('transform', 'rotate(-22 170 95)')
  text.textContent = fullText

  pattern.appendChild(text)
  defs.appendChild(pattern)
  svg.appendChild(defs)

  const rect = document.createElementNS(SVG_NS, 'rect')
  rect.setAttribute('width', '100%')
  rect.setAttribute('height', '100%')
  rect.setAttribute('fill', `url(#${patternId})`)
  svg.appendChild(rect)

  overlay.appendChild(svg)
  return overlay
}

function isOverlayIntact(host: HTMLDivElement, overlay: HTMLDivElement | null, fullText: string): boolean {
  if (overlay === null || overlay.parentElement !== host) {
    return false
  }
  if (
    overlay.className !== WATERMARK_CLASS_NAME ||
    overlay.getAttribute('aria-hidden') !== 'true' ||
    overlay.getAttribute('data-testid') !== 'page-watermark' ||
    overlay.getAttribute('data-watermark-text') !== fullText ||
    overlay.hasAttribute('hidden') ||
    overlay.getAttribute('style') !== null
  ) {
    return false
  }
  const textNode = overlay.querySelector('text')
  return textNode !== null && textNode.textContent === fullText
}

export function PageWatermark({
  sessionManager = defaultSessionManager,
  watermarkOverride,
  now = () => new Date(),
}: PageWatermarkProps) {
  const sessionWatermark = useStore(sessionManager.store, (state) => state.session?.display?.watermark ?? null)
  const watermark = watermarkOverride !== undefined ? watermarkOverride : sessionWatermark
  const isEnabled = Boolean(watermark?.enabled && watermark.text.trim().length > 0)
  const baseText = watermark?.text.trim() ?? ''

  const rawPatternId = useId()
  const patternId = `page-watermark-pattern-${rawPatternId.replaceAll(':', '')}`
  const hostRef = useRef<HTMLDivElement | null>(null)
  const nowRef = useRef(now)

  const [minuteText, setMinuteText] = useState<string>(() => formatDateTimeMinute(now()))

  useEffect(() => {
    nowRef.current = now
  }, [now])

  useEffect(() => {
    if (!isEnabled) {
      return
    }
    const timerId = window.setInterval(() => {
      setMinuteText(formatDateTimeMinute(nowRef.current()))
    }, WATERMARK_TICK_INTERVAL_MS)
    return () => {
      window.clearInterval(timerId)
    }
  }, [isEnabled])

  const fullText = isEnabled ? `${baseText} ${minuteText}` : ''

  useEffect(() => {
    const host = hostRef.current
    if (!isEnabled || host === null) {
      if (host !== null) {
        host.replaceChildren()
      }
      return
    }

    let overlay: HTMLDivElement | null = null
    let restoring = false

    const mountFreshOverlay = () => {
      restoring = true
      try {
        overlay = buildWatermarkOverlayElement(fullText, patternId)
        host.replaceChildren(overlay)
      } finally {
        restoring = false
      }
    }

    mountFreshOverlay()

    const observer = new MutationObserver(() => {
      if (restoring) {
        return
      }
      if (!isOverlayIntact(host, overlay, fullText)) {
        mountFreshOverlay()
      }
    })

    observer.observe(host, {
      childList: true,
      subtree: true,
      attributes: true,
      characterData: true,
    })

    const parent = host.parentElement
    let parentObserver: MutationObserver | null = null
    if (parent !== null) {
      parentObserver = new MutationObserver(() => {
        if (restoring) {
          return
        }
        if (host.parentElement !== parent) {
          restoring = true
          try {
            parent.appendChild(host)
            mountFreshOverlay()
          } finally {
            restoring = false
          }
        }
      })
      parentObserver.observe(parent, { childList: true })
    }

    return () => {
      observer.disconnect()
      parentObserver?.disconnect()
      host.replaceChildren()
    }
  }, [fullText, isEnabled, patternId])

  if (!isEnabled) {
    return null
  }

  return <div ref={hostRef} aria-hidden="true" className="pointer-events-none" />
}
