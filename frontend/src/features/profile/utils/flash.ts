import type { SessionManager } from '@/lib/session-manager'

const pendingNoticeByManager = new WeakMap<SessionManager, string>()

export function setPendingProfileNotice(manager: SessionManager, message: string): void {
  pendingNoticeByManager.set(manager, message)
}

export function consumePendingProfileNotice(manager: SessionManager): string | null {
  const current = pendingNoticeByManager.get(manager) ?? null
  if (current !== null) {
    pendingNoticeByManager.delete(manager)
  }
  return current
}
