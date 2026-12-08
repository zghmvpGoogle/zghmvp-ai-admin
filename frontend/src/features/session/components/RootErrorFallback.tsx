import { Alert, Button, Card, Spinner } from '@heroui/react'
import { useRouter, type ErrorComponentProps } from '@tanstack/react-router'
import { RefreshCw, RotateCw, ShieldAlert } from 'lucide-react'
import { createContext, type ReactNode, useContext, useState } from 'react'

import { ErrorCode } from '@/api/generated/model'
import { SystemMaintenanceOverlay } from '@/components/common/SystemMaintenanceOverlay'
import { AuthPageShell } from '@/features/session/components/AuthPageShell'
import { formatRateLimitedMessage } from '@/features/session/rate-limit'
import { ApiError, ContractError } from '@/lib/api-client'
import { BROWSER_CAPABILITY_LABELS, BrowserCapabilityError } from '@/lib/browser-capabilities'
import { isChunkLoadError } from '@/lib/chunk-error'
import { SESSION_ROUTES } from '@/lib/session-manager'

function getInitErrorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.code === ErrorCode.RATE_LIMITED) {
      return formatRateLimitedMessage(error.detail)
    }
    return '服务暂时不可用，无法完成会话初始化，请稍后重试。'
  }
  if (error instanceof ContractError) {
    return '接口返回数据异常，无法完成会话初始化，请稍后重试。'
  }
  return '网络连接异常，无法完成会话初始化，请检查网络后重试。'
}

export function reloadCurrentPage(): void {
  if (typeof window !== 'undefined') {
    window.location.reload()
  }
}

const WorkspaceShellContext = createContext(false)

export function WorkspaceShellProvider({ children }: { children: ReactNode }) {
  return <WorkspaceShellContext value={true}>{children}</WorkspaceShellContext>
}

export function RoutePendingFallback() {
  const insideWorkspaceShell = useContext(WorkspaceShellContext)
  const card = (
    <Card
      role="status"
      aria-live="polite"
      data-testid="route-pending-fallback"
      className="flex min-h-[240px] items-center justify-center rounded-lg border border-separator bg-surface p-8"
    >
      <div className="flex flex-col items-center gap-2.5 text-center">
        <Spinner size="sm" />
        <p className="text-sm text-muted">正在加载页面…</p>
      </div>
    </Card>
  )
  if (insideWorkspaceShell) {
    return card
  }
  return (
    <div data-testid="route-fallback-viewport-shell" className="min-h-screen bg-background p-4">
      {card}
    </div>
  )
}

export function RouteErrorFallback({ error, reset }: ErrorComponentProps) {
  const insideWorkspaceShell = useContext(WorkspaceShellContext)
  const router = useRouter()
  const [isRetrying, setIsRetrying] = useState(false)

  if (error instanceof ApiError && error.code === ErrorCode.SYSTEM_MAINTENANCE) {
    return <SystemMaintenanceOverlay />
  }

  const chunkFailed = isChunkLoadError(error)

  const handleRetry = () => {
    if (isRetrying) {
      return
    }
    setIsRetrying(true)
    reset()
    void router.invalidate().finally(() => {
      setIsRetrying(false)
    })
  }

  const card = (
    <Card
      role="region"
      aria-label={chunkFailed ? '页面资源加载失败' : '页面加载失败'}
      data-testid="route-error-fallback"
      className="rounded-lg border border-separator bg-surface p-6 sm:p-8"
    >
      <div className="mx-auto flex max-w-lg flex-col gap-4">
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>{chunkFailed ? '页面资源已更新或加载失败' : '页面加载失败'}</Alert.Title>
            <Alert.Description>
              {chunkFailed
                ? '系统可能已发布新版本，或当前网络波动导致页面脚本加载失败。请刷新页面以获取最新版本。'
                : '当前页面渲染或加载时遇到异常，请重试或刷新页面。'}
            </Alert.Description>
          </Alert.Content>
        </Alert>

        <div className="flex flex-wrap items-center gap-2.5">
          {chunkFailed ? (
            <>
              <Button variant="primary" onPress={reloadCurrentPage}>
                <RotateCw className="size-4" aria-hidden="true" />
                刷新页面
              </Button>
              <Button variant="outline" isPending={isRetrying} onPress={handleRetry}>
                <RefreshCw className="size-4" aria-hidden="true" />
                {isRetrying ? '正在重试…' : '重试'}
              </Button>
            </>
          ) : (
            <>
              <Button variant="primary" isPending={isRetrying} onPress={handleRetry}>
                <RefreshCw className="size-4" aria-hidden="true" />
                {isRetrying ? '正在重试…' : '重试'}
              </Button>
              <Button variant="outline" onPress={reloadCurrentPage}>
                <RotateCw className="size-4" aria-hidden="true" />
                刷新页面
              </Button>
            </>
          )}
        </div>
      </div>
    </Card>
  )

  if (insideWorkspaceShell) {
    return card
  }
  return (
    <div data-testid="route-fallback-viewport-shell" className="min-h-screen bg-background p-4">
      {card}
    </div>
  )
}

