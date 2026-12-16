import { Button, Popover } from '@heroui/react'
import {
  Activity,
  BarChart3,
  BookOpen,
  Building2,
  CalendarClock,
  ChevronRight,
  ClipboardCheck,
  Clock,
  Database,
  FileClock,
  FileSpreadsheet,
  FileText,
  FolderOpen,
  GitBranch,
  Headphones,
  KeyRound,
  LayoutDashboard,
  LayoutGrid,
  ListChecks,
  Megaphone,
  Scale,
  SearchCheck,
  ShieldAlert,
  SlidersHorizontal,
  Sparkles,
  TableProperties,
  UserCog,
  Users,
  UsersRound,
  type LucideIcon,
} from 'lucide-react'
import { type MouseEvent, useEffect, useMemo, useRef, useState } from 'react'

import type { SessionMenuItem } from '@/api/generated/model'

export type SidebarWorkspace = 'tenant' | 'platform'

export interface SidebarGroupDefinition {
  key: string
  title: string
  icon: LucideIcon
  menuKeys: readonly string[]
}

export interface ResolvedSidebarGroup {
  key: string
  title: string
  icon: LucideIcon
  items: readonly SessionMenuItem[]
}

export const TENANT_SIDEBAR_GROUPS: readonly SidebarGroupDefinition[] = [
  {
    key: 'tenant.analysis',
    title: '数据分析',
    icon: BarChart3,
    menuKeys: [
      'tenant.analysis.canvas',
      'tenant.analysis.datasets',
      'tenant.analysis.data_sources',
      'tenant.analysis.rules',
      'tenant.analysis.dashboards',
      'tenant.analysis.reports',
      'tenant.analysis.schedules',
    ],
  },
  {
    key: 'tenant.org_people',
    title: '组织与人员',
    icon: Users,
    menuKeys: ['tenant.org.departments', 'tenant.users.employees', 'tenant.groups'],
  },
  {
    key: 'tenant.access_governance',
    title: '权限与访问治理',
    icon: KeyRound,
    menuKeys: [
      'tenant.roles',
      'tenant.grants.temporary',
      'tenant.grants.sod',
      'tenant.grants.templates',
      'tenant.grants.holders',
      'tenant.access_reviews',
    ],
  },
  {
    key: 'tenant.security_audit',
    title: '安全与审计',
    icon: ShieldAlert,
    menuKeys: ['tenant.approvals', 'tenant.support', 'tenant.audit'],
  },
  {
    key: 'tenant.content_files',
    title: '内容与文件',
    icon: FolderOpen,
    menuKeys: ['tenant.announcements', 'tenant.files'],
  },
  {
    key: 'tenant.system_ai',
    title: '系统与 AI 配置',
    icon: SlidersHorizontal,
    menuKeys: ['tenant.dictionaries', 'tenant.service_accounts', 'tenant.settings', 'tenant.ai_settings'],
  },
]

export const PLATFORM_SIDEBAR_GROUPS: readonly SidebarGroupDefinition[] = [
  {
    key: 'platform.accounts_tenants',
    title: '账号与租户',
    icon: Building2,
    menuKeys: ['platform.admins', 'platform.accounts', 'platform.plans', 'platform.tenants'],
  },
  {
    key: 'platform.security_audit',
    title: '安全与审计',
    icon: ShieldAlert,
    menuKeys: ['platform.approvals', 'platform.support', 'platform.audit'],
  },
  {
    key: 'platform.ops_notifications',
    title: '运营通知',
    icon: Megaphone,
    menuKeys: ['platform.announcements'],
  },
  {
    key: 'platform.system_ai',
    title: '系统与 AI 配置',
    icon: SlidersHorizontal,
    menuKeys: ['platform.settings', 'platform.ai_providers', 'platform.ops'],
  },
]

const STORAGE_KEY_PREFIX = 'ui:sidebar-expanded-groups:'

function normalizePath(path: string): string {
  if (path.length > 1 && path.endsWith('/')) {
    return path.slice(0, -1)
  }
  return path
}

export function isSidebarPathActive(currentPathname: string, menuPath: string): boolean {
  const current = normalizePath(currentPathname)
  const target = normalizePath(menuPath)
  return current === target || current.startsWith(`${target}/`)
}

