import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'

import type { SessionMenuItem } from '@/api/generated/model'
import { SidebarTreeMenu } from '@/components/common/SidebarTreeMenu'
import { useWorkspaceNavigation } from '@/components/common/useWorkspaceNavigation'

const FULL_TENANT_MENUS: readonly SessionMenuItem[] = [
  { key: 'tenant.analysis.datasets', title: '数据集', path: '/analysis/datasets' },
  { key: 'tenant.analysis.canvas', title: '分析画布', path: '/analysis/canvas' },
  { key: 'tenant.analysis.data_sources', title: '数据源', path: '/analysis/data-sources' },
  { key: 'tenant.org.departments', title: '部门管理', path: '/system/departments' },
  { key: 'tenant.users.employees', title: '用户管理', path: '/system/users' },
  { key: 'tenant.groups', title: '用户组', path: '/system/groups' },
  { key: 'tenant.roles', title: '角色权限', path: '/system/roles' },
  { key: 'tenant.grants.temporary', title: '临时授权与委托', path: '/system/temporary-grants' },
  { key: 'tenant.grants.sod', title: '职责分离', path: '/system/sod-rules' },
  { key: 'tenant.grants.templates', title: '权限模板', path: '/system/permission-templates' },
  { key: 'tenant.grants.holders', title: '权限反查', path: '/system/permission-holders' },
  { key: 'tenant.access_reviews', title: '季度权限复核', path: '/system/access-reviews' },
  { key: 'tenant.approvals', title: '高危审批', path: '/system/approvals' },
  { key: 'tenant.support', title: '排障授权', path: '/system/support-access' },
  { key: 'tenant.audit', title: '审计日志', path: '/system/audit' },
  { key: 'tenant.announcements', title: '公告管理', path: '/system/announcements' },
  { key: 'tenant.files', title: '文件管理', path: '/system/files' },
  { key: 'tenant.dictionaries', title: '数据字典', path: '/system/dictionaries' },
  { key: 'tenant.service_accounts', title: '服务账号', path: '/system/service-accounts' },
  { key: 'tenant.settings', title: '系统参数', path: '/system/settings' },
  { key: 'tenant.ai_settings', title: 'AI 管理', path: '/system/ai-settings' },
]

const FULL_PLATFORM_MENUS: readonly SessionMenuItem[] = [
  { key: 'platform.admins', title: '平台管理员', path: '/platform/admins' },
  { key: 'platform.accounts', title: '平台账号', path: '/platform/accounts' },
  { key: 'platform.plans', title: '功能套餐', path: '/platform/plans' },
  { key: 'platform.tenants', title: '租户管理', path: '/platform/tenants' },
  { key: 'platform.approvals', title: '高危审批', path: '/platform/approvals' },
  { key: 'platform.support', title: '我的排障授权', path: '/platform/support-access' },
  { key: 'platform.audit', title: '审计日志', path: '/platform/audit' },
  { key: 'platform.announcements', title: '平台公告', path: '/platform/announcements' },
  { key: 'platform.settings', title: '系统参数', path: '/platform/settings' },
  { key: 'platform.ai_providers', title: 'AI 供应商', path: '/platform/ai-providers' },
  { key: 'platform.ops', title: '运维监控', path: '/platform/ops' },
]

