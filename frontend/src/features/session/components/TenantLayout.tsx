import { Alert, Button, Card, CloseButton, Modal } from '@heroui/react'
import { useLocation, useRouter } from '@tanstack/react-router'
import { Building2, Lock, LogOut, Moon, Sun, Sparkles, X } from 'lucide-react'
import { lazy, type ReactNode, Suspense, useCallback, useEffect, useState } from 'react'
import { createPortal } from 'react-dom'
import { useStore } from 'zustand'

import { SessionType, type SessionMenuItem } from '@/api/generated/model'
import { useWorkspaceNavigation } from '@/components/common/useWorkspaceNavigation'
import { AiAssistantSidebar } from '@/features/ai/components/AiAssistantSidebar'
import { AiAssistantToggleButton } from '@/features/ai/components/AiAssistantToggleButton'
import { AnnouncementGateBootHold } from '@/features/notifications/components/AnnouncementGateBootHold'
import { NotificationBell } from '@/features/notifications/components/NotificationBell'
import { ReminderHost } from '@/features/notifications/components/ReminderHost'
import { HeaderAccountMenu } from '@/features/session/components/HeaderAccountMenu'
import { WorkspaceShellProvider } from '@/features/session/components/RootErrorFallback'
import { WorkspaceSwitcher } from '@/features/session/components/WorkspaceSwitcher'
import { PageWatermark } from '@/features/settings/components/PageWatermark'
import { SupportSessionBanner } from '@/features/support/components/SupportSessionBanner'
import { TaskIndicator } from '@/features/tasks/components/TaskIndicator'
import { useMediaQuery } from '@/hooks/useMediaQuery'
import { isGloballyHandledClientError } from '@/lib/api-client'
import type { SessionManager } from '@/lib/session-manager'

const AnalysisChatPanel = lazy(() => import('@/features/ai/components/AnalysisChatPanel'))
const BRAND_LIGHT = 'brand-light'
const BRAND_DARK = 'brand-dark'
type BrandTheme = typeof BRAND_LIGHT | typeof BRAND_DARK