export function buildSidebarGroups(
  workspace: SidebarWorkspace,
  menus: readonly SessionMenuItem[],
): readonly ResolvedSidebarGroup[] {
  const definitions = workspace === 'tenant' ? TENANT_SIDEBAR_GROUPS : PLATFORM_SIDEBAR_GROUPS
  const byKey = new Map<string, SessionMenuItem>()
  for (const menu of menus) {
    byKey.set(menu.key, menu)
  }

  const consumed = new Set<string>()
  const groups: ResolvedSidebarGroup[] = []

  for (const def of definitions) {
    const matched: SessionMenuItem[] = []
    for (const key of def.menuKeys) {
      const item = byKey.get(key)
      if (item !== undefined) {
        matched.push(item)
        consumed.add(key)
      }
    }
    if (matched.length > 0) {
      groups.push({
        key: def.key,
        title: def.title,
        icon: def.icon,
        items: matched,
      })
    }
  }

  const remaining = menus.filter((menu) => !consumed.has(menu.key))
  if (remaining.length > 0) {
    groups.push({
      key: `${workspace}.other`,
      title: '其他功能',
      icon: LayoutGrid,
      items: remaining,
    })
  }

  return groups
}

function renderChildMenuIcon(menuKey: string) {
  if (menuKey.includes('canvas')) {
    return <GitBranch className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('dataset')) {
    return <TableProperties className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('data_source')) {
    return <Database className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey === 'tenant.analysis.rules' || menuKey.includes('analysis.rules')) {
    return <ListChecks className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('dashboard')) {
    return <LayoutDashboard className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('report')) {
    return <FileText className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('schedule')) {
    return <CalendarClock className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('department') || menuKey.includes('org') || menuKey === 'platform.tenants') {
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
  if (menuKey === 'tenant.access_reviews' || menuKey.includes('access_review')) {
    return <ClipboardCheck className="size-4 shrink-0" aria-hidden="true" />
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
  if (menuKey === 'tenant.service_accounts') {
    return <KeyRound className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey === 'platform.accounts' || menuKey.includes('account')) {
    return <UserCog className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('user') || menuKey.includes('employee') || menuKey === 'platform.admins') {
    return <Users className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('role')) {
    return <KeyRound className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('dict')) {
    return <BookOpen className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey.includes('ai_')) {
    return <Sparkles className="size-4 shrink-0" aria-hidden="true" />
  }
  if (menuKey === 'platform.ops' || menuKey.includes('.ops')) {
    return <Activity className="size-4 shrink-0" aria-hidden="true" />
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

function readStoredExpandedGroups(workspace: SidebarWorkspace): string[] | null {
  if (typeof window === 'undefined') {
    return null
  }
  try {
    const raw = window.localStorage.getItem(`${STORAGE_KEY_PREFIX}${workspace}`)
    if (raw === null) {
      return null
    }
    const parsed: unknown = JSON.parse(raw)
    if (Array.isArray(parsed) && parsed.every((item): item is string => typeof item === 'string')) {
      return parsed
    }
    return null
  } catch {
    return null
  }
}

function writeStoredExpandedGroups(workspace: SidebarWorkspace, keys: readonly string[]): void {
  if (typeof window === 'undefined') {
    return
  }
  try {
    window.localStorage.setItem(`${STORAGE_KEY_PREFIX}${workspace}`, JSON.stringify(keys))
  } catch {
    // 忽略隐私模式或存储配额异常
  }
}

interface CollapsedGroupFlyoutProps {
  group: ResolvedSidebarGroup
  pathname: string
  hasActiveChild: boolean
  onNavigate: (path: string) => void
}

function CollapsedGroupFlyout({ group, pathname, hasActiveChild, onNavigate }: CollapsedGroupFlyoutProps) {
  const [isOpen, setIsOpen] = useState(false)
  const openModeRef = useRef<'closed' | 'hover' | 'click'>('closed')
  const triggerHoveredRef = useRef(false)
  const wasClickPinnedOnPointerDownRef = useRef(false)
  const closeTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const GroupIcon = group.icon

  const clearPendingClose = () => {
    if (closeTimerRef.current !== null) {
      clearTimeout(closeTimerRef.current)
      closeTimerRef.current = null
    }
  }

  const scheduleClose = () => {
    if (openModeRef.current !== 'hover') {
      return
    }
    clearPendingClose()
    closeTimerRef.current = setTimeout(() => {
      openModeRef.current = 'closed'
      setIsOpen(false)
    }, 120)
  }

  useEffect(() => {
    return () => {
      if (closeTimerRef.current !== null) {
        clearTimeout(closeTimerRef.current)
      }
    }
  }, [])

  const handleOpenChange = (nextOpen: boolean) => {
    clearPendingClose()
    if (nextOpen) {
      openModeRef.current = 'click'
      setIsOpen(true)
      return
    }
    if (triggerHoveredRef.current && !wasClickPinnedOnPointerDownRef.current) {
      openModeRef.current = 'click'
      setIsOpen(true)
      return
    }
    openModeRef.current = 'closed'
    setIsOpen(false)
  }

  const handleLinkClick = (event: MouseEvent<HTMLAnchorElement>, path: string) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) {
      return
    }
    event.preventDefault()
    openModeRef.current = 'closed'
    setIsOpen(false)
    onNavigate(path)
  }

  return (
    <Popover isOpen={isOpen} onOpenChange={handleOpenChange}>
      <Button
        isIconOnly
        variant="ghost"
        aria-label={group.title}
        data-group-key={group.key}
        data-active={hasActiveChild ? 'true' : 'false'}
        onPointerDown={() => {
          wasClickPinnedOnPointerDownRef.current = isOpen && openModeRef.current === 'click'
        }}
        onHoverStart={() => {
          triggerHoveredRef.current = true
          clearPendingClose()
          if (openModeRef.current === 'closed') {
            openModeRef.current = 'hover'
            setIsOpen(true)
          }
        }}
        onHoverEnd={() => {
          triggerHoveredRef.current = false
          scheduleClose()
        }}
        className={`mx-auto flex size-10 items-center justify-center rounded-md transition-colors motion-reduce:transition-none ${
          hasActiveChild ? 'bg-accent-soft text-accent-soft-foreground' : 'text-foreground hover:bg-surface-secondary'
        }`}
      >
        <GroupIcon className="size-4 shrink-0" aria-hidden="true" />
      </Button>

      {/* 非模态浮层（isNonModal）：避免全屏 underlay 遮挡折叠图标轨按钮，防止 hover/click 触发 onHoverEnd 导致浮层循环闪退 */}
      <Popover.Content
        isNonModal
        placement="right top"
        offset={8}
        className="min-w-[188px] rounded-lg border border-separator bg-overlay p-0 shadow-overlay"
      >
        <Popover.Dialog
          aria-label={group.title}
          onMouseEnter={clearPendingClose}
          onMouseLeave={scheduleClose}
          className="p-1.5"
        >
          <div className="mb-1 border-b border-separator px-2.5 py-1.5 text-xs font-semibold text-muted">
            {group.title}
          </div>
          <div className="-m-1 flex max-h-[70vh] flex-col gap-0.5 overflow-y-auto overscroll-contain p-1">
            {group.items.map((menu) => {
              const active = isSidebarPathActive(pathname, menu.path)
              return (
                <a
                  key={menu.key}
                  href={menu.path}
                  aria-current={active ? 'page' : undefined}
                  onClick={(event) => {
                    handleLinkClick(event, menu.path)
                  }}
                  className={`flex h-8 items-center gap-2 rounded-md px-2.5 text-xs transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent motion-reduce:transition-none ${
                    active
                      ? 'bg-accent-soft font-medium text-accent-soft-foreground'
                      : 'text-foreground hover:bg-surface-secondary'
                  }`}
                >
                  {renderChildMenuIcon(menu.key)}
                  <span className="truncate">{menu.title}</span>
                </a>
              )
            })}
          </div>
        </Popover.Dialog>
      </Popover.Content>
    </Popover>
  )
}

export interface SidebarTreeMenuProps {
  workspace: SidebarWorkspace
  menus: readonly SessionMenuItem[]
  pathname: string
  collapsed: boolean
  ariaLabel: string
  onNavigate: (path: string) => void
}

export function SidebarTreeMenu({
  workspace,
  menus,
  pathname,
  collapsed,
  ariaLabel,
  onNavigate,
}: SidebarTreeMenuProps) {
  const groups = useMemo(() => buildSidebarGroups(workspace, menus), [menus, workspace])

  const activeGroupKey = useMemo(() => {
    for (const group of groups) {
      if (group.items.some((item) => isSidebarPathActive(pathname, item.path))) {
        return group.key
      }
    }
    return null
  }, [groups, pathname])

  const defaultExpandedKey = activeGroupKey ?? groups[0]?.key ?? null

  const [expandedKeys, setExpandedKeys] = useState<string[]>(() => {
    const stored = readStoredExpandedGroups(workspace)
    if (stored !== null) {
      const validKeys = new Set(groups.map((g) => g.key))
      const filtered = stored.filter((key) => validKeys.has(key))
      if (activeGroupKey !== null && !filtered.includes(activeGroupKey)) {
        return [...filtered, activeGroupKey]
      }
      return filtered
    }
    return defaultExpandedKey !== null ? [defaultExpandedKey] : []
  })

  const [trackedActiveGroup, setTrackedActiveGroup] = useState<string | null>(activeGroupKey)
  const [trackedGroupSignature, setTrackedGroupSignature] = useState<string>(() => groups.map((g) => g.key).join(','))

  const groupSignature = groups.map((g) => g.key).join(',')

  if (activeGroupKey !== trackedActiveGroup) {
    setTrackedActiveGroup(activeGroupKey)
    if (activeGroupKey !== null && !expandedKeys.includes(activeGroupKey)) {
      const next = [...expandedKeys, activeGroupKey]
      setExpandedKeys(next)
      writeStoredExpandedGroups(workspace, next)
    }
  }

  if (groupSignature !== trackedGroupSignature) {
    setTrackedGroupSignature(groupSignature)
    const validKeys = new Set(groups.map((g) => g.key))
    const pruned = expandedKeys.filter((key) => validKeys.has(key))
    if (pruned.length === 0 && defaultExpandedKey !== null) {
      setExpandedKeys([defaultExpandedKey])
    } else if (pruned.length !== expandedKeys.length) {
      setExpandedKeys(pruned)
    }
  }

  const toggleGroup = (groupKey: string) => {
    setExpandedKeys((prev) => {
      const next = prev.includes(groupKey) ? prev.filter((k) => k !== groupKey) : [...prev, groupKey]
      writeStoredExpandedGroups(workspace, next)
      return next
    })
  }

  const handleLinkClick = (event: MouseEvent<HTMLAnchorElement>, path: string) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) {
      return
    }
    event.preventDefault()
    onNavigate(path)
  }

  if (groups.length === 0) {
    return (
      <nav aria-label={ariaLabel} className="flex flex-col gap-1 p-2">
        <p className="px-2 py-3 text-xs text-muted">{collapsed ? '—' : '暂无可用菜单'}</p>
      </nav>
    )
  }

  if (collapsed) {
    return (
      <nav aria-label={ariaLabel} className="flex flex-col gap-1 p-2">
        {groups.map((group) => (
          <CollapsedGroupFlyout
            key={group.key}
            group={group}
            pathname={pathname}
            hasActiveChild={group.key === activeGroupKey}
            onNavigate={onNavigate}
          />
        ))}
      </nav>
    )
  }

  return (
    <nav aria-label={ariaLabel} className="flex flex-col gap-1 p-2">
      {groups.map((group) => {
        const GroupIcon = group.icon
        const isExpanded = expandedKeys.includes(group.key)
        const hasActiveChild = group.key === activeGroupKey
        const panelId = `sidebar-group-${group.key.replace(/\./g, '-')}`

        return (
          <div key={group.key} className="flex flex-col">
            <button
              type="button"
              aria-expanded={isExpanded}
              aria-controls={panelId}
              data-group-key={group.key}
              data-active={hasActiveChild ? 'true' : 'false'}
              onClick={() => {
                toggleGroup(group.key)
              }}
              className={`flex h-9 w-full items-center gap-2 rounded-md px-2.5 text-sm font-medium transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent motion-reduce:transition-none ${
                hasActiveChild && !isExpanded
                  ? 'bg-accent-soft text-accent-soft-foreground'
                  : hasActiveChild
                    ? 'text-accent-soft-foreground hover:bg-surface-secondary'
                    : 'text-foreground hover:bg-surface-secondary'
              }`}
            >
              <GroupIcon className="size-4 shrink-0" aria-hidden="true" />
              <span className="min-w-0 flex-1 truncate text-left">{group.title}</span>
              <ChevronRight
                className={`size-3.5 shrink-0 text-muted transition-transform duration-150 motion-reduce:transition-none ${
                  isExpanded ? 'rotate-90' : ''
                }`}
                aria-hidden="true"
              />
            </button>

            {isExpanded ? (
              <div
                id={panelId}
                role="group"
                aria-label={group.title}
                className="mt-0.5 ml-4 flex flex-col gap-0.5 border-l border-separator pl-2.5"
              >
                {group.items.map((menu) => {
                  const active = isSidebarPathActive(pathname, menu.path)
                  return (
                    <a
                      key={menu.key}
                      href={menu.path}
                      aria-current={active ? 'page' : undefined}
                      onClick={(event) => {
                        handleLinkClick(event, menu.path)
                      }}
                      className={`flex h-8 items-center gap-2 rounded-md px-2.5 text-[13px] transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent motion-reduce:transition-none ${
                        active
                          ? 'bg-accent-soft font-medium text-accent-soft-foreground'
                          : 'text-foreground hover:bg-surface-secondary'
                      }`}
                    >
                      {renderChildMenuIcon(menu.key)}
                      <span className="truncate">{menu.title}</span>
                    </a>
                  )
                })}
              </div>
            ) : null}
          </div>
        )
      })}
    </nav>
  )
}
