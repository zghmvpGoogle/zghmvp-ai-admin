import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it } from 'vitest'

import type { SessionMenuItem } from '@/api/generated/model'
import { SidebarTreeMenu } from '@/components/common/SidebarTreeMenu'
import { isTenantPathAuthorized, resolveTenantMenus } from '@/features/session/components/TenantLayout'

describe('成果中心路由权限守卫与导航菜单装配', () => {
  beforeEach(() => {
    window.localStorage.clear()
  })

  it('路由权限守卫：/analysis/rules、/analysis/dashboards、/analysis/reports、/analysis/schedules 均严格校验 analysis:canvas:read', () => {
    const deliverablePaths = [
      '/analysis/rules',
      '/analysis/rules/',
      '/analysis/dashboards',
      '/analysis/dashboards/sub',
      '/analysis/reports',
      '/analysis/reports/',
      '/analysis/schedules',
      '/analysis/schedules/',
    ]

    for (const path of deliverablePaths) {
      expect(isTenantPathAuthorized(path, [])).toBe(false)
      expect(isTenantPathAuthorized(path, ['analysis:dataset:read'])).toBe(false)
      expect(isTenantPathAuthorized(path, ['analysis:canvas:read'])).toBe(true)
    }
  })

  it('会话菜单包含 tenant.analysis.canvas 时自动补充成果中心与自动化调度 4 项导航且不重复追加', () => {
    const withoutCanvas: SessionMenuItem[] = [
      { key: 'tenant.analysis.datasets', title: '数据集', path: '/analysis/datasets' },
    ]
    expect(resolveTenantMenus(withoutCanvas)).toEqual(withoutCanvas)

    const withCanvas: SessionMenuItem[] = [
      { key: 'tenant.analysis.canvas', title: '分析画布', path: '/analysis/canvas' },
      { key: 'tenant.analysis.datasets', title: '数据集', path: '/analysis/datasets' },
    ]
    const resolved = resolveTenantMenus(withCanvas)
    expect(resolved.map((item) => item.key)).toEqual([
      'tenant.analysis.canvas',
      'tenant.analysis.datasets',
      'tenant.analysis.rules',
      'tenant.analysis.dashboards',
      'tenant.analysis.reports',
      'tenant.analysis.schedules',
    ])

    // 幂等性：再次解析不会重复添加
    expect(resolveTenantMenus(resolved)).toEqual(resolved)
  })

  it('SidebarTreeMenu「数据分析」分组完整呈现成果中心与自动化调度菜单并支持高亮与跳转', async () => {
    const user = userEvent.setup()
    const navigated: string[] = []
    const menus = resolveTenantMenus([
      { key: 'tenant.analysis.canvas', title: '分析画布', path: '/analysis/canvas' },
      { key: 'tenant.analysis.datasets', title: '数据集', path: '/analysis/datasets' },
      { key: 'tenant.analysis.data_sources', title: '数据源', path: '/analysis/data-sources' },
    ])

    render(
      <SidebarTreeMenu
        workspace="tenant"
        menus={menus}
        pathname="/analysis/dashboards"
        collapsed={false}
        ariaLabel="租户工作区导航"
        onNavigate={(path) => {
          navigated.push(path)
        }}
      />,
    )

    const nav = screen.getByRole('navigation', { name: '租户工作区导航' })
    expect(within(nav).getByRole('button', { name: '数据分析' })).toHaveAttribute('aria-expanded', 'true')
    expect(within(nav).getByRole('link', { name: '多画布仪表盘' })).toHaveAttribute('aria-current', 'page')
    expect(within(nav).getByRole('link', { name: '标准化规则库' })).toHaveAttribute('href', '/analysis/rules')
    expect(within(nav).getByRole('link', { name: '协作分析报告' })).toHaveAttribute('href', '/analysis/reports')
    expect(within(nav).getByRole('link', { name: '自动化调度' })).toHaveAttribute('href', '/analysis/schedules')

    await user.click(within(nav).getByRole('link', { name: '协作分析报告' }))
    await user.click(within(nav).getByRole('link', { name: '自动化调度' }))
    expect(navigated).toEqual(['/analysis/reports', '/analysis/schedules'])
  })
})
