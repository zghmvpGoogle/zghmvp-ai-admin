import { Button, Card, Modal, Spinner } from '@heroui/react'
import { BarChart3, RefreshCw, Wrench } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'

import { useSystemMaintenanceStore } from '@/lib/system-maintenance'

export const SYSTEM_MAINTENANCE_POLL_INTERVAL_MS = 30_000
export const HEALTH_READY_ENDPOINT = '/api/v1/health/ready'

export interface SystemMaintenanceOverlayProps {
  /** 覆盖探测间隔（毫秒），默认 30 秒，便于测试验证 */
  pollIntervalMs?: number
  /** 自定义就绪探针实现，默认请求 GET /api/v1/health/ready */
  probeReady?: () => Promise<boolean>
  /** 维护恢复后的回调，默认整页重载 */
  onRecovered?: () => void
}

async function defaultProbeReady(): Promise<boolean> {
  try {
    const response = await fetch(HEALTH_READY_ENDPOINT, {
      method: 'GET',
      cache: 'no-store',
      credentials: 'same-origin',
    })
    if (!response.ok) {
      return false
    }
    const body = (await response.json()) as { status?: unknown } | null
    return body !== null && body.status === 'ok'
  } catch {
    return false
  }
}

interface SystemMaintenanceDialogProps {
  message: string
  pollIntervalMs: number
  probeReady: () => Promise<boolean>
  onRecovered?: () => void
}

function SystemMaintenanceDialog({ message, pollIntervalMs, probeReady, onRecovered }: SystemMaintenanceDialogProps) {
  const [isProbing, setIsProbing] = useState(false)
  const [probeCount, setProbeCount] = useState(0)
  const probeInFlightRef = useRef(false)
  const recoveredRef = useRef(false)
  const actionRef = useRef<HTMLButtonElement | null>(null)

  const handleCheckNow = useCallback(async () => {
    if (probeInFlightRef.current || recoveredRef.current) {
      return
    }
    probeInFlightRef.current = true
    setIsProbing(true)
    try {
      const ready = await probeReady()
      setProbeCount((prev) => prev + 1)
      if (ready) {
        recoveredRef.current = true
        if (onRecovered) {
          onRecovered()
        } else {
          window.location.reload()
        }
      }
    } finally {
      probeInFlightRef.current = false
      setIsProbing(false)
    }
  }, [onRecovered, probeReady])

  useEffect(() => {
    actionRef.current?.focus()
  }, [])

  useEffect(() => {
    const timerId = window.setInterval(() => {
      void handleCheckNow()
    }, pollIntervalMs)

    return () => {
      window.clearInterval(timerId)
    }
  }, [handleCheckNow, pollIntervalMs])

  const intervalSeconds = Math.max(1, Math.round(pollIntervalMs / 1000))

  return (
    <Modal.Backdrop
      isOpen
      isDismissable={false}
      isKeyboardDismissDisabled
      data-react-aria-top-layer="true"
      onOpenChange={() => {
        // 全局维护门禁严禁通过 Esc 或点击遮罩关闭，仅在服务恢复后自动刷新进入系统
      }}
      className="z-[calc(var(--z-index-toast)+20)] bg-background"
    >
      <Modal.Container placement="center" size="full">
        <Modal.Dialog
          role="alertdialog"
          aria-labelledby="system-maintenance-title"
          aria-describedby="system-maintenance-desc"
          data-testid="system-maintenance-overlay"
          className="overflow-y-auto overscroll-contain bg-background p-0 text-foreground"
        >
          <div className="flex min-h-full flex-col items-center justify-center bg-background px-4 py-10 text-foreground">
            <div className="my-auto w-full max-w-[408px]">
              <header className="mb-6 flex items-center justify-center gap-2.5">
                <div
                  aria-hidden="true"
                  className="flex size-9 shrink-0 items-center justify-center rounded-md bg-accent text-accent-foreground shadow-sm"
                >
                  <BarChart3 className="size-5" />
                </div>
                <div className="flex flex-col">
                  <span className="text-base leading-tight font-semibold tracking-tight text-foreground">
                    数据分析后台
                  </span>
                  <span className="text-xs leading-tight text-muted">企业级多租户数据分析与管理平台</span>
                </div>
              </header>

              <Card className="w-full p-6 shadow-surface">
                <Card.Header className="flex flex-col gap-1 p-0">
                  <Card.Title className="text-base font-semibold text-foreground">系统维护中</Card.Title>
                  <Card.Description className="text-xs leading-5 text-muted">
                    系统正在进行计划维护与升级，维护完成后将自动恢复访问。
                  </Card.Description>
                </Card.Header>

                <Card.Content className="mt-5 flex flex-col gap-4 p-0">
                  <div className="flex flex-col items-center gap-3 rounded-md border border-separator bg-surface-secondary px-4 py-6 text-center">
                    <span
                      aria-hidden="true"
                      className="flex size-10 items-center justify-center rounded-md border border-warning-border bg-warning-soft text-warning-soft-foreground"
                    >
                      <Wrench className="size-5" />
                    </span>
                    <div className="flex flex-col gap-1">
                      <h2 id="system-maintenance-title" className="text-sm font-semibold text-foreground">
                        {message}
                      </h2>
                      <p id="system-maintenance-desc" className="text-xs leading-5 text-muted tabular-nums">
                        页面每 {intervalSeconds} 秒自动探测服务恢复状态，恢复后将自动刷新进入系统。
                      </p>
                    </div>
                    {probeCount > 0 ? (
                      <p className="text-xs text-muted tabular-nums">
                        已自动探测 {probeCount} 次，系统仍在维护中，请耐心等待。
                      </p>
                    ) : null}
                  </div>

                  <Button
                    ref={actionRef}
                    type="button"
                    fullWidth
                    variant="primary"
                    isPending={isProbing}
                    onPress={() => {
                      void handleCheckNow()
                    }}
                  >
                    {({ isPending }) => (
                      <>
                        {isPending ? (
                          <Spinner color="current" size="sm" />
                        ) : (
                          <RefreshCw className="size-4" aria-hidden="true" />
                        )}
                        {isPending ? '正在检测服务状态…' : '立即检查恢复状态'}
                      </>
                    )}
                  </Button>
                </Card.Content>
              </Card>
            </div>
          </div>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

export function SystemMaintenanceOverlay({
  pollIntervalMs = SYSTEM_MAINTENANCE_POLL_INTERVAL_MS,
  probeReady = defaultProbeReady,
  onRecovered,
}: SystemMaintenanceOverlayProps) {
  const active = useSystemMaintenanceStore((state) => state.active)
  const message = useSystemMaintenanceStore((state) => state.message)

  if (!active) {
    return null
  }

  return (
    <SystemMaintenanceDialog
      message={message}
      pollIntervalMs={pollIntervalMs}
      probeReady={probeReady}
      onRecovered={onRecovered}
    />
  )
}
