import { Alert, Button, Card, CloseButton } from '@heroui/react'
import { useLocation, useRouter } from '@tanstack/react-router'
import {
  BookOpen,
  Building2,
  Clock,
  FileClock,
  FileSpreadsheet,
  FolderOpen,
  Headphones,
  KeyRound,
  LayoutGrid,
  Lock,
  LogOut,
  Megaphone,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
  Scale,
  SearchCheck,
  ShieldAlert,
  SlidersHorizontal,
  Sparkles,
  Sun,
  Users,
  UsersRound,
} from 'lucide-react'
import { type MouseEvent, type ReactNode, useEffect, useState } from 'react'
import { useStore } from 'zustand'

import type { SessionMenuItem } from '@/api/generated/model'
import { AiAssistantSidebar, AiAssistantToggleButton } from '@/features/ai'
import { NotificationBell, ReminderHost } from '@/features/notifications'
import { HeaderAccountMenu } from '@/features/session/components/HeaderAccountMenu'
import { WorkspaceSwitcher } from '@/features/session/components/WorkspaceSwitcher'
import { PageWatermark } from '@/features/settings'
import { SupportSessionBanner } from '@/features/support'
import { TaskIndicator } from '@/features/tasks'
import { isStaleSessionResponseError } from '@/lib/api-client'
import type { SessionManager } from '@/lib/session-manager'

const BRAND_LIGHT = 'brand-light'
const BRAND_DARK = 'brand-dark'
type BrandTheme = typeof BRAND_LIGHT | typeof BRAND_DARK

const TENANT_ROUTE_PERMISSION_RULES: ReadonlyArray<{ prefix: string; permission: string }> = [
  { prefix: '/system/departments', permission: 'org:department:read' },
  { prefix: '/system/users', permission: 'user:employee:read' },
  { prefix: '/system/roles', permission: 'role:role:read' },
  { prefix: '/system/groups', permission: 'group:group:read' },
  { prefix: '/system/temporary-grants', permission: 'grant:rule:read' },
  { prefix: '/system/sod-rules', permission: 'grant:sod:read' },
  { prefix: '/system/permission-templates', permission: 'grant:template:read' },
  { prefix: '/system/permission-holders', permission: 'grant:effective:read' },
  { prefix: '/system/approvals', permission: 'approval:request:read' },
  { prefix: '/system/announcements', permission: 'announcement:item:read' },
  { prefix: '/system/support-access', permission: 'support:access:read' },
  { prefix: '/system/dictionaries', permission: 'dictionary:type:read' },
  { prefix: '/system/settings', permission: 'setting:config:read' },
  { prefix: '/system/files', permission: 'file:item:read' },
  { prefix: '/system/audit', permission: 'audit:log:read' },
]

export interface TenantLayoutProps {
  sessionManager: SessionManager
  children: ReactNode
}

