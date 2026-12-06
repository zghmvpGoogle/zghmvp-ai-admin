import { Alert, Button, Card, CloseButton } from '@heroui/react'
import { useLocation, useRouter } from '@tanstack/react-router'
import {
  FileClock,
  Headphones,
  LayoutGrid,
  Lock,
  LogOut,
  Megaphone,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
  ShieldAlert,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Sun,
  UserCog,
  Users,
} from 'lucide-react'
import { type MouseEvent, type ReactNode, useEffect, useState } from 'react'
import { useStore } from 'zustand'

import type { SessionMenuItem } from '@/api/generated/model'
import { ProChip } from '@/components/common'
import { NotificationBell, ReminderHost } from '@/features/notifications'
import { BRAND_THEMES, type BrandTheme } from '@/features/platform/constants'
import { HeaderAccountMenu, WorkspaceSwitcher } from '@/features/session'
import { PageWatermark } from '@/features/settings'
import { TaskIndicator } from '@/features/tasks'
import { isStaleSessionResponseError } from '@/lib/api-client'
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

function isMenuPathActive(currentPathname: string, menuPath: string): boolean {
  const current = normalizePath(currentPathname)
  const target = normalizePath(menuPath)
  return current === target || current.startsWith(`${target}/`)
}

function renderMenuIcon(menuKey: string) {
  if (menuKey === 'platform_admins' || menuKey === 'platform.admins') {
    return <Users className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey === 'platform.accounts' || menuKey.includes('account')) {
    return <UserCog className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey === 'platform.approvals' || menuKey.includes('approval')) {
    return <ShieldAlert className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey === 'platform.announcements' || menuKey.includes('announcement')) {
    return <Megaphone className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey === 'platform.support' || menuKey.includes('support')) {
    return <Headphones className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey === 'platform.ai_providers' || menuKey.includes('ai_provider')) {
    return <Sparkles className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey === 'platform.settings' || menuKey.includes('setting')) {
    return <SlidersHorizontal className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey === 'platform.audit' || menuKey.includes('audit')) {
    return <FileClock className="size-4 shrink-0" aria-hidden="true" />
  }
  return <LayoutGrid className="size-4 shrink-0" aria-hidden="true" />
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
      document.documentElement.setAttribute('data-theme', nextTheme)
    }
    setTheme(nextTheme)
  }

  const handleLogout = async () => {
    setLogoutError(null)
    setIsLoggingOut(true)
    try {
      await sessionManager.logoutSession()
    } catch (error) {
      if (!isStaleSessionResponseError(error)) {
        setLogoutError('退出登录失败，请稍后重试')
      }
    } finally {
      setIsLoggingOut(false)
    }
  }

  const handleMenuClick = (event: MouseEvent<HTMLAnchorElement>, path: string) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) {
      return
    }
    event.preventDefault()
    void router.navigate({ href: path })
  }

  return (
    <div className="flex min-h-screen flex-col bg-background text-foreground">
      <PageWatermark sessionManager={sessionManager} />
      <header className="sticky top-0 z-20 flex h-[52px] shrink-0 items-center justify-between gap-3 border-b border-separator bg-surface px-4">
        <div className="flex min-w-0 items-center gap-3">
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

          <div className="flex min-w-0 items-center gap-2.5">
            <span
              aria-hidden="true"
              className="flex size-7 shrink-0 items-center justify-center rounded-md bg-accent text-accent-foreground"
            >
              <ShieldCheck className="size-4" />
            </span>
            <span className="truncate text-sm font-semibold tracking-tight text-foreground">数据分析后台</span>
            <span className="h-4 w-px shrink-0 bg-separator" aria-hidden="true" />
            <ProChip tone="accent">平台管理</ProChip>
          </div>

          <WorkspaceSwitcher sessionManager={sessionManager} />
        </div>

        <div className="flex shrink-0 items-center gap-2">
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
                <span className="hidden sm:inline">亮色</span>
              </>
            ) : (
              <>
                <Moon className="size-4" aria-hidden="true" />
                <span className="hidden sm:inline">暗色</span>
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
            isPending={isLoggingOut}
            onPress={() => {
              void handleLogout()
            }}
          >
            <LogOut className="size-3.5" aria-hidden="true" />
            退出登录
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
          <nav aria-label="平台管理导航" className="flex flex-col gap-1 p-2">
            {menus.length === 0 ? (
              <p className="px-2 py-3 text-xs text-muted">{sidebarCollapsed ? '—' : '暂无可用菜单'}</p>
            ) : (
              menus.map((menu) => {
                const active = isMenuPathActive(pathname, menu.path)
                return (
                  <a
                    key={menu.key}
                    href={menu.path}
                    aria-current={active ? 'page' : undefined}
                    title={sidebarCollapsed ? menu.title : undefined}
                    onClick={(event) => {
                      handleMenuClick(event, menu.path)
                    }}
                    className={`flex h-10 items-center rounded-md text-sm transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent motion-reduce:transition-none ${
                      sidebarCollapsed ? 'justify-center px-2' : 'gap-2.5 px-3'
                    } ${
                      active
                        ? 'bg-accent-soft font-medium text-accent-soft-foreground'
                        : 'text-foreground hover:bg-surface-secondary'
                    }`}
                  >
                    {renderMenuIcon(menu.key)}
                    {sidebarCollapsed ? (
                      <span className="sr-only">{menu.title}</span>
                    ) : (
                      <span className="truncate">{menu.title}</span>
                    )}
                  </a>
                )
              })
            )}
          </nav>
        </aside>

        <main className="min-w-0 flex-1 bg-background p-4">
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
            <Card
              role="region"
              aria-label="无权限访问"
              className="rounded-lg border border-separator bg-surface p-10 shadow-none"
            >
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
            children
          )}
        </main>
      </div>
    </div>
  )
}