export function RootErrorFallback({ error, reset }: ErrorComponentProps) {
  const router = useRouter()
  const [isRetrying, setIsRetrying] = useState(false)

  if (error instanceof ApiError && error.code === ErrorCode.SYSTEM_MAINTENANCE) {
    return <SystemMaintenanceOverlay />
  }

  if (error instanceof BrowserCapabilityError) {
    return (
      <AuthPageShell
        title="当前浏览器不支持"
        description="当前浏览器缺少本系统运行所需的现代安全能力，请切换受支持的现代浏览器。"
      >
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>当前浏览器不支持，请切换受支持的现代浏览器</Alert.Title>
            <Alert.Description>建议使用最新版本的 Chrome、Edge、Firefox 或 Safari 浏览器访问本系统。</Alert.Description>
          </Alert.Content>
        </Alert>

        <div className="rounded-md border border-separator bg-surface-secondary p-3">
          <p className="mb-2 flex items-center gap-1.5 text-xs font-medium text-foreground">
            <ShieldAlert className="size-3.5 text-danger" aria-hidden="true" />
            <span>缺少以下必需能力</span>
          </p>
          <ul className="list-inside list-disc space-y-1 text-xs leading-5 text-muted">
            {error.missing.map((capability) => (
              <li key={capability}>{BROWSER_CAPABILITY_LABELS[capability]}</li>
            ))}
          </ul>
        </div>
      </AuthPageShell>
    )
  }

  const handleRetry = () => {
    if (isRetrying) {
      return
    }
    setIsRetrying(true)
    reset()
    void router.invalidate().finally(() => {
      setIsRetrying(false)
    })
  }

  if (isChunkLoadError(error)) {
    return (
      <AuthPageShell title="页面资源已更新或加载失败" description="系统可能已发布新版本，需要刷新页面以加载最新资源。">
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>无法加载页面资源</Alert.Title>
            <Alert.Description>
              页面脚本分片已失效或网络拉取失败，请刷新页面重新加载；若问题持续，请检查网络连接。
            </Alert.Description>
          </Alert.Content>
        </Alert>

        <div className="flex flex-col gap-2">
          <Button fullWidth variant="primary" onPress={reloadCurrentPage}>
            <RotateCw className="size-4" aria-hidden="true" />
            刷新页面
          </Button>
          <Button fullWidth variant="outline" isPending={isRetrying} onPress={handleRetry}>
            <RefreshCw className="size-4" aria-hidden="true" />
            {isRetrying ? '正在重试…' : '重试'}
          </Button>
        </div>
      </AuthPageShell>
    )
  }

  return (
    <AuthPageShell title="页面初始化失败" description="系统在恢复当前会话状态时遇到异常。">
      <Alert status="danger" role="alert">
        <Alert.Indicator />
        <Alert.Content>
          <Alert.Title>无法连接至服务</Alert.Title>
          <Alert.Description className="tabular-nums">{getInitErrorMessage(error)}</Alert.Description>
        </Alert.Content>
      </Alert>

      <Button fullWidth variant="primary" isPending={isRetrying} onPress={handleRetry}>
        <RefreshCw className="size-4" aria-hidden="true" />
        {isRetrying ? '正在重试…' : '重试'}
      </Button>
    </AuthPageShell>
  )
}

export function RootNotFoundFallback() {
  const router = useRouter()

  return (
    <AuthPageShell title="页面不存在" description="您访问的地址不存在或当前暂不可用。">
      <p className="text-sm leading-6 text-muted">请确认访问路径是否正确，或返回系统首页继续操作。</p>
      <Button
        fullWidth
        variant="primary"
        onPress={() => {
          void router.navigate({ href: SESSION_ROUTES.landing, replace: true })
        }}
      >
        返回首页
      </Button>
    </AuthPageShell>
  )
}