describe('SidebarTreeMenu 二级可折叠树形侧栏菜单', () => {
  beforeEach(() => {
    window.localStorage.clear()
  })

  test('桌面折叠只更新展开状态，媒体查询保持订阅', async () => {
    const media = { matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }
    vi.stubGlobal('matchMedia', () => media)
    function Workspace() {
      return useWorkspaceNavigation({
        workspace: 'platform',
        menus: FULL_PLATFORM_MENUS,
        pathname: '/platform/admins',
        ariaLabel: '平台管理导航',
        onNavigate: vi.fn(),
      }).navigationToggle
    }
    try {
      const { unmount } = render(<Workspace />)
      const toggle = screen.getByRole('button', { name: '侧边导航', expanded: true })
      await userEvent.setup().click(toggle)
      expect(screen.getByRole('button', { name: '侧边导航', expanded: false })).toBe(toggle)
      expect(media.addEventListener).toHaveBeenCalledTimes(1)
      expect(media.removeEventListener).not.toHaveBeenCalled()
      unmount()
      expect(media.removeEventListener).toHaveBeenCalledTimes(1)
    } finally {
      vi.unstubAllGlobals()
    }
  })

  test('小屏导航以弹窗打开，点击树形菜单后关闭并跳转', async () => {
    const user = userEvent.setup()
    const onNavigate = vi.fn()
    vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() }))
    function Workspace() {
      const { navigationToggle, navigationSidebar } = useWorkspaceNavigation({
        workspace: 'platform',
        menus: FULL_PLATFORM_MENUS,
        pathname: '/platform/admins',
        ariaLabel: '平台管理导航',
        onNavigate,
      })
      return (
        <>
          {navigationToggle}
          {navigationSidebar}
        </>
      )
    }

    try {
      render(<Workspace />)
      expect(screen.queryByRole('navigation')).not.toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: '打开导航菜单' }))
      const dialog = await screen.findByRole('dialog', { name: '平台管理导航' })
      await user.click(within(dialog).getByRole('link', { name: '租户管理' }))
      expect(onNavigate).toHaveBeenCalledWith('/platform/tenants')
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  test('租户工作区严格呈现 7 个一级分组，默认仅展开当前路由所在分组，支持切换展开并持久化到 localStorage', async () => {
    const user = userEvent.setup()
    const navigated: string[] = []

    render(
      <SidebarTreeMenu
        workspace="tenant"
        menus={FULL_TENANT_MENUS}
        pathname="/system/roles"
        collapsed={false}
        ariaLabel="租户工作区导航"
        onNavigate={(path) => {
          navigated.push(path)
        }}
      />,
    )

    const nav = screen.getByRole('navigation', { name: '租户工作区导航' })
    const groupButtons = within(nav).getAllByRole('button')
    expect(groupButtons.map((btn) => btn.textContent)).toEqual([
      '数据分析',
      '组织与人员',
      '权限与访问治理',
      '安全与审计',
      '内容与文件',
      '系统与 AI 配置',
    ])

    // 紧凑默认：仅展开当前路由所在分组“权限与访问治理”
    expect(within(nav).getByRole('button', { name: '权限与访问治理' })).toHaveAttribute('aria-expanded', 'true')
    expect(within(nav).getByRole('button', { name: '组织与人员' })).toHaveAttribute('aria-expanded', 'false')
    expect(within(nav).getByRole('link', { name: '角色权限' })).toHaveAttribute('aria-current', 'page')
    expect(within(nav).queryByRole('link', { name: '用户管理' })).not.toBeInTheDocument()

    await user.click(within(nav).getByRole('button', { name: '数据分析' }))
    expect(
      within(nav)
        .getAllByRole('link')
        .slice(0, 3)
        .map((link) => link.textContent),
    ).toEqual(['分析画布', '数据集', '数据源'])

    // 展开“系统与 AI 配置”并点击子菜单
    await user.click(within(nav).getByRole('button', { name: '系统与 AI 配置' }))
    expect(within(nav).getByRole('button', { name: '系统与 AI 配置' })).toHaveAttribute('aria-expanded', 'true')
    await user.click(within(nav).getByRole('link', { name: 'AI 管理' }))
    expect(navigated).toEqual(['/system/ai-settings'])

    // 展开状态已写入 localStorage
    const stored = JSON.parse(window.localStorage.getItem('ui:sidebar-expanded-groups:tenant') ?? '[]') as string[]
    expect(stored).toContain('tenant.system_ai')
  })

  test('平台工作区呈现 4 个一级分组；无授权子菜单的父分组自动隐藏；未映射菜单归入“其他功能”兜底分组', async () => {
    const user = userEvent.setup()
    const subsetMenus: SessionMenuItem[] = [
      { key: 'platform.admins', title: '平台管理员', path: '/platform/admins' },
      { key: 'platform.tenants', title: '租户管理', path: '/platform/tenants' },
      { key: 'platform.future_feature', title: '未来新模块', path: '/platform/future' },
    ]

    render(
      <SidebarTreeMenu
        workspace="platform"
        menus={subsetMenus}
        pathname="/platform/profile"
        collapsed={false}
        ariaLabel="平台管理导航"
        onNavigate={() => {}}
      />,
    )

    const nav = screen.getByRole('navigation', { name: '平台管理导航' })
    const groupButtons = within(nav).getAllByRole('button')
    expect(groupButtons.map((btn) => btn.textContent)).toEqual(['账号与租户', '其他功能'])

    // 当路径是 /platform/profile（不属于任何分组）时，默认展开首个可见分组
    expect(within(nav).getByRole('button', { name: '账号与租户' })).toHaveAttribute('aria-expanded', 'true')
    expect(within(nav).getByRole('link', { name: '平台管理员' })).toBeInTheDocument()
    expect(within(nav).getByRole('link', { name: '租户管理' })).toBeInTheDocument()

    await user.click(within(nav).getByRole('button', { name: '其他功能' }))
    expect(within(nav).getByRole('link', { name: '未来新模块' })).toBeInTheDocument()
  })

  test('路由切换到另一分组页面时自动展开对应父分组', async () => {
    const user = userEvent.setup()

    function Harness() {
      const [path, setPath] = useState('/system/users')
      return (
        <div>
          <button
            type="button"
            onClick={() => {
              setPath('/system/audit')
            }}
          >
            跳转到审计
          </button>
          <SidebarTreeMenu
            workspace="tenant"
            menus={FULL_TENANT_MENUS}
            pathname={path}
            collapsed={false}
            ariaLabel="租户工作区导航"
            onNavigate={setPath}
          />
        </div>
      )
    }

    render(<Harness />)

    expect(screen.getByRole('button', { name: '安全与审计' })).toHaveAttribute('aria-expanded', 'false')
    await user.click(screen.getByRole('button', { name: '跳转到审计' }))
    expect(screen.getByRole('button', { name: '安全与审计' })).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByRole('link', { name: '审计日志' })).toHaveAttribute('aria-current', 'page')
  })

  test('折叠窄轨模式（collapsed=true）高亮活跃父分组图标，点击父图标弹出 Popover 并支持点击子菜单导航', async () => {
    const user = userEvent.setup()
    const navigated: string[] = []

    render(
      <SidebarTreeMenu
        workspace="platform"
        menus={FULL_PLATFORM_MENUS}
        pathname="/platform/ai-providers"
        collapsed={true}
        ariaLabel="平台管理导航"
        onNavigate={(path) => {
          navigated.push(path)
        }}
      />,
    )

    const nav = screen.getByRole('navigation', { name: '平台管理导航' })
    const systemGroupTrigger = within(nav).getByRole('button', { name: '系统与 AI 配置' })
    expect(systemGroupTrigger).toHaveAttribute('data-active', 'true')
    expect(within(nav).getByRole('button', { name: '账号与租户' })).toHaveAttribute('data-active', 'false')

    await user.click(systemGroupTrigger)
    const dialog = await screen.findByRole('dialog', { name: '系统与 AI 配置' })
    expect(within(dialog).getByRole('link', { name: 'AI 供应商' })).toHaveAttribute('aria-current', 'page')
    expect(within(dialog).getByRole('link', { name: '运维监控' })).toHaveAttribute('href', '/platform/ops')

    await user.click(within(dialog).getByRole('link', { name: '系统参数' }))
    expect(navigated).toEqual(['/platform/settings'])
  })

  test('折叠窄轨 Popover 采用非模态浮层，悬停后点击父图标保持展开且不渲染遮挡全屏 underlay', async () => {
    const user = userEvent.setup()
    const navigated: string[] = []

    render(
      <SidebarTreeMenu
        workspace="tenant"
        menus={FULL_TENANT_MENUS}
        pathname="/analysis/canvas/demo"
        collapsed={true}
        ariaLabel="租户工作区导航"
        onNavigate={(path) => {
          navigated.push(path)
        }}
      />,
    )

    const nav = screen.getByRole('navigation', { name: '租户工作区导航' })
    const analysisTrigger = within(nav).getByRole('button', { name: '数据分析' })

    // 悬停打开后紧接点击固定，不得挂载阻塞图标交互的全屏 underlay
    await user.hover(analysisTrigger)
    const dialog = await screen.findByRole('dialog', { name: '数据分析' })
    expect(screen.queryByTestId('underlay')).not.toBeInTheDocument()

    await user.click(analysisTrigger)
    expect(screen.getByRole('dialog', { name: '数据分析' })).toBeVisible()
    expect(screen.queryByTestId('underlay')).not.toBeInTheDocument()

    await user.click(within(dialog).getByRole('link', { name: '数据集' }))
    expect(navigated).toEqual(['/analysis/datasets'])
  })

  test('focusMode 进入时自动收起桌面侧栏为窄轨，离开后自动恢复先前的展开状态', () => {
    const media = { matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }
    vi.stubGlobal('matchMedia', () => media)
    function Workspace({ focusMode }: { focusMode: boolean }) {
      return useWorkspaceNavigation({
        workspace: 'tenant',
        menus: FULL_TENANT_MENUS,
        pathname: focusMode ? '/analysis/canvas/new' : '/analysis/canvas',
        ariaLabel: '租户工作区导航',
        focusMode,
        onNavigate: vi.fn(),
      }).navigationToggle
    }
    try {
      const { rerender } = render(<Workspace focusMode={false} />)
      expect(screen.getByRole('button', { name: '侧边导航', expanded: true })).toBeVisible()

      rerender(<Workspace focusMode={true} />)
      expect(screen.getByRole('button', { name: '侧边导航', expanded: false })).toBeVisible()

      rerender(<Workspace focusMode={false} />)
      expect(screen.getByRole('button', { name: '侧边导航', expanded: true })).toBeVisible()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  test('直接以 focusMode=true 首次挂载时默认收起，离开 focusMode 后恢复为展开态', () => {
    const media = { matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }
    vi.stubGlobal('matchMedia', () => media)
    function Workspace({ focusMode }: { focusMode: boolean }) {
      return useWorkspaceNavigation({
        workspace: 'tenant',
        menus: FULL_TENANT_MENUS,
        pathname: focusMode ? '/analysis/canvas/new' : '/analysis/datasets',
        ariaLabel: '租户工作区导航',
        focusMode,
        onNavigate: vi.fn(),
      }).navigationToggle
    }
    try {
      const { rerender } = render(<Workspace focusMode={true} />)
      expect(screen.getByRole('button', { name: '侧边导航', expanded: false })).toBeVisible()

      rerender(<Workspace focusMode={false} />)
      expect(screen.getByRole('button', { name: '侧边导航', expanded: true })).toBeVisible()
    } finally {
      vi.unstubAllGlobals()
    }
  })
})
