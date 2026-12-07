import { useStore } from 'zustand'

import { sessionStore, type SessionStore } from '@/stores/session-store'

export interface SessionNotificationHostProps {
  store?: SessionStore
}

const LEVEL_STYLES = {
  error: 'border-danger-border bg-danger-soft text-danger-soft-foreground',
  warning: 'border-warning-border bg-warning-soft text-warning-soft-foreground',
  info: 'border-accent-border bg-accent-soft text-accent-soft-foreground',
} as const

export function SessionNotificationHost({ store = sessionStore }: SessionNotificationHostProps) {
  const notification = useStore(store, (state) => state.notification)
  const dismissNotification = useStore(store, (state) => state.dismissNotification)

  if (notification === null) {
    return null
  }

  return (
    <div className="pointer-events-none fixed top-4 right-4 left-4 z-50 ms-auto max-w-md sm:left-auto">
      <div
        role="alert"
        aria-live="assertive"
        className={`pointer-events-auto flex items-start justify-between gap-3 rounded-lg border px-4 py-3 text-sm shadow-sm ${LEVEL_STYLES[notification.level]}`}
      >
        <p className="leading-5">{notification.message}</p>
        <button
          type="button"
          onClick={() => {
            dismissNotification(notification.id)
          }}
          className="shrink-0 rounded-sm px-1.5 py-0.5 text-xs font-medium opacity-80 transition-opacity hover:opacity-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent motion-reduce:transition-none"
        >
          关闭
        </button>
      </div>
    </div>
  )
}
