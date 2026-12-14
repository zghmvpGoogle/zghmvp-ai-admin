import { Alert, Button, Popover, Spinner } from '@heroui/react'
import { Building2, Check, ChevronsUpDown, Headphones, ShieldCheck } from 'lucide-react'
import { useState } from 'react'
import { useStore } from 'zustand'

import {
  ErrorCode,
  MyTenantStatus,
  SessionType,
  type MySupportAccessGrantItem,
  type MyTenantItem,
} from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { getTenantStatusMeta } from '@/features/session/components/SelectTenantPage'
import { useListMyTenantsQuery } from '@/features/session/hooks'
import { useMySupportAccessGrantsQuery } from '@/features/support/hooks'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatRemainingDuration } from '@/lib/format'
import type { SessionManager } from '@/lib/session-manager'
import { runWorkspaceSwitchGuards } from '@/lib/workspace-switch-guard'

export interface WorkspaceSwitcherProps {
  sessionManager: SessionManager
}

export function WorkspaceSwitcher({ sessionManager }: WorkspaceSwitcherProps) {
  const session = useStore(sessionManager.store, (state) => state.session)
  const [isOpen, setIsOpen] = useState(false)
  const [switchingKey, setSwitchingKey] = useState<string | null>(null)
  const [switchError, setSwitchError] = useState<string | null>(null)
  const [pendingConfirm, setPendingConfirm] = useState<{
    message: string
    proceed: () => Promise<void>
  } | null>(null)

  const tenantsQuery = useListMyTenantsQuery(sessionManager, { page: 1, page_size: 100 }, { enabled: isOpen })
  const supportGrantsQuery = useMySupportAccessGrantsQuery(sessionManager, {
    enabled: isOpen && Boolean(session?.can_enter_platform),
  })
  const items: readonly MyTenantItem[] = tenantsQuery.data?.data.items ?? []
  const supportGrants: readonly MySupportAccessGrantItem[] =
    supportGrantsQuery.data?.status === 200 ? supportGrantsQuery.data.data.items : []

  if (session === null) {
    return null
  }

  const isPlatformActive = session.session_type === SessionType.platform
  const isSupportActive = Boolean(session.support)
  const currentTenantId =
    session.session_type === SessionType.tenant && !isSupportActive ? (session.tenant?.tenant_id ?? null) : null
  const currentLabel = isPlatformActive ? '平台管理' : (session.tenant?.name ?? '选择工作区')

  const executeWithGuard = async (key: string, action: () => Promise<void>, skipGuard = false) => {
    setSwitchError(null)
    setPendingConfirm(null)
    setSwitchingKey(key)
    try {
      if (!skipGuard) {
        const guard = await runWorkspaceSwitchGuards()
        if (!guard.ok) {
          setPendingConfirm({
            message: guard.message,
            proceed: () => executeWithGuard(key, action, true),
          })
          return
        }
      }
      await action()
    } finally {
      setSwitchingKey(null)
    }
  }

  const handleSelectPlatform = async () => {
    if (!session.can_enter_platform || switchingKey !== null) {
      return
    }
    if (isPlatformActive) {
      setIsOpen(false)
      return
    }

    await executeWithGuard('platform', async () => {
      try {
        await sessionManager.enterPlatformWorkspace()
        setIsOpen(false)
      } catch (error) {
        if (isGloballyHandledClientError(error)) {
          return
        }
        if (error instanceof ApiError) {
          if (
            error.code === ErrorCode.AUTH_REQUIRED ||
            error.code === ErrorCode.AUTH_SESSION_REVOKED ||
            error.code === ErrorCode.PASSWORD_CHANGE_REQUIRED
          ) {
            setIsOpen(false)
            return
          }
          setSwitchError(error.response.message || '切换平台管理工作区失败')
          return
        }
        setSwitchError('网络异常，切换工作区失败')
      }
    })
  }

  const handleSelectTenant = async (item: MyTenantItem) => {
    if (!item.can_enter || item.status !== MyTenantStatus.ready || switchingKey !== null) {
      return
    }
    if (currentTenantId === item.tenant_id) {
      setIsOpen(false)
      return
    }

    await executeWithGuard(`tenant:${item.tenant_id}`, async () => {
      try {
        await sessionManager.enterTenantWorkspace(item.tenant_id)
        setIsOpen(false)
      } catch (error) {
        if (isGloballyHandledClientError(error)) {
          return
        }
        if (error instanceof ApiError) {
          if (
            error.code === ErrorCode.AUTH_REQUIRED ||
            error.code === ErrorCode.AUTH_SESSION_REVOKED ||
            error.code === ErrorCode.PASSWORD_CHANGE_REQUIRED ||
            error.code === ErrorCode.TENANT_MAINTENANCE ||
            error.code === ErrorCode.TENANT_UNAVAILABLE ||
            error.code === ErrorCode.TENANT_SELECTION_REQUIRED
          ) {
            setIsOpen(false)
            return
          }
          setSwitchError(error.response.message || '切换租户工作区失败')
          return
        }
        setSwitchError('网络异常，切换工作区失败')
      }
    })
  }

  const handleSelectSupport = async (grant: MySupportAccessGrantItem) => {
    if (switchingKey !== null) {
      return
    }
    if (session.support?.grant_id === grant.grant_id) {
      setIsOpen(false)
      return
    }
    await executeWithGuard(`support:${grant.grant_id}`, async () => {
      try {
        await sessionManager.enterSupportWorkspace(grant.grant_id)
        setIsOpen(false)
      } catch (error) {
        if (isGloballyHandledClientError(error)) {
          return
        }
        if (error instanceof ApiError) {
          if (
            error.code === ErrorCode.AUTH_REQUIRED ||
            error.code === ErrorCode.AUTH_SESSION_REVOKED ||
            error.code === ErrorCode.PASSWORD_CHANGE_REQUIRED ||
            error.code === ErrorCode.TENANT_MAINTENANCE ||
            error.code === ErrorCode.TENANT_UNAVAILABLE
          ) {
            setIsOpen(false)
            return
          }
          setSwitchError(error.response.message || '进入排障会话失败')
          return
        }
        setSwitchError('网络异常，进入排障会话失败')
      }
    })
  }

  return (
    <Popover
      isOpen={isOpen}
      onOpenChange={(nextOpen) => {
        setIsOpen(nextOpen)
        if (!nextOpen) {
          setSwitchError(null)
          setPendingConfirm(null)
        }
      }}
    >
      <Popover.Trigger>
        <Button
          size="sm"
          variant="outline"
          aria-label="切换工作区"
          data-testid="workspace-switcher-trigger"
          className="max-w-28 min-w-0 gap-1 rounded-md bg-surface px-2 text-xs font-medium text-foreground sm:max-w-36 sm:gap-1.5 sm:px-2.5 md:max-w-44 xl:max-w-56"
        >
          {isPlatformActive ? (
            <ShieldCheck className="size-3.5 shrink-0 text-accent" aria-hidden="true" />
          ) : (
            <Building2 className="size-3.5 shrink-0 text-accent" aria-hidden="true" />
          )}
          <span className="truncate">{currentLabel}</span>
          <ChevronsUpDown className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
        </Button>
      </Popover.Trigger>

      <Popover.Content placement="bottom start" className="w-80 rounded-lg border border-separator bg-overlay p-0">
        <Popover.Dialog
          aria-label="切换工作区列表"
          className="flex flex-col gap-2 p-2.5 focus:outline-none focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-accent"
        >
          <div className="px-1.5 pt-0.5 text-xs font-semibold text-muted">切换工作区</div>

          {switchError !== null ? (
            <Alert status="danger" role="alert">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Description>{switchError}</Alert.Description>
              </Alert.Content>
            </Alert>
          ) : null}

          {pendingConfirm !== null ? (
            <div
              role="alert"
              className="grid gap-2 rounded-md border border-warning/40 bg-warning-soft/40 p-2.5 text-xs text-warning-soft-foreground"
            >
              <p>{pendingConfirm.message}。仍要放弃未同步草稿并切换工作区吗？</p>
              <div className="flex justify-end gap-1.5">
                <Button
                  size="sm"
                  variant="ghost"
                  onPress={() => {
                    setPendingConfirm(null)
                  }}
                >
                  取消
                </Button>
                <Button
                  size="sm"
                  variant="danger"
                  onPress={() => {
                    void pendingConfirm.proceed()
                  }}
                >
                  放弃并切换
                </Button>
              </div>
            </div>
          ) : null}

          {session.can_enter_platform ? (
            <div className="flex flex-col gap-1">
              <button
                type="button"
                disabled={switchingKey !== null}
                onClick={() => {
                  void handleSelectPlatform()
                }}
                className={`flex w-full items-center justify-between gap-2 rounded-md px-2.5 py-2 text-left text-xs transition-colors focus-visible:outline-2 focus-visible:outline-accent disabled:opacity-60 motion-reduce:transition-none ${
                  isPlatformActive
                    ? 'bg-accent-soft font-semibold text-accent-soft-foreground'
                    : 'text-foreground hover:bg-surface-secondary'
                }`}
              >
                <span className="flex min-w-0 items-center gap-2">
                  <ShieldCheck className="size-4 shrink-0" aria-hidden="true" />
                  <span className="truncate">平台管理</span>
                </span>
                {switchingKey === 'platform' ? (
                  <Spinner color="current" size="sm" />
                ) : isPlatformActive ? (
                  <Check className="size-4 shrink-0" aria-hidden="true" />
                ) : null}
              </button>
            </div>
          ) : null}

          {session.can_enter_platform ? <div className="h-px bg-separator" role="separator" /> : null}

          <div className="flex max-h-72 flex-col gap-1 overflow-y-auto overscroll-contain">
            {tenantsQuery.isLoading ? (
              <div className="flex items-center justify-center gap-2 py-4 text-xs text-muted">
                <Spinner color="accent" size="sm" />
                <span>正在加载我的租户…</span>
              </div>
            ) : tenantsQuery.isError ? (
              <div className="flex items-center justify-between gap-2 px-2 py-2 text-xs text-danger">
                <span>加载租户列表失败</span>
                <Button
                  size="sm"
                  variant="ghost"
                  onPress={() => {
                    void tenantsQuery.refetch()
                  }}
                >
                  重试
                </Button>
              </div>
            ) : items.length === 0 ? (
              <p className="px-2 py-3 text-xs text-muted">暂无已加入的单位工作区</p>
            ) : (
              items.map((item) => {
                const statusMeta = getTenantStatusMeta(item.status)
                const isEnterable = item.can_enter && item.status === MyTenantStatus.ready
                const isActive = currentTenantId === item.tenant_id
                const isSwitchingThis = switchingKey === `tenant:${item.tenant_id}`

                if (!isEnterable) {
                  return (
                    <div
                      key={item.tenant_id}
                      aria-disabled="true"
                      className="flex flex-col gap-1 rounded-md bg-surface-secondary px-2.5 py-2 opacity-65"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="truncate text-xs font-medium text-foreground">{item.name}</span>
                        <ProChip tone={statusMeta.tone}>{statusMeta.label}</ProChip>
                      </div>
                      <span className="text-[11px] text-muted">{item.unavailable_reason ?? '当前状态暂不可进入'}</span>
                    </div>
                  )
                }

                return (
                  <button
                    key={item.tenant_id}
                    type="button"
                    disabled={switchingKey !== null}
                    onClick={() => {
                      void handleSelectTenant(item)
                    }}
                    className={`flex w-full flex-col gap-1 rounded-md px-2.5 py-2 text-left transition-colors focus-visible:outline-2 focus-visible:outline-accent disabled:opacity-60 motion-reduce:transition-none ${
                      isActive
                        ? 'bg-accent-soft text-accent-soft-foreground'
                        : 'text-foreground hover:bg-surface-secondary'
                    }`}
                  >
                    <div className="flex w-full items-center justify-between gap-2">
                      <span className="truncate text-xs font-medium">{item.name}</span>
                      <span className="flex shrink-0 items-center gap-1.5">
                        <ProChip tone={statusMeta.tone}>{statusMeta.label}</ProChip>
                        {isSwitchingThis ? (
                          <Spinner color="current" size="sm" />
                        ) : isActive ? (
                          <Check className="size-3.5 shrink-0" aria-hidden="true" />
                        ) : null}
                      </span>
                    </div>
                    <div className="flex items-center justify-between gap-2 text-[11px] text-muted">
                      <span className="font-mono">{item.code}</span>
                      {item.employee ? (
                        <span className="truncate">
                          {item.employee.primary_department_name
                            ? `${item.employee.display_name} · ${item.employee.primary_department_name}`
                            : item.employee.display_name}
                        </span>
                      ) : null}
                    </div>
                  </button>
                )
              })
            )}
          </div>
          {supportGrants.length > 0 ? (
            <>
              <div className="h-px bg-separator" role="separator" />
              <div className="px-1.5 text-[11px] font-semibold text-muted">排障入口</div>
              <div className="flex max-h-40 flex-col gap-1 overflow-y-auto overscroll-contain">
                {supportGrants.map((grant) => {
                  const isActiveSupport = session.support?.grant_id === grant.grant_id
                  const isSwitchingThis = switchingKey === `support:${grant.grant_id}`
                  return (
                    <button
                      key={grant.grant_id}
                      type="button"
                      disabled={switchingKey !== null}
                      onClick={() => {
                        void handleSelectSupport(grant)
                      }}
                      className={`flex w-full flex-col gap-0.5 rounded-md px-2.5 py-2 text-left text-xs transition-colors focus-visible:outline-2 focus-visible:outline-accent disabled:opacity-60 motion-reduce:transition-none ${
                        isActiveSupport
                          ? 'bg-warning-soft text-warning-soft-foreground'
                          : 'text-foreground hover:bg-surface-secondary'
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="flex min-w-0 items-center gap-1.5">
                          <Headphones className="size-3.5 shrink-0" aria-hidden="true" />
                          <span className="truncate font-medium">{grant.tenant_name}</span>
                        </span>
                        {isSwitchingThis ? (
                          <Spinner color="current" size="sm" />
                        ) : isActiveSupport ? (
                          <Check className="size-3.5 shrink-0" aria-hidden="true" />
                        ) : (
                          <ProChip tone="warning">排障</ProChip>
                        )}
                      </div>
                      <span className="text-[11px] text-muted tabular-nums">
                        {formatRemainingDuration(grant.expires_at)}
                      </span>
                    </button>
                  )
                })}
              </div>
            </>
          ) : null}
        </Popover.Dialog>
      </Popover.Content>
    </Popover>
  )
}
