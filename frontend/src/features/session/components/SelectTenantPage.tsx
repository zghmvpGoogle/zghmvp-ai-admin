import { Alert, Button, Card, CloseButton, Spinner } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import { ArrowRight, Building2, Headphones, LogOut, RefreshCw, ShieldCheck } from 'lucide-react'
import { useState } from 'react'
import { useStore } from 'zustand'

import {
  ErrorCode,
  MyTenantStatus,
  SessionType,
  type CurrentSessionResponse,
  type MySupportAccessGrantItem,
  type MyTenantItem,
} from '@/api/generated/model'
import { ProChip, type ProChipColor } from '@/components/common/ProChip'
import { EnforcedAnnouncementGateHost } from '@/features/notifications/components/EnforcedAnnouncementGateHost'
import { useListMyTenantsQuery, useLogoutMutation } from '@/features/session/hooks'
import { SUPPORT_MAX_FIELD_LEVEL_SHORT_LABELS } from '@/features/support/constants'
import { useMySupportAccessGrantsQuery } from '@/features/support/hooks'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatDateTime, formatRemainingDuration } from '@/lib/format'
import { resolveDefaultRouteForSession, type SessionManager } from '@/lib/session-manager'

export interface SelectTenantPageProps {
  session: CurrentSessionResponse
  sessionManager: SessionManager
}

export function getTenantStatusMeta(status: MyTenantStatus): { label: string; tone: ProChipColor } {
  switch (status) {
    case MyTenantStatus.ready:
      return { label: '已就绪', tone: 'success' }
    case MyTenantStatus.maintenance:
      return { label: '维护中', tone: 'warning' }
    case MyTenantStatus.expired:
      return { label: '已到期', tone: 'danger' }
  }
}