const TENANT_ROUTE_PERMISSION_RULES: ReadonlyArray<{ prefix: string; permission: string }> = [
  { prefix: '/analysis/datasets', permission: 'analysis:dataset:read' },
  { prefix: '/analysis/canvas', permission: 'analysis:canvas:read' },
  { prefix: '/analysis/data-sources', permission: 'data_source:read' },
  { prefix: '/system/departments', permission: 'org:department:read' },
  { prefix: '/system/users', permission: 'user:employee:read' },
  { prefix: '/system/roles', permission: 'role:role:read' },
  { prefix: '/system/groups', permission: 'group:group:read' },
  { prefix: '/system/temporary-grants', permission: 'grant:rule:read' },
  { prefix: '/system/sod-rules', permission: 'grant:sod:read' },
  { prefix: '/system/permission-templates', permission: 'grant:template:read' },
  { prefix: '/system/permission-holders', permission: 'grant:effective:read' },
  { prefix: '/system/access-reviews', permission: 'auth:access_review:read' },
  { prefix: '/system/approvals', permission: 'approval:request:read' },
  { prefix: '/system/announcements', permission: 'announcement:item:read' },
  { prefix: '/system/support-access', permission: 'support:access:read' },
  { prefix: '/system/dictionaries', permission: 'dictionary:type:read' },
  { prefix: '/system/service-accounts', permission: 'system:service_account:read' },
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

  const normalizedPathname = normalizePath(pathname)
  const isTenantSessionReady =
    session !== null && session.session_type === SessionType.tenant && Boolean(session.tenant?.tenant_id)
  const permissions: readonly string[] = session?.permissions ?? []
  const isSupportSession = session?.support !== null && session?.support !== undefined
  const isAuthorized = isTenantSessionReady && isTenantPathAuthorized(pathname, permissions, { isSupportSession })
  const analysis = isTenantSessionReady && isAuthorized && normalizedPathname.startsWith('/analysis/canvas/')

  const menus: readonly SessionMenuItem[] = session?.menus ?? []
  const { navigationToggle, navigationSidebar } = useWorkspaceNavigation({
    workspace: 'tenant',
    menus,
    pathname,
    ariaLabel: '租户工作区导航',
    focusMode: analysis,
    onNavigate: (path) => {
      void router.navigate({ href: path })
    },
  })
  const tenantName = session?.tenant?.name ?? '单位工作区'
  const employeeName = session?.employee?.display_name ?? session?.account.display_name ?? '成员'
  const departmentName = isSupportSession ? '排障模式' : (session?.employee?.primary_department.name ?? '')
  const workspaceInstanceKey = `${session?.tenant?.tenant_id ?? 'none'}:${String(session?.session_version ?? 0)}`
  const compactAnalysis = useMediaQuery('(width < 80rem)')
  const [desktopAnalysisOpen, setDesktopAnalysisOpen] = useState(false)
  const [compactAnalysisOpen, setCompactAnalysisOpen] = useState(false)
  const analysisOpen = compactAnalysis ? compactAnalysisOpen : desktopAnalysisOpen
  const setAnalysisOpen = (next: boolean) => {
    if (compactAnalysis) setCompactAnalysisOpen(next)
    else setDesktopAnalysisOpen(next)
  }
  const handleToggleTheme = () => {
    const nextTheme: BrandTheme = theme === BRAND_DARK ? BRAND_LIGHT : BRAND_DARK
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
      <header className="sticky top-0 z-20 flex h-[52px] shrink-0 items-center justify-between gap-1.5 border-b border-separator bg-surface px-2 sm:gap-3 sm:px-4">
        <div className="flex min-w-0 items-center gap-1.5 sm:gap-3">
          {navigationToggle}

          <div className="hidden min-w-0 items-center gap-2 sm:flex sm:gap-2.5">
            <span
              aria-hidden="true"
              className="flex size-7 shrink-0 items-center justify-center rounded-md bg-accent text-accent-foreground"
            >
              <Building2 className="size-4" />
            </span>
            <span className="hidden truncate text-sm font-semibold tracking-tight text-foreground xl:inline">
              数据分析后台
            </span>
            <span className="hidden h-4 w-px shrink-0 bg-separator xl:inline" aria-hidden="true" />
            <span
              data-testid="tenant-header-name"
              className="max-w-28 truncate text-sm font-medium text-foreground md:max-w-36 xl:max-w-44"
              title={tenantName}
            >
              {tenantName}
            </span>
          </div>

          <div className="flex min-w-0 max-[370px]:[&_button]:max-w-16">
            <WorkspaceSwitcher sessionManager={sessionManager} />
          </div>
        </div>

        <div className="flex shrink-0 items-center gap-0.5 sm:gap-1.5 lg:gap-2">
          {analysis ? (
            <Button
              size="sm"
              variant="outline"
              aria-label="分析对话"
              className="min-w-8 px-1.5 sm:px-2.5"
              aria-expanded={analysisOpen}
              onPress={() => {
                setAnalysisOpen(!analysisOpen)
              }}
            >
              <Sparkles size={15} />
              <span className="hidden lg:inline">分析对话</span>
            </Button>
          ) : (
            <AiAssistantToggleButton sessionManager={sessionManager} />
          )}
          <NotificationBell workspace="tenant" sessionManager={sessionManager} />
          <TaskIndicator workspace="tenant" sessionManager={sessionManager} />

          <Button
            size="sm"
            variant="ghost"
            aria-label={theme === BRAND_DARK ? '切换至亮色模式' : '切换至暗色模式'}
            className="min-w-8 px-1.5 sm:px-2.5"
            onPress={handleToggleTheme}
          >
            {theme === BRAND_DARK ? (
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

          <span className="hidden sm:inline-flex">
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
          </span>
        </div>
      </header>

      <SupportSessionBanner sessionManager={sessionManager} />
      <ReminderHost workspace="tenant" sessionManager={sessionManager} />

      <div className="flex min-h-0 flex-1">
        {navigationSidebar}

        <main
          id="main-content"
          tabIndex={-1}
          key={workspaceInstanceKey}
          className={`@container min-w-0 flex-1 bg-background outline-none ${analysis ? 'p-0' : 'p-3 sm:p-4'}`}
        >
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

          {!isTenantSessionReady ? (
            <Card role="status" className="rounded-lg border border-separator bg-surface p-8 text-center">
              <p className="text-sm text-muted">正在切换工作区…</p>
            </Card>
          ) : !isAuthorized ? (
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
            <WorkspaceShellProvider>
              <AnnouncementGateBootHold sessionManager={sessionManager}>{children}</AnnouncementGateBootHold>
            </WorkspaceShellProvider>
          )}
        </main>

        {analysis ? (
          <AnalysisConversationSlot
            key={`analysis:${workspaceInstanceKey}`}
            open={analysisOpen}
            compact={compactAnalysis}
            close={() => {
              setAnalysisOpen(false)
            }}
          >
            {!isSupportSession &&
            session.tenant &&
            permissions.includes('ai:assistant:use') &&
            permissions.includes('analysis:canvas:read') &&
            permissions.includes('analysis:dataset:read') ? (
              <Suspense fallback={<p role="status">正在加载分析对话…</p>}>
                <AnalysisChatPanel sessionManager={sessionManager} tenant={session.tenant.tenant_id} />
              </Suspense>
            ) : (
              <p className="text-sm text-muted">分析对话需要助手使用、画布读取和数据集读取权限。</p>
            )}
          </AnalysisConversationSlot>
        ) : (
          <AiAssistantSidebar sessionManager={sessionManager} />
        )}
      </div>
    </div>
  )
}

// 分析场景占用全局助手槽位，遵循全站 1280px 断点，不向通用助手传递画布、代码或运行结果。
function AnalysisConversationSlot({
  open,
  compact,
  close,
  children,
}: {
  open: boolean
  compact: boolean
  close: () => void
  children: ReactNode
}) {
  const [host] = useState(() => {
    const element = document.createElement('div')
    element.className = 'flex min-h-0 flex-1 flex-col gap-3 p-4'
    return element
  })
  const attach = useCallback(
    (element: HTMLElement | null) => {
      element?.append(host)
    },
    [host],
  )
  const panel = (
    <aside
      ref={attach}
      aria-label="分析对话"
      className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-surface xl:sticky xl:top-[52px] xl:h-[calc(100dvh-52px)] xl:w-[328px] xl:flex-none xl:border-l xl:border-separator"
    />
  )
  return (
    <>
      {open &&
        (compact ? (
          <Modal.Backdrop
            isOpen
            onOpenChange={(next) => {
              if (!next) close()
            }}
          >
            <Modal.Container placement="center" scroll="inside" className="p-4 sm:p-6">
              <Modal.Dialog
                aria-label="分析对话"
                className="flex h-[min(85dvh,840px)] w-full max-w-[600px] flex-col overflow-hidden rounded-lg bg-surface p-0"
              >
                {panel}
              </Modal.Dialog>
            </Modal.Container>
          </Modal.Backdrop>
        ) : (
          panel
        ))}
      {createPortal(
        <>
          <div className="flex shrink-0 items-center justify-between">
            <h2 className="flex items-center gap-2 text-sm font-semibold">
              <Sparkles className="text-link" size={16} aria-hidden />
              分析对话
            </h2>
            <Button size="sm" variant="ghost" isIconOnly aria-label="收起分析对话" onPress={close}>
              <X size={16} aria-hidden />
            </Button>
          </div>
          {children}
        </>,
        host,
      )}
    </>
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
    <Card className="rounded-lg border border-separator bg-surface p-10">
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
