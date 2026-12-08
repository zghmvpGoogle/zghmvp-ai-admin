import { Alert, AlertDialog, Button, Card, CloseButton, Spinner } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Building2, KeyRound, Laptop, LogOut, Pencil, ShieldCheck, User } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import { ErrorCode, SessionType, type MySessionItem } from '@/api/generated/model'
import { ProChip, ProRowActions } from '@/components/common/ProChip'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { NotificationPreferencesCard } from '@/features/notifications/components/NotificationPreferencesCard'
import { ChangePasswordDialog } from '@/features/profile/components/ChangePasswordDialog'
import { EditProfileDrawer } from '@/features/profile/components/EditProfileDrawer'
import {
  getGetMyProfileQueryKey,
  getListMySessionsQueryKey,
  useMyProfileQuery,
  useMySessionsQuery,
  useRevokeMyOtherSessionsMutation,
  useRevokeMySessionMutation,
} from '@/features/profile/hooks'
import { consumePendingProfileNotice } from '@/features/profile/utils/flash'
import { parseUserAgentSummary } from '@/features/profile/utils/user-agent'
import { ApiError, isStaleSessionResponseError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface ProfilePageProps {
  sessionManager?: SessionManager
}

const SESSIONS_PAGE_SIZE_OPTIONS = [10, 20, 50] as const

function formatWorkspaceLabel(item: MySessionItem): string {
  if (item.session_type === SessionType.platform) {
    return '平台管理'
  }
  if (item.session_type === SessionType.pending_tenant) {
    return '待选工作区'
  }
  return item.tenant_name?.trim() || '租户工作区'
}

export function ProfilePage({ sessionManager = defaultSessionManager }: ProfilePageProps) {
  const queryClient = useQueryClient()
  const isSupportSession = useStore(sessionManager.store, (state) => state.session?.support != null)
  const [sessionsPage, setSessionsPage] = useState(1)
  const [sessionsPageSize, setSessionsPageSize] = useState(20)

  const [editDrawerOpen, setEditDrawerOpen] = useState(false)
  const [passwordDialogOpen, setPasswordDialogOpen] = useState(false)
  const [revokeOthersConfirmOpen, setRevokeOthersConfirmOpen] = useState(false)
  const [revokingSessionId, setRevokingSessionId] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(() => {
    if (sessionManager.store.getState().session === null) {
      return null
    }
    const pending = consumePendingProfileNotice(sessionManager)
    return pending ? { status: 'success', message: pending } : null
  })

  const profileQuery = useMyProfileQuery(sessionManager)
  const sessionsQuery = useMySessionsQuery({ page: sessionsPage, page_size: sessionsPageSize }, sessionManager)
  const revokeSessionMutation = useRevokeMySessionMutation(sessionManager)
  const revokeOthersMutation = useRevokeMyOtherSessionsMutation(sessionManager)

  const profile = profileQuery.data?.status === 200 ? profileQuery.data.data : null
  const sessionsData = sessionsQuery.data?.status === 200 ? sessionsQuery.data.data : null
  const sessionItems: MySessionItem[] = sessionsData?.items ?? []
  const sessionTotal = sessionsData?.total ?? 0
  const hasOtherSessions = sessionTotal > 1 || sessionItems.some((item) => !item.is_current)

  const refreshProfileAndSessions = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: getGetMyProfileQueryKey() }),
      queryClient.invalidateQueries({ queryKey: getListMySessionsQueryKey() }),
    ])
  }

  const handleRevokeSingle = async (item: MySessionItem) => {
    setFeedback(null)
    setRevokingSessionId(item.session_id)
    try {
      await revokeSessionMutation.mutateAsync({ sessionId: item.session_id })
      setFeedback({ status: 'success', message: '已下线该登录设备' })
      await queryClient.invalidateQueries({ queryKey: getListMySessionsQueryKey() })
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      if (error instanceof ApiError && error.code === ErrorCode.NOT_FOUND) {
        setFeedback({ status: 'danger', message: '该会话已失效或不存在，已刷新列表' })
        await queryClient.invalidateQueries({ queryKey: getListMySessionsQueryKey() })
        return
      }
      if (error instanceof ApiError) {
        setFeedback({ status: 'danger', message: error.response.message || '下线设备失败，请稍后重试' })
        return
      }
      setFeedback({ status: 'danger', message: '网络异常，下线设备失败' })
    } finally {
      setRevokingSessionId(null)
    }
  }

  const handleConfirmRevokeOthers = async () => {
    setFeedback(null)
    try {
      const response = await revokeOthersMutation.mutateAsync()
      setRevokeOthersConfirmOpen(false)
      setFeedback({
        status: 'success',
        message: `已下线其他 ${formatNumber(response.data.revoked_count)} 台登录设备`,
      })
      await queryClient.invalidateQueries({ queryKey: getListMySessionsQueryKey() })
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      setRevokeOthersConfirmOpen(false)
      if (error instanceof ApiError) {
        setFeedback({ status: 'danger', message: error.response.message || '下线其他设备失败，请稍后重试' })
        return
      }
      setFeedback({ status: 'danger', message: '网络异常，下线其他设备失败' })
    }
  }

  const sessionColumns = useMemo<readonly ProTableColumn<MySessionItem>[]>(
    () => [
      {
        id: 'device',
        header: '设备',
        isRowHeader: true,
        cellClassName: 'whitespace-nowrap',
        cell: (row) => (
          <div className="inline-flex flex-nowrap items-center gap-2 whitespace-nowrap">
            <Laptop className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
            <span className="font-medium text-foreground" title={row.user_agent ?? undefined}>
              {parseUserAgentSummary(row.user_agent)}
            </span>
            {row.is_current ? <ProChip tone="accent">当前设备</ProChip> : null}
          </div>
        ),
      },
      {
        id: 'client_ip',
        header: '来源 IP',
        cellClassName: 'font-mono whitespace-nowrap text-muted tabular-nums',
        cell: (row) => row.client_ip ?? EMPTY_DISPLAY,
      },
      {
        id: 'workspace',
        header: '所在工作区',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => (
          <ProChip tone={row.session_type === SessionType.platform ? 'accent' : 'default'}>
            {formatWorkspaceLabel(row)}
          </ProChip>
        ),
      },
      {
        id: 'created_at',
        header: '登录时间',
        cellClassName: 'whitespace-nowrap text-muted tabular-nums',
        cell: (row) => formatDateTime(row.created_at),
      },
      {
        id: 'last_refreshed_at',
        header: '最近活动',
        cellClassName: 'whitespace-nowrap text-muted tabular-nums',
        cell: (row) => formatDateTime(row.last_refreshed_at),
      },
      {
        id: 'idle_expires_at',
        header: '空闲到期',
        cellClassName: 'whitespace-nowrap text-muted tabular-nums',
        cell: (row) => formatDateTime(row.idle_expires_at),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (row) => {
          if (row.is_current) {
            return <span className="text-xs whitespace-nowrap text-muted">请使用退出登录</span>
          }
          return (
            <ProRowActions
              items={[
                {
                  key: 'revoke',
                  label: revokingSessionId === row.session_id ? '下线中…' : '下线',
                  tone: 'danger',
                  disabled: revokingSessionId !== null || revokeOthersMutation.isPending,
                  onPress: () => {
                    void handleRevokeSingle(row)
                  },
                },
              ]}
            />
          )
        },
      },
    ],
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [revokingSessionId, revokeOthersMutation.isPending],
  )

  return (
    <div className="flex flex-col gap-3">
      <Card className="rounded-lg border border-separator bg-surface p-0">
        <Card.Content className="flex flex-row flex-wrap items-center justify-between gap-3 px-4 py-3.5">
          <div className="flex items-center gap-3">
            <span
              aria-hidden="true"
              className="flex size-9 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
            >
              <User className="size-4" />
            </span>
            <div className="flex flex-col gap-0.5">
              <h1 className="text-base font-semibold text-foreground">个人中心</h1>
              <p className="text-xs text-muted">查看与维护本人账号资料、密码安全及全部活跃登录设备</p>
            </div>
          </div>
        </Card.Content>
      </Card>

      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'} data-testid="profile-feedback">
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭个人中心提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      {profileQuery.isPending ? (
        <Card className="flex items-center justify-center gap-2 rounded-lg border border-separator bg-surface py-12">
          <Spinner size="sm" />
          <span className="text-sm text-muted">正在加载个人资料…</span>
        </Card>
      ) : profileQuery.isError || profile === null ? (
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>加载个人资料失败</Alert.Title>
            <Alert.Description>请刷新页面后重试。</Alert.Description>
          </Alert.Content>
        </Alert>
      ) : (
        <>
          <Card data-testid="profile-account-card" className="rounded-lg border border-separator bg-surface p-0">
            <Card.Header className="flex flex-row flex-wrap items-center justify-between gap-2 border-b border-separator px-4 py-3">
              <div className="flex items-center gap-2">
                <ShieldCheck className="size-4 text-accent" aria-hidden="true" />
                <Card.Title className="text-sm font-semibold text-foreground">账号信息</Card.Title>
              </div>
              {isSupportSession ? (
                <ProChip tone="default">排障只读</ProChip>
              ) : (
                <Button
                  size="sm"
                  variant="outline"
                  onPress={() => {
                    setFeedback(null)
                    setEditDrawerOpen(true)
                  }}
                >
                  <Pencil className="size-3.5" aria-hidden="true" />
                  编辑资料
                </Button>
              )}
            </Card.Header>
            <Card.Content className="p-4">
              <dl className="grid grid-cols-1 gap-x-6 gap-y-3 text-sm @lg:grid-cols-2 @4xl:grid-cols-3">
                <div className="flex flex-col gap-0.5">
                  <dt className="text-xs text-muted">登录账号</dt>
                  <dd className="font-mono font-medium text-foreground">{profile.account.username}</dd>
                </div>
                <div className="flex flex-col gap-0.5">
                  <dt className="text-xs text-muted">姓名</dt>
                  <dd className="font-medium text-foreground">{profile.account.display_name}</dd>
                </div>
                <div className="flex flex-col gap-0.5">
                  <dt className="text-xs text-muted">登录邮箱</dt>
                  <dd className="font-medium text-foreground">{profile.account.email}</dd>
                </div>
                <div className="flex flex-col gap-0.5">
                  <dt className="text-xs text-muted">最后登录时间</dt>
                  <dd className="text-foreground tabular-nums">{formatDateTime(profile.account.last_login_at)}</dd>
                </div>
                <div className="flex flex-col gap-0.5">
                  <dt className="text-xs text-muted">密码最近修改时间</dt>
                  <dd className="text-foreground tabular-nums">
                    {formatDateTime(profile.account.password_changed_at)}
                  </dd>
                </div>
                <div className="flex flex-col gap-0.5">
                  <dt className="text-xs text-muted">账号创建时间</dt>
                  <dd className="text-foreground tabular-nums">{formatDateTime(profile.account.created_at)}</dd>
                </div>
              </dl>
            </Card.Content>
          </Card>

          {profile.employee !== null && profile.employee !== undefined ? (
            <Card data-testid="profile-employee-card" className="rounded-lg border border-separator bg-surface p-0">
              <Card.Header className="flex flex-row flex-wrap items-center justify-between gap-2 border-b border-separator px-4 py-3">
                <div className="flex items-center gap-2">
                  <Building2 className="size-4 text-accent" aria-hidden="true" />
                  <Card.Title className="text-sm font-semibold text-foreground">员工资料</Card.Title>
                  <ProChip tone="default">只读</ProChip>
                </div>
                <span className="text-xs text-muted">由租户管理员维护，个人中心仅支持查阅</span>
              </Card.Header>
              <Card.Content className="p-4">
                <dl className="grid grid-cols-1 gap-x-6 gap-y-3 text-sm @lg:grid-cols-2 @4xl:grid-cols-3">
                  <div className="flex flex-col gap-0.5">
                    <dt className="text-xs text-muted">工号</dt>
                    <dd className="font-mono font-medium text-foreground">{profile.employee.employee_no}</dd>
                  </div>
                  <div className="flex flex-col gap-0.5">
                    <dt className="text-xs text-muted">员工姓名</dt>
                    <dd className="font-medium text-foreground">{profile.employee.display_name}</dd>
                  </div>
                  <div className="flex flex-col gap-0.5">
                    <dt className="text-xs text-muted">主部门</dt>
                    <dd className="text-foreground">{profile.employee.primary_department?.name ?? EMPTY_DISPLAY}</dd>
                  </div>
                  <div className="flex flex-col gap-0.5">
                    <dt className="text-xs text-muted">兼职部门</dt>
                    <dd className="flex flex-wrap gap-1.5">
                      {profile.employee.part_time_departments.length > 0 ? (
                        profile.employee.part_time_departments.map((dept) => (
                          <ProChip key={dept.department_id} tone="default">
                            {dept.name}
                          </ProChip>
                        ))
                      ) : (
                        <span className="text-muted">{EMPTY_DISPLAY}</span>
                      )}
                    </dd>
                  </div>
                  <div className="flex flex-col gap-0.5">
                    <dt className="text-xs text-muted">岗位</dt>
                    <dd className="text-foreground">{profile.employee.position ?? EMPTY_DISPLAY}</dd>
                  </div>
                  <div className="flex flex-col gap-0.5">
                    <dt className="text-xs text-muted">本人手机号</dt>
                    <dd className="font-mono text-foreground tabular-nums">
                      {profile.employee.phone ?? EMPTY_DISPLAY}
                    </dd>
                  </div>
                  <div className="flex flex-col gap-1 @lg:col-span-2 @4xl:col-span-3">
                    <dt className="text-xs text-muted">角色与生效部门域</dt>
                    <dd className="flex flex-wrap gap-1.5">
                      {profile.employee.role_assignments.length > 0 ? (
                        profile.employee.role_assignments.map((assign) => (
                          <ProChip key={`${assign.role_id}:${assign.department_id}`} tone="accent">
                            {assign.role_name} · {assign.department_name}
                          </ProChip>
                        ))
                      ) : (
                        <span className="text-muted">{EMPTY_DISPLAY}</span>
                      )}
                    </dd>
                  </div>
                </dl>
              </Card.Content>
            </Card>
          ) : null}

          <Card data-testid="profile-security-card" className="rounded-lg border border-separator bg-surface p-0">
            <Card.Header className="flex flex-row flex-wrap items-center justify-between gap-2 border-b border-separator px-4 py-3">
              <div className="flex items-center gap-2">
                <KeyRound className="size-4 text-accent" aria-hidden="true" />
                <Card.Title className="text-sm font-semibold text-foreground">安全设置</Card.Title>
              </div>
              <Button
                size="sm"
                variant="primary"
                onPress={() => {
                  setFeedback(null)
                  setPasswordDialogOpen(true)
                }}
              >
                <KeyRound className="size-3.5" aria-hidden="true" />
                修改密码
              </Button>
            </Card.Header>
            <Card.Content className="px-4 py-3 text-xs text-muted">
              建议定期更新登录密码；修改密码后系统将自动撤销其他设备上的全部会话，当前页面保持在线。
            </Card.Content>
          </Card>

          <NotificationPreferencesCard sessionManager={sessionManager} />

          <ProTable
            title="登录设备"
            description="展示本账号当前全部活跃会话；如发现异常设备请立即下线"
            ariaLabel="登录设备列表"
            minTableWidthClassName="min-w-[820px]"
            columns={sessionColumns}
            data={sessionItems}
            getRowId={(row) => row.session_id}
            total={sessionTotal}
            totalLabel={(count) => `共 ${formatNumber(count)} 台活跃设备`}
            isLoading={sessionsQuery.isPending}
            loadingText="正在加载活跃登录设备…"
            isFetching={sessionsQuery.isFetching}
            errorMessage={sessionsQuery.isError ? '加载登录设备列表失败，请重试' : null}
            onRefresh={() => {
              void sessionsQuery.refetch()
            }}
            primaryActions={
              <Button
                size="sm"
                variant="danger"
                isDisabled={!hasOtherSessions || revokeOthersMutation.isPending}
                onPress={() => {
                  setFeedback(null)
                  setRevokeOthersConfirmOpen(true)
                }}
              >
                <LogOut className="size-3.5" aria-hidden="true" />
                下线其他全部设备
              </Button>
            }
            pagination={{
              page: sessionsPage,
              pageSize: sessionsPageSize,
              total: sessionTotal,
              pageSizeOptions: SESSIONS_PAGE_SIZE_OPTIONS,
              onChange: (next) => {
                setSessionsPage(next.page)
                setSessionsPageSize(next.page_size)
              },
            }}
            emptyState={<p className="text-sm text-muted">暂无活跃登录设备</p>}
          />

          <EditProfileDrawer
            key={editDrawerOpen ? `edit-profile:${profile.account.display_name}:${profile.account.email}` : 'closed'}
            isOpen={editDrawerOpen}
            account={profile.account}
            sessionManager={sessionManager}
            onClose={() => {
              setEditDrawerOpen(false)
            }}
            onSaved={() => {
              setEditDrawerOpen(false)
              setFeedback({ status: 'success', message: '账号资料已更新' })
              void refreshProfileAndSessions()
              void sessionManager.syncCurrentSession().catch(() => undefined)
            }}
          />

          <ChangePasswordDialog
            key={passwordDialogOpen ? 'change-password-open' : 'change-password-closed'}
            isOpen={passwordDialogOpen}
            sessionManager={sessionManager}
            onClose={() => {
              setPasswordDialogOpen(false)
            }}
            onPasswordChanged={(notice) => {
              consumePendingProfileNotice(sessionManager)
              setPasswordDialogOpen(false)
              setFeedback({ status: 'success', message: notice })
              void refreshProfileAndSessions()
            }}
          />

          <AlertDialog.Backdrop
            isOpen={revokeOthersConfirmOpen}
            isDismissable={!revokeOthersMutation.isPending}
            isKeyboardDismissDisabled={revokeOthersMutation.isPending}
            onOpenChange={(open) => {
              if (!open && !revokeOthersMutation.isPending) {
                setRevokeOthersConfirmOpen(false)
              }
            }}
          >
            <AlertDialog.Container placement="center">
              <AlertDialog.Dialog className="w-full max-w-[480px]">
                <AlertDialog.Header>
                  <AlertDialog.Icon status="warning" />
                  <AlertDialog.Heading>确认下线其他全部设备</AlertDialog.Heading>
                </AlertDialog.Header>
                <AlertDialog.Body>
                  <p className="text-sm leading-6 text-foreground">
                    确定要下线除当前设备外的全部活跃会话吗？其他浏览器或设备在下一次操作时将立即退出并返回登录页。
                  </p>
                </AlertDialog.Body>
                <AlertDialog.Footer>
                  <Button
                    variant="outline"
                    isDisabled={revokeOthersMutation.isPending}
                    onPress={() => {
                      setRevokeOthersConfirmOpen(false)
                    }}
                  >
                    取消
                  </Button>
                  <Button
                    variant="danger"
                    isPending={revokeOthersMutation.isPending}
                    onPress={() => {
                      void handleConfirmRevokeOthers()
                    }}
                  >
                    确认下线全部
                  </Button>
                </AlertDialog.Footer>
              </AlertDialog.Dialog>
            </AlertDialog.Container>
          </AlertDialog.Backdrop>
        </>
      )}
    </div>
  )
}
