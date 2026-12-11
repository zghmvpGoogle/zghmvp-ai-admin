import { createFileRoute, Outlet } from '@tanstack/react-router'

import { TenantLayout } from '@/features/session/components/TenantLayout'
import { guardTenantRoute } from '@/features/session/guards'

function TenantLayoutRoute() {
  const { sessionManager } = Route.useRouteContext()
  return (
    <TenantLayout sessionManager={sessionManager}>
      <Outlet />
    </TenantLayout>
  )
}

export const Route = createFileRoute('/_tenant')({
  beforeLoad: async ({ context }) => {
    const routeContext = await guardTenantRoute(context.sessionManager)
    // 首屏渲染前先核对强制公告门禁（有截止时间，失败时由工作区给出重试入口），页面据此决定是否挂载
    await context.sessionManager.announcementGate.ensureChecked()
    return routeContext
  },
  component: TenantLayoutRoute,
})
