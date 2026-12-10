import { Alert, Button } from '@heroui/react'
import { useState, type ReactNode } from 'react'

import { useAnnouncementGateStatus } from '@/features/notifications/hooks'
import type { SessionManager } from '@/lib/session-manager'

export interface AnnouncementGateBootHoldProps {
  readonly sessionManager: SessionManager
  readonly children: ReactNode
}

/**
 * 工作区页面内容的强制公告门禁（#237）。
 *
 * - 首屏：进入租户工作区的路由守卫已先核对门禁；门禁态或核对失败时先不挂载页面，避免页面在门禁未放行时发起业务请求。
 *   页面一经挂载即保持挂载，之后门禁再生效时由遮罩拦截而不卸载页面，保留未保存的页面状态。
 * - 核对失败或超时：业务请求在请求客户端本地拒绝，这里给出可见的重试入口；重试放行后补拉此前失败的查询。
 * 随工作区实例（切换租户或会话版本）重新挂载并重新判定。
 */
export function AnnouncementGateBootHold({ sessionManager, children }: AnnouncementGateBootHoldProps) {
  const status = useAnnouncementGateStatus(sessionManager)
  const [isRetrying, setIsRetrying] = useState(false)
  // 重试期间保持提示与焦点原位，取得放行结论后才首次挂载页面
  const canRender = status === 'open' || status === 'exempt' || (status === 'checking' && !isRetrying)
  const [released, setReleased] = useState(canRender)
  if (canRender && !released) {
    setReleased(true)
  }

  const handleRetry = async () => {
    const gate = sessionManager.announcementGate
    setIsRetrying(true)
    try {
      gate.invalidate()
      await gate.ensureChecked()
    } finally {
      setIsRetrying(false)
    }
    if (gate.getStatus() === 'open') {
      await sessionManager.queryClient.refetchQueries({
        type: 'active',
        predicate: (query) => query.state.status === 'error',
      })
    }
  }

  return (
    <>
      {status === 'failed' || (isRetrying && status === 'checking') ? (
        <div className="mb-3">
          <Alert status="warning" role="alert" data-testid="announcement-gate-unavailable">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>暂时无法确认是否有待确认的强制公告</Alert.Title>
              <Alert.Description className="text-xs">业务数据已暂停加载，请检查网络后重试。</Alert.Description>
            </Alert.Content>
            <Button
              type="button"
              size="sm"
              variant="outline"
              isPending={isRetrying}
              onPress={() => {
                void handleRetry()
              }}
            >
              重试
            </Button>
          </Alert>
        </div>
      ) : null}
      {released ? children : null}
    </>
  )
}
