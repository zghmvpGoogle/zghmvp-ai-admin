import { Button } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import { Clock, LogOut, ShieldAlert } from 'lucide-react'
import { useEffect, useState } from 'react'
import { useStore } from 'zustand'

import { ProChip } from '@/components/common/ProChip'
import { isGloballyHandledClientError } from '@/lib/api-client'
import { formatDateTime, formatRemainingDuration } from '@/lib/format'
import { SESSION_ROUTES, sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface SupportSessionBannerProps {
  sessionManager?: SessionManager
}

export function SupportSessionBanner({ sessionManager = defaultSessionManager }: SupportSessionBannerProps) {
  const router = useRouter()
  const session = useStore(sessionManager.store, (state) => state.session)
  const support = session?.support ?? null
  const [nowMs, setNowMs] = useState<number>(() => Date.now())
  const [isExiting, setIsExiting] = useState(false)

  useEffect(() => {
    if (support === null) {
      return
    }
    const timer = window.setInterval(() => {
      setNowMs(Date.now())
    }, 1_000)
    return () => {
      window.clearInterval(timer)
    }
  }, [support])

  if (support === null) {
    return null
  }

  const remainingText = formatRemainingDuration(support.expires_at, { nowMs, expiredText: '已到期' })
  const expiresAtText = formatDateTime(support.expires_at)

  return (
    <div
      role="status"
      aria-label="排障模式横幅"
      data-testid="support-session-banner"
      className="flex flex-wrap items-center justify-between gap-2 border-b border-warning-border bg-warning-soft px-4 py-2 text-xs text-warning-soft-foreground"
    >
      <div className="flex flex-wrap items-center gap-2">
        <ShieldAlert className="size-4 shrink-0" aria-hidden="true" />
        <ProChip tone="warning">排障模式 · 只读</ProChip>
        <span className="font-medium">
          目标租户：{support.tenant_name} · 授权人：{support.grantor_display_name}
        </span>
        <span className="inline-flex items-center gap-1 tabular-nums" data-testid="support-session-countdown">
          <Clock className="size-3.5 shrink-0" aria-hidden="true" />
          <span>到期时间：{expiresAtText}</span>
          <span className="font-semibold">（{remainingText}）</span>
        </span>
      </div>

      <Button
        type="button"
        size="sm"
        variant="outline"
        isPending={isExiting}
        data-testid="exit-support-session-btn"
        onPress={() => {
          if (isExiting) {
            return
          }
          void (async () => {
            setIsExiting(true)
            try {
              if (session?.can_enter_platform) {
                await sessionManager.enterPlatformWorkspace()
                return
              }
              await router.navigate({ href: SESSION_ROUTES.selectTenant })
            } catch (error) {
              if (isGloballyHandledClientError(error)) {
                return
              }
              await router.navigate({ href: SESSION_ROUTES.selectTenant })
            } finally {
              setIsExiting(false)
            }
          })()
        }}
      >
        <LogOut className="size-3.5" aria-hidden="true" />
        退出排障
      </Button>
    </div>
  )
}
