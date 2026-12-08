import { Alert, Button, Card, CloseButton } from '@heroui/react'
import { useLocation, useRouter } from '@tanstack/react-router'
import { Lock, LogOut, Moon, PanelLeftClose, PanelLeftOpen, ShieldCheck, Sun } from 'lucide-react'
import { type ReactNode, useEffect, useState } from 'react'
import { useStore } from 'zustand'

import type { SessionMenuItem } from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { SidebarTreeMenu } from '@/components/common/SidebarTreeMenu'
import { NotificationBell } from '@/features/notifications/components/NotificationBell'
import { ReminderHost } from '@/features/notifications/components/ReminderHost'
import { BRAND_THEMES, type BrandTheme } from '@/features/platform/constants'
import { HeaderAccountMenu } from '@/features/session/components/HeaderAccountMenu'
import { WorkspaceShellProvider } from '@/features/session/components/RootErrorFallback'
import { WorkspaceSwitcher } from '@/features/session/components/WorkspaceSwitcher'
import { PageWatermark } from '@/features/settings/components/PageWatermark'
import { TaskIndicator } from '@/features/tasks/components/TaskIndicator'
import { isGloballyHandledClientError } from '@/lib/api-client'
import type { SessionManager } from '@/lib/session-manager'

const PLATFORM_ROUTE_PERMISSION_RULES: ReadonlyArray<{ prefix: string; permission: string }> = [
  { prefix: '/platform/admins', permission: 'platform:admin:read' },
  { prefix: '/platform/accounts', permission: 'platform:account:read' },
  { prefix: '/platform/plans', permission: 'platform:plan:read' },
  { prefix: '/platform/tenants', permission: 'platform:tenant:read' },
  { prefix: '/platform/approvals', permission: 'platform:approval:read' },
  { prefix: '/platform/announcements', permission: 'platform:announcement:read' },
  { prefix: '/platform/ai-providers', permission: 'platform:ai:read' },
  { prefix: '/platform/settings', permission: 'platform:setting:read' },
  { prefix: '/platform/audit', permission: 'platform:audit:read' },
  { prefix: '/platform/ops', permission: 'platform:ops:read' },
]

export function isPlatformPathAuthorized(pathname: string, permissions: readonly string[]): boolean {
  const normalized = normalizePath(pathname)
  for (const rule of PLATFORM_ROUTE_PERMISSION_RULES) {
    if (normalized === rule.prefix || normalized.startsWith(`${rule.prefix}/`)) {
      return permissions.includes(rule.permission)
    }
  }
  return true
}

export interface PlatformLayoutProps {
  sessionManager: SessionManager
  children: ReactNode
}

function readDocumentTheme(): BrandTheme {
  if (typeof document === 'undefined') {
    return BRAND_THEMES.light
  }
  return document.documentElement.getAttribute('data-theme') === BRAND_THEMES.dark
    ? BRAND_THEMES.dark
    : BRAND_THEMES.light
}

function normalizePath(path: string): string {
  if (path.length > 1 && path.endsWith('/')) {
    return path.slice(0, -1)
  }
  return path
}

function getAvatarLabel(displayName: string, username: string): string {
  const trimmed = displayName.trim() || username.trim()
  return trimmed.slice(0, 1).toUpperCase() || '管'
}