function readDocumentTheme(): BrandTheme {
  if (typeof document === 'undefined') {
    return BRAND_LIGHT
  }
  return document.documentElement.getAttribute('data-theme') === BRAND_DARK ? BRAND_DARK : BRAND_LIGHT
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

function renderTenantMenuIcon(menuKey: string) {
  if (menuKey.includes('department') || menuKey.includes('org')) {
    return <Building2 className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('group')) {
    return <UsersRound className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('temporary')) {
    return <Clock className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('sod')) {
    return <Scale className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('template')) {
    return <FileSpreadsheet className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('holder')) {
    return <SearchCheck className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('approval')) {
    return <ShieldAlert className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('announcement')) {
    return <Megaphone className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('support')) {
    return <Headphones className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('user') || menuKey.includes('employee')) {
    return <Users className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('role')) {
    return <KeyRound className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('dict')) {
    return <BookOpen className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey === 'tenant.ai_settings' || menuKey.includes('ai_setting')) {
    return <Sparkles className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('setting')) {
    return <SlidersHorizontal className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('file')) {
    return <FolderOpen className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('audit')) {
    return <FileClock className="size-4 shrink-0" aria-hidden="true" />
  }
  return <LayoutGrid className="size-4 shrink-0" aria-hidden="true" />
}

function getAvatarLabel(name: string): string {
  const trimmed = name.trim()
  return trimmed.slice(0, 1).toUpperCase() || '员'
}

export function isTenantPathAuthorized(
  pathname: string,
  permissions: readonly string[],
  options?: { isSupportSession?: boolean },
): boolean {
  const normalized = normalizePath(pathname)
  if (options?.isSupportSession && (normalized === '/me/delegations' || normalized.startsWith('/me/delegations/'))) {
    return false
  }
  if (normalized === '/system/ai-settings' || normalized.startsWith('/system/ai-settings/')) {
    return permissions.includes('ai:setting:read') || permissions.includes('ai:usage:read')
  }
  for (const rule of TENANT_ROUTE_PERMISSION_RULES) {
    if (normalized === rule.prefix || normalized.startsWith(`${rule.prefix}/`)) {
      return permissions.includes(rule.permission)
    }
  }
  return true
}

export function TenantLayout({ sessionManager, children }: TenantLayoutProps) {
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
  const tenantName = session?.tenant?.name ?? '单位工作区'
  const employeeName = session?.employee?.display_name ?? session?.account.display_name ?? '成员'
  const isSupportSession = session?.support !== null && session?.support !== undefined
  const departmentName = isSupportSession ? '排障模式' : (session?.employee?.primary_department.name ?? '')
  const workspaceInstanceKey = `${session?.tenant?.tenant_id ?? 'none'}:${String(session?.session_version ?? 0)}`
  const isAuthorized = session === null || isTenantPathAuthorized(pathname, permissions, { isSupportSession })

  const handleToggleTheme = () => {
    const nextTheme: BrandTheme = theme === BRAND_DARK ? BRAND_LIGHT : BRAND_DARK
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
              <Building2 className="size-4" />
            </span>
            <span className="hidden truncate text-sm font-semibold tracking-tight text-foreground sm:inline">
              数据分析后台
            </span>
            <span className="hidden h-4 w-px shrink-0 bg-separator sm:inline" aria-hidden="true" />
            <span
              data-testid="tenant-header-name"
              className="max-w-44 truncate text-sm font-medium text-foreground"
              title={tenantName}
            >
              {tenantName}
            </span>
          </div>

          <WorkspaceSwitcher sessionManager={sessionManager} />
        </div>

        <div className="flex shrink-0 items-center gap-2">
          <AiAssistantToggleButton sessionManager={sessionManager} />
          <NotificationBell workspace="tenant" sessionManager={sessionManager} />
          <TaskIndicator workspace="tenant" sessionManager={sessionManager} />

          <Button
            size="sm"
            variant="ghost"
            aria-label={theme === BRAND_DARK ? '切换至亮色模式' : '切换至暗色模式'}
            onPress={handleToggleTheme}
          >
            {theme === BRAND_DARK ? (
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
            displayName={employeeName}
            subtitle={departmentName}
            avatarLabel={getAvatarLabel(employeeName)}
            testId="tenant-current-employee"
            isLoggingOut={isLoggingOut}
            onNavigateProfile={() => {
              void router.navigate({ href: '/profile' })
            }}
            onNavigateDelegations={
              !isSupportSession
                ? () => {
                    void router.navigate({ href: '/me/delegations' })
                  }
                : undefined
            }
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

      <SupportSessionBanner sessionManager={sessionManager} />
      <ReminderHost workspace="tenant" sessionManager={sessionManager} />

      <div className="flex min-h-0 flex-1">
        <aside
          aria-label="租户工作区侧栏"
          className={`shrink-0 border-r border-separator bg-surface transition-[width] duration-200 motion-reduce:transition-none ${
            sidebarCollapsed ? 'w-[56px]' : 'w-[204px]'
          }`}
        >
          <nav aria-label="租户工作区导航" className="flex flex-col gap-1 p-2">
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
                    {renderTenantMenuIcon(menu.key)}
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

        <main key={workspaceInstanceKey} className="min-w-0 flex-1 bg-background p-4">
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
                  当前账号在本单位工作区没有访问该功能页面的权限，请联系租户管理员授权或前往其他可用页面。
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
                    返回工作区首页
                  </Button>
                ) : null}
              </div>
            </Card>
          ) : (
            children
          )}
        </main>

        <AiAssistantSidebar sessionManager={sessionManager} />
      </div>
    </div>
  )
}

export interface TenantWorkspaceHomePageProps {
  sessionManager: SessionManager
}

export function TenantWorkspaceHomePage({ sessionManager }: TenantWorkspaceHomePageProps) {
  const router = useRouter()
  const session = useStore(sessionManager.store, (state) => state.session)
  const firstMenuPath = session?.menus[0]?.path ?? null

  useEffect(() => {
    if (firstMenuPath !== null) {
      void router.navigate({ href: firstMenuPath, replace: true })
    }
  }, [firstMenuPath, router])

  if (firstMenuPath !== null) {
    return null
  }

  return (
    <Card className="rounded-lg border border-separator bg-surface p-10 shadow-none">
      <div className="mx-auto flex max-w-md flex-col items-center gap-3 text-center">
        <span
          aria-hidden="true"
          className="flex size-11 items-center justify-center rounded-md border border-separator bg-surface-secondary text-muted"
        >
          <Building2 className="size-5" />
        </span>
        <h1 className="text-base font-semibold text-foreground">当前工作区暂无可用功能菜单</h1>
        <p className="text-sm text-muted">
          您已进入单位工作区，但当前尚未获授可见业务菜单，请联系租户管理员分配角色权限或切换其他工作区。
        </p>
      </div>
    </Card>
  )
}
