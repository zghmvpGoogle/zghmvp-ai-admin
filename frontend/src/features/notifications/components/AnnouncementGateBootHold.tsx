import { useState, type ReactNode } from 'react'

import { useAnnouncementGateState } from '@/features/notifications/hooks'
import type { SessionManager } from '@/lib/session-manager'

export interface AnnouncementGateBootHoldProps {
  readonly sessionManager: SessionManager
  readonly children: ReactNode
}

/**
 * 工作区页面内容的首屏门禁（#237）：打开应用时已有待确认的强制公告，页面挂载即会发出注定被拒为 403 的业务请求，
 * 因此门禁态为 `blocked` 时先不挂载页面，只留白名单请求与遮罩；进入租户工作区的路由守卫已先取得待处理公告，
 * 首屏渲染时门禁态已知。页面一经挂载即保持挂载，之后门禁再生效时由遮罩拦截而不卸载页面，保留未保存的页面状态。
 * 随工作区实例（切换租户或会话版本）重新挂载并重新判定。
 */
export function AnnouncementGateBootHold({ sessionManager, children }: AnnouncementGateBootHoldProps) {
  const gateBlocked = useAnnouncementGateState(sessionManager) === 'blocked'
  const [released, setReleased] = useState(!gateBlocked)
  if (!gateBlocked && !released) {
    setReleased(true)
  }
  return released ? children : null
}