export function PlatformLayout({ sessionManager, children }: PlatformLayoutProps) {
  const session = useStore(sessionManager.store, (state) => state.session)
  const router = useRouter()
  const pathname = useLocation({ select: (location) => location.pathname })

  const [sidebarCollapsed, setSidebarCollapsed] = useState(false)
  const [theme, setTheme] = useState<BrandTheme>(readDocumentTheme)
  const [isLoggingOut, setIsLoggingOut] = useState(false)
  const [logoutError, setLogoutError] = useState<string | null>(null)

  useEffect(() => {
    if (typeof document === 'undefined') {
      return
    }
    const observer = new MutationObserver(() => {
      setTheme(readDocumentTheme())
    })
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['data-theme'],
    })
    return () => {
      observer.disconnect()
    }
  }, [])

  const menus: readonly SessionMenuItem[] = session?.menus ?? []
  const permissions: readonly string[] = session?.permissions ?? []
  const account = session?.account
  const displayName = account?.display_name ?? '平台管理员'
  const username = account?.username ?? ''
  const isAuthorized = session === null || isPlatformPathAuthorized(pathname, permissions)

  const handleToggleTheme = () => {
    const nextTheme: BrandTheme = theme === BRAND_THEMES.dark ? BRAND_THEMES.light : BRAND_THEMES.dark
    if (typeof document !== 'undefined') {
      const root = document.documentElement
      root.setAttribute('data-theme-switching', 'true')
      root.setAttribute('data-theme', nextTheme)
      root.getBoundingClientRect()
      if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
        window.requestAnimationFrame(() => {
          window.requestAnimationFrame(() => {
            root.removeAttribute('data-theme-switching')
          })
        })
      } else {
        root.removeAttribute('data-theme-switching')
      }
    }
    setTheme(nextTheme)
  }

  const handleLogout = async () => {
    setLogoutError(null)
    setIsLoggingOut(true)
    try {
      await sessionManager.logoutSession()
    } catch (error) {
      if (!isGloballyHandledClientError(error)) {
        setLogoutError('退出登录失败，请稍后重试')
      }
    } finally {
      setIsLoggingOut(false)
    }
  }

  return (
    <div className="flex min-h-screen flex-col bg-background text-foreground">
      <a
        href="#main-content"
        onClick={(event) => {
          event.preventDefault()
          const target = document.getElementById('main-content')
          if (target) {
            target.focus({ preventScroll: true })
            target.scrollIntoView({ block: 'start' })
          }
        }}
        className="sr-only focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-50 focus:rounded-md focus:bg-accent focus:px-3 focus:py-1.5 focus:text-xs focus:font-medium focus:text-accent-foreground focus:shadow-overlay"
      >
        跳转到主内容
      </a>
      <PageWatermark sessionManager={sessionManager} />
      <header className="sticky top-0 z-20 flex h-[52px] shrink-0 items-center justify-between gap-2 border-b border-separator bg-surface px-3 sm:gap-3 sm:px-4">
        <div className="flex min-w-0 items-center gap-2 sm:gap-3">
          <Button
            isIconOnly
            size="sm"
            variant="ghost"
            aria-label={sidebarCollapsed ? '展开侧边导航' : '收起侧边导航'}
            onPress={() => {
              setSidebarCollapsed((prev) => !prev)
            }}
          >
            {sidebarCollapsed ? (
              <PanelLeftOpen className="size-4" aria-hidden="true" />
            ) : (
              <PanelLeftClose className="size-4" aria-hidden="true" />
            )}
          </Button>

          <div className="flex min-w-0 items-center gap-2 sm:gap-2.5">
            <span
              aria-hidden="true"
              className="flex size-7 shrink-0 items-center justify-center rounded-md bg-accent text-accent-foreground"
            >
              <ShieldCheck className="size-4" />
            </span>
            <span className="hidden truncate text-sm font-semibold tracking-tight text-foreground xl:inline">
              数据分析后台
            </span>
            <span className="hidden h-4 w-px shrink-0 bg-separator xl:inline" aria-hidden="true" />
            <ProChip tone="accent">平台管理</ProChip>
          </div>

          <WorkspaceSwitcher sessionManager={sessionManager} />
        </div>

        <div className="flex shrink-0 items-center gap-1.5 lg:gap-2">
          <NotificationBell workspace="platform" sessionManager={sessionManager} />
          <TaskIndicator workspace="platform" sessionManager={sessionManager} />

          <Button
            size="sm"
            variant="ghost"
            aria-label={theme === BRAND_THEMES.dark ? '切换至亮色模式' : '切换至暗色模式'}
            onPress={handleToggleTheme}
          >
            {theme === BRAND_THEMES.dark ? (
              <>
                <Sun className="size-4" aria-hidden="true" />
                <span className="hidden xl:inline">亮色</span>
              </>
            ) : (
              <>
                <Moon className="size-4" aria-hidden="true" />
                <span className="hidden xl:inline">暗色</span>
              </>
            )}
          </Button>

          <HeaderAccountMenu
            displayName={displayName}
            subtitle={username}
            avatarLabel={getAvatarLabel(displayName, username)}
            testId="platform-current-account"
            isLoggingOut={isLoggingOut}
            onNavigateProfile={() => {
              void router.navigate({ href: '/platform/profile' })
            }}
            onLogout={() => {
              void handleLogout()
            }}
          />

          <Button
            size="sm"
            variant="outline"
            aria-label="退出登录"
            isPending={isLoggingOut}
            onPress={() => {
              void handleLogout()
            }}
          >
            <LogOut className="size-3.5" aria-hidden="true" />
            <span className="hidden lg:inline">退出登录</span>
          </Button>
        </div>
      </header>

      <ReminderHost workspace="platform" sessionManager={sessionManager} />

      <div className="flex min-h-0 flex-1">
        <aside
          aria-label="平台管理侧栏"
          className={`shrink-0 border-r border-separator bg-surface transition-[width] duration-200 motion-reduce:transition-none ${
            sidebarCollapsed ? 'w-[56px]' : 'w-[204px]'
          }`}
        >
          <SidebarTreeMenu
            workspace="platform"
            menus={menus}
            pathname={pathname}
            collapsed={sidebarCollapsed}
            ariaLabel="平台管理导航"
            onNavigate={(path) => {
              void router.navigate({ href: path })
            }}
          />
        </aside>

        <main id="main-content" tabIndex={-1} className="@container min-w-0 flex-1 bg-background p-4 outline-none">
          {logoutError !== null ? (
            <div className="mb-3">
              <Alert status="danger">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>{logoutError}</Alert.Title>
                </Alert.Content>
                <CloseButton
                  aria-label="关闭退出错误提示"
                  onPress={() => {
                    setLogoutError(null)
                  }}
                />
              </Alert>
            </div>
          ) : null}
          {!isAuthorized ? (
            <Card role="region" aria-label="无权限访问" className="rounded-lg border border-separator bg-surface p-10">
              <div className="mx-auto flex max-w-md flex-col items-center gap-3 text-center">
                <span
                  aria-hidden="true"
                  className="flex size-11 items-center justify-center rounded-md border border-separator bg-surface-secondary text-muted"
                >
                  <Lock className="size-5" />
                </span>
                <h1 className="text-base font-semibold text-foreground">无权限访问</h1>
                <p className="text-sm text-muted">
                  当前平台账号缺少访问该页面的权限，请联系平台超级管理员确认权限配置。
                </p>
                {menus[0] ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="primary"
                    onPress={() => {
                      const targetMenu = menus[0]
                      if (targetMenu) {
                        void router.navigate({ href: targetMenu.path })
                      }
                    }}
                  >
                    返回平台首页
                  </Button>
                ) : null}
              </div>
            </Card>
          ) : (
            <WorkspaceShellProvider>{children}</WorkspaceShellProvider>
          )}
        </main>
      </div>
    </div>
  )
}