export function SelectTenantPage({ session: initialSession, sessionManager }: SelectTenantPageProps) {
  const router = useRouter()
  const liveSession = useStore(sessionManager.store, (state) => state.session) ?? initialSession
  const unavailableNotice = useStore(sessionManager.store, (state) => state.workspaceUnavailableMessage)
  const announcementAckBlocked = useStore(sessionManager.store, (state) => state.announcementAckBlocked)

  const [switchingTarget, setSwitchingTarget] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)

  const tenantsQuery = useListMyTenantsQuery(
    sessionManager,
    { page: 1, page_size: 100 },
    { enabled: !announcementAckBlocked },
  )
  const supportGrantsQuery = useMySupportAccessGrantsQuery(sessionManager, {
    enabled: liveSession.can_enter_platform && !announcementAckBlocked,
  })
  const logoutMutation = useLogoutMutation(sessionManager)

  const isBlockedByAnnouncementGate =
    announcementAckBlocked ||
    (tenantsQuery.error instanceof ApiError && tenantsQuery.error.code === ErrorCode.ANNOUNCEMENT_ACK_REQUIRED)

  const items: readonly MyTenantItem[] = tenantsQuery.data?.data.items ?? []
  const supportGrants: readonly MySupportAccessGrantItem[] =
    supportGrantsQuery.data?.status === 200 ? supportGrantsQuery.data.data.items : []
  const hasAnyEntry = items.length > 0 || liveSession.can_enter_platform || supportGrants.length > 0
  const isBusy = switchingTarget !== null || logoutMutation.isPending

  const handleEnterTenant = async (item: MyTenantItem) => {
    if (!item.can_enter || item.status !== MyTenantStatus.ready || isBusy) {
      return
    }

    if (
      liveSession.session_type === SessionType.tenant &&
      !liveSession.support &&
      liveSession.tenant?.tenant_id === item.tenant_id
    ) {
      await router.navigate({ href: resolveDefaultRouteForSession(liveSession) })
      return
    }

    setActionError(null)
    setSwitchingTarget(`tenant:${item.tenant_id}`)
    try {
      await sessionManager.enterTenantWorkspace(item.tenant_id)
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }
      if (error instanceof ApiError) {
        if (
          error.code === ErrorCode.AUTH_REQUIRED ||
          error.code === ErrorCode.AUTH_SESSION_REVOKED ||
          error.code === ErrorCode.PASSWORD_CHANGE_REQUIRED ||
          error.code === ErrorCode.ANNOUNCEMENT_ACK_REQUIRED ||
          error.code === ErrorCode.TENANT_MAINTENANCE ||
          error.code === ErrorCode.TENANT_UNAVAILABLE ||
          error.code === ErrorCode.TENANT_SELECTION_REQUIRED
        ) {
          return
        }
        setActionError(error.response.message || '进入租户工作区失败，请稍后重试')
        return
      }
      setActionError('网络连接异常，进入租户工作区失败，请检查网络后重试')
    } finally {
      setSwitchingTarget(null)
    }
  }

  const handleEnterPlatform = async () => {
    if (!liveSession.can_enter_platform || isBusy) {
      return
    }

    if (liveSession.session_type === SessionType.platform) {
      await router.navigate({ href: resolveDefaultRouteForSession(liveSession) })
      return
    }

    setActionError(null)
    setSwitchingTarget('platform')
    try {
      await sessionManager.enterPlatformWorkspace()
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }
      if (error instanceof ApiError) {
        if (
          error.code === ErrorCode.AUTH_REQUIRED ||
          error.code === ErrorCode.AUTH_SESSION_REVOKED ||
          error.code === ErrorCode.PASSWORD_CHANGE_REQUIRED ||
          error.code === ErrorCode.ANNOUNCEMENT_ACK_REQUIRED
        ) {
          return
        }
        if (error.code === ErrorCode.PERMISSION_DENIED) {
          setActionError('当前账号不具备进入平台管理工作区的权限')
          return
        }
        setActionError('进入平台管理工作区失败，请稍后重试')
        return
      }
      setActionError('网络连接异常，进入平台管理工作区失败，请检查网络后重试')
    } finally {
      setSwitchingTarget(null)
    }
  }

  const handleEnterSupport = async (grant: MySupportAccessGrantItem) => {
    if (isBusy) {
      return
    }
    setActionError(null)
    setSwitchingTarget(`support:${grant.grant_id}`)
    try {
      await sessionManager.enterSupportWorkspace(grant.grant_id)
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
          return
        }
        setActionError(error.response.message || '进入排障会话失败，请稍后重试')
        return
      }
      setActionError('网络连接异常，进入排障会话失败，请检查网络后重试')
    } finally {
      setSwitchingTarget(null)
    }
  }

  const handleLogout = async () => {
    setActionError(null)
    try {
      await logoutMutation.mutateAsync()
    } catch (error) {
      if (!isGloballyHandledClientError(error)) {
        setActionError('退出登录失败，请检查网络后重试')
      }
    }
  }

  return (
    <main className="min-h-screen bg-background px-4 py-8 text-foreground sm:px-6 lg:px-8">
      <div className="mx-auto flex w-full max-w-4xl flex-col gap-5">
        <header className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-separator bg-surface px-5 py-4 shadow-surface">
          <div className="flex items-center gap-3">
            <span
              aria-hidden="true"
              className="flex size-9 shrink-0 items-center justify-center rounded-md bg-accent text-accent-foreground"
            >
              <ShieldCheck className="size-5" />
            </span>
            <div>
              <h1 className="text-lg font-semibold tracking-tight text-foreground">选择工作区</h1>
              <p className="text-xs text-muted">
                当前账号：{liveSession.account.display_name}（{liveSession.account.username}）
              </p>
            </div>
          </div>

          {hasAnyEntry || tenantsQuery.isLoading || tenantsQuery.isError ? (
            <Button
              type="button"
              size="sm"
              variant="outline"
              isDisabled={isBusy}
              isPending={logoutMutation.isPending}
              onPress={() => {
                void handleLogout()
              }}
            >
              <LogOut className="size-3.5" aria-hidden="true" />
              退出登录
            </Button>
          ) : null}
        </header>

        {unavailableNotice !== null ? (
          <Alert status="warning" role="alert">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>{unavailableNotice}</Alert.Description>
            </Alert.Content>
            <CloseButton
              aria-label="关闭工作区提示"
              onPress={() => {
                sessionManager.store.getState().setWorkspaceUnavailableMessage(null)
              }}
            />
          </Alert>
        ) : null}

        {actionError !== null ? (
          <Alert status="danger" role="alert">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>{actionError}</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}

        {isBlockedByAnnouncementGate ? (
          <Card className="rounded-lg border border-separator bg-surface p-8">
            <div role="status" aria-live="polite" className="flex flex-col items-center gap-3 text-center">
              <Spinner color="accent" size="md" />
              <p className="text-sm font-medium text-foreground">
                请先阅读并确认必读紧急公告，确认完成后将自动加载工作区列表…
              </p>
            </div>
          </Card>
        ) : tenantsQuery.isLoading ? (
          <Card className="rounded-lg border border-separator bg-surface p-8">
            <div role="status" aria-live="polite" className="flex flex-col items-center gap-3 text-center">
              <Spinner color="accent" size="md" />
              <p className="text-sm font-medium text-foreground">正在加载可访问的工作区…</p>
            </div>
          </Card>
        ) : tenantsQuery.isError ? (
          <Card className="rounded-lg border border-separator bg-surface p-6">
            <div className="flex flex-col items-center gap-3 text-center">
              <p className="text-sm font-semibold text-danger">获取工作区列表失败</p>
              <p className="text-xs text-muted">请检查网络连接后重新加载工作区列表。</p>
              <Button
                type="button"
                size="sm"
                variant="primary"
                isPending={tenantsQuery.isFetching}
                onPress={() => {
                  void tenantsQuery.refetch()
                }}
              >
                <RefreshCw className="size-3.5" aria-hidden="true" />
                重新加载
              </Button>
            </div>
          </Card>
        ) : !hasAnyEntry ? (
          <Card className="rounded-lg border border-separator bg-surface p-8">
            <div className="flex flex-col items-center gap-4 text-center">
              <span
                aria-hidden="true"
                className="flex size-11 items-center justify-center rounded-md border border-separator bg-surface-secondary text-muted"
              >
                <Building2 className="size-5" />
              </span>
              <div className="flex flex-col gap-1">
                <h2 className="text-base font-semibold text-foreground">当前账号没有可进入的工作区</h2>
                <p className="text-sm text-muted">
                  当前账号暂未加入可用的单位工作区，也不具备平台管理员权限。请联系管理员开通后重新登录。
                </p>
              </div>
              <Button
                type="button"
                variant="outline"
                isDisabled={isBusy}
                isPending={logoutMutation.isPending}
                onPress={() => {
                  void handleLogout()
                }}
              >
                <LogOut className="size-4" aria-hidden="true" />
                退出登录
              </Button>
            </div>
          </Card>
        ) : (
          <div className="flex flex-col gap-5">
            {liveSession.can_enter_platform ? (
              <section aria-label="平台管理入口" className="flex flex-col gap-2.5">
                <h2 className="text-xs font-semibold tracking-wide text-muted">平台管理</h2>
                <button
                  type="button"
                  disabled={isBusy}
                  onClick={() => {
                    void handleEnterPlatform()
                  }}
                  className="group flex w-full items-center justify-between gap-4 rounded-lg border border-separator bg-surface p-4 text-left shadow-surface transition-colors hover:border-accent hover:bg-surface-secondary focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent disabled:cursor-not-allowed disabled:opacity-60 motion-reduce:transition-none"
                >
                  <div className="flex min-w-0 items-center gap-3.5">
                    <span
                      aria-hidden="true"
                      className="flex size-10 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
                    >
                      <ShieldCheck className="size-5" />
                    </span>
                    <div className="flex min-w-0 flex-col gap-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-sm font-semibold text-foreground">进入平台管理</span>
                        {liveSession.session_type === SessionType.platform ? (
                          <ProChip tone="accent">当前工作区</ProChip>
                        ) : null}
                      </div>
                      <span className="text-xs text-muted">管理平台管理员、功能套餐与租户实例生命周期</span>
                    </div>
                  </div>

                  <span className="flex shrink-0 items-center gap-1.5 text-xs font-medium text-link">
                    {switchingTarget === 'platform' ? (
                      <>
                        <Spinner color="current" size="sm" />
                        切换中…
                      </>
                    ) : (
                      <>
                        进入
                        <ArrowRight className="size-4" aria-hidden="true" />
                      </>
                    )}
                  </span>
                </button>
              </section>
            ) : null}

            {supportGrants.length > 0 ? (
              <section aria-label="可用排障授权入口" className="flex flex-col gap-2.5">
                <h2 className="text-xs font-semibold tracking-wide text-muted">
                  平台排障限时授权（<span className="tabular-nums">{supportGrants.length}</span>）
                </h2>
                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                  {supportGrants.map((grant) => {
                    const isEnteringThis = switchingTarget === `support:${grant.grant_id}`
                    return (
                      <button
                        key={grant.grant_id}
                        type="button"
                        disabled={isBusy}
                        data-testid={`support-grant-card-${grant.tenant_code}`}
                        onClick={() => {
                          void handleEnterSupport(grant)
                        }}
                        className="group flex flex-col justify-between gap-3 rounded-lg border border-warning-border bg-surface p-4 text-left shadow-surface transition-colors hover:bg-surface-secondary focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent disabled:cursor-not-allowed disabled:opacity-60 motion-reduce:transition-none"
                      >
                        <div className="flex w-full items-start justify-between gap-2">
                          <div className="flex min-w-0 items-center gap-2.5">
                            <span
                              aria-hidden="true"
                              className="flex size-8 shrink-0 items-center justify-center rounded-md bg-warning-soft text-warning-soft-foreground"
                            >
                              <Headphones className="size-4" />
                            </span>
                            <div className="min-w-0">
                              <span className="block truncate text-sm font-semibold text-foreground">
                                {grant.tenant_name}
                              </span>
                              <span className="font-mono text-xs text-muted">{grant.tenant_code}</span>
                            </div>
                          </div>
                          <ProChip tone="warning">
                            {SUPPORT_MAX_FIELD_LEVEL_SHORT_LABELS[grant.max_field_level]}
                          </ProChip>
                        </div>

                        <div className="flex w-full items-center justify-between gap-2 border-t border-separator pt-2.5 text-xs">
                          <span className="truncate text-muted tabular-nums">
                            有效期至 {formatDateTime(grant.expires_at)}（{formatRemainingDuration(grant.expires_at)}）
                          </span>
                          <span className="flex shrink-0 items-center gap-1 font-medium text-link">
                            {isEnteringThis ? (
                              <>
                                <Spinner color="current" size="sm" />
                                进入中…
                              </>
                            ) : (
                              <>
                                进入排障
                                <ArrowRight className="size-3.5" aria-hidden="true" />
                              </>
                            )}
                          </span>
                        </div>
                      </button>
                    )
                  })}
                </div>
              </section>
            ) : null}

            {items.length > 0 ? (
              <section aria-label="我的租户工作区" className="flex flex-col gap-2.5">
                <h2 className="text-xs font-semibold tracking-wide text-muted">
                  单位工作区（<span className="tabular-nums">{items.length}</span>）
                </h2>
                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                  {items.map((item) => {
                    const statusMeta = getTenantStatusMeta(item.status)
                    const isEnterable = item.can_enter && item.status === MyTenantStatus.ready
                    const isCurrentTenant =
                      liveSession.session_type === SessionType.tenant &&
                      !liveSession.support &&
                      liveSession.tenant?.tenant_id === item.tenant_id
                    const isEnteringThis = switchingTarget === `tenant:${item.tenant_id}`

                    if (!isEnterable) {
                      return (
                        <div
                          key={item.tenant_id}
                          aria-disabled="true"
                          data-testid={`tenant-card-${item.code}`}
                          className="flex flex-col justify-between gap-3 rounded-lg border border-separator bg-surface-secondary p-4 opacity-70"
                        >
                          <div className="flex items-start justify-between gap-2">
                            <div className="min-w-0">
                              <div className="flex flex-wrap items-center gap-2">
                                <span className="truncate text-sm font-semibold text-foreground">{item.name}</span>
                              </div>
                              <p className="mt-0.5 font-mono text-xs text-muted">编码：{item.code}</p>
                            </div>
                            <ProChip tone={statusMeta.tone}>{statusMeta.label}</ProChip>
                          </div>

                          <div className="border-t border-separator pt-2.5 text-xs text-muted">
                            {item.unavailable_reason ?? '该工作区当前暂不可进入'}
                          </div>
                        </div>
                      )
                    }

                    const employeeLine = item.employee
                      ? item.employee.primary_department_name
                        ? `${item.employee.display_name} · ${item.employee.primary_department_name}`
                        : item.employee.display_name
                      : '未关联员工姓名'

                    return (
                      <button
                        key={item.tenant_id}
                        type="button"
                        disabled={isBusy}
                        data-testid={`tenant-card-${item.code}`}
                        onClick={() => {
                          void handleEnterTenant(item)
                        }}
                        className="group flex flex-col justify-between gap-3 rounded-lg border border-separator bg-surface p-4 text-left shadow-surface transition-colors hover:border-accent hover:bg-surface-secondary focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent disabled:cursor-not-allowed disabled:opacity-60 motion-reduce:transition-none"
                      >
                        <div className="flex w-full items-start justify-between gap-2">
                          <div className="min-w-0">
                            <div className="flex flex-wrap items-center gap-2">
                              <span className="truncate text-sm font-semibold text-foreground">{item.name}</span>
                              {isCurrentTenant ? <ProChip tone="accent">当前工作区</ProChip> : null}
                            </div>
                            <p className="mt-0.5 font-mono text-xs text-muted">编码：{item.code}</p>
                          </div>
                          <ProChip tone={statusMeta.tone}>{statusMeta.label}</ProChip>
                        </div>

                        <div className="flex w-full items-center justify-between gap-2 border-t border-separator pt-2.5">
                          <span className="truncate text-xs text-muted">员工身份：{employeeLine}</span>
                          <span className="flex shrink-0 items-center gap-1 text-xs font-medium text-link">
                            {isEnteringThis ? (
                              <>
                                <Spinner color="current" size="sm" />
                                进入中…
                              </>
                            ) : (
                              <>
                                进入工作区
                                <ArrowRight className="size-3.5" aria-hidden="true" />
                              </>
                            )}
                          </span>
                        </div>
                      </button>
                    )
                  })}
                </div>
              </section>
            ) : null}
          </div>
        )}
      </div>
      <EnforcedAnnouncementGateHost
        session={liveSession}
        sessionManager={sessionManager}
        onGateCleared={() => {
          setActionError(null)
          void tenantsQuery.refetch()
          if (liveSession.can_enter_platform) {
            void supportGrantsQuery.refetch()
          }
        }}
      />
    </main>
  )
}
