import { Alert, Button, CloseButton } from '@heroui/react'
import { useLocation, useRouter } from '@tanstack/react-router'
import { LayoutGrid, LogOut, Moon, PanelLeftClose, PanelLeftOpen, ShieldCheck, Sun, Users } from 'lucide-react'
import { type MouseEvent, type ReactNode, useEffect, useState } from 'react'
import { useStore } from 'zustand'

import type { SessionMenuItem } from '@/api/generated/model'
import { ProChip } from '@/components/common'
import { BRAND_THEMES, type BrandTheme } from '@/features/platform/constants'
import { WorkspaceSwitcher } from '@/features/session'
import { isStaleSessionResponseError } from '@/lib/api-client'
import type { SessionManager } from '@/lib/session-manager'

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
  if (menuKey === 'platform_admins') {
    return <Users className="size-4 shrink-0" aria-hidden="true" />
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
  const account = session?.account
  const displayName = account?.display_name ?? '平台管理员'
  const username = account?.username ?? ''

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

          <div
            className="flex items-center gap-2 rounded-md border border-separator bg-surface-secondary px-2.5 py-1"
            data-testid="platform-current-account"
          >
            <span
              aria-hidden="true"
              className="flex size-6 shrink-0 items-center justify-center rounded-sm bg-accent-soft text-xs font-semibold text-accent-soft-foreground"
            >
              {getAvatarLabel(displayName, username)}
            </span>
            <div className="flex min-w-0 flex-col leading-tight">
              <span className="max-w-32 truncate text-xs font-medium text-foreground">{displayName}</span>
              {username ? <span className="max-w-32 truncate text-[11px] text-muted">{username}</span> : null}
            </div>
          </div>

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
          {children}
        </main>
      </div>
    </div>
  )
}
