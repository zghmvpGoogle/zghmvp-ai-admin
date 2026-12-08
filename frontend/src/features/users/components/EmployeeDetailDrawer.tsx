import { Alert, Button, Modal, Spinner, Tabs } from '@heroui/react'
import { ShieldCheck, UserCheck } from 'lucide-react'
import { useEffect, useState } from 'react'
import { useStore } from 'zustand'

import { ErrorCode, TenantMembershipStatus } from '@/api/generated/model'
import { hasPermission } from '@/components/common/Can'
import { ProChip, ProStatusDot } from '@/components/common/ProChip'
import { AiSummary } from '@/features/ai/components/AiSummary'
import { EffectivePermissionsDrawer } from '@/features/grants/components/EffectivePermissionsDrawer'
import { EmployeeGrantRulesTab } from '@/features/grants/components/EmployeeGrantRulesTab'
import { GRANT_PERMISSIONS } from '@/features/grants/constants'
import {
  EmployeeRoleAssignmentsSection,
  type AssignableDepartmentOption,
  type AssignableRoleOption,
} from '@/features/roles/components/EmployeeRoleAssignmentsSection'
import { EmployeePhoneValue } from '@/features/users/components/EmployeePhoneValue'
import { useEmployeeDetailQuery } from '@/features/users/hooks'
import { ApiError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatDateTime } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface EmployeeDetailDrawerProps {
  employeeId: string | null
  sessionManager?: SessionManager
  fallbackDepartments?: readonly AssignableDepartmentOption[]
  fallbackRoles?: readonly AssignableRoleOption[]
  onClose: () => void
  onNotFoundRefresh: () => void
  onAssignmentsChanged: (employeeId: string) => void
}

export function EmployeeDetailDrawer({
  employeeId,
  sessionManager = defaultSessionManager,
  fallbackDepartments = [],
  fallbackRoles = [],
  onClose,
  onNotFoundRefresh,
  onAssignmentsChanged,
}: EmployeeDetailDrawerProps) {
  const detailQuery = useEmployeeDetailQuery(employeeId, sessionManager, { enabled: employeeId !== null })
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canReadGrantRules = hasPermission(permissions, GRANT_PERMISSIONS.ruleRead)
  const canReadEffective = hasPermission(permissions, GRANT_PERMISSIONS.effectiveRead)

  const [activeTab, setActiveTab] = useState<'overview' | 'grants'>('overview')
  const [showEffectiveDrawer, setShowEffectiveDrawer] = useState(false)

  useEffect(() => {
    if (
      employeeId !== null &&
      detailQuery.isError &&
      detailQuery.error instanceof ApiError &&
      detailQuery.error.code === ErrorCode.NOT_FOUND
    ) {
      onNotFoundRefresh()
    }
  }, [detailQuery.error, detailQuery.isError, employeeId, onNotFoundRefresh])

  const detail = detailQuery.data?.status === 200 ? detailQuery.data.data : null

  return (
    <>
      <Modal.Backdrop
        isOpen={employeeId !== null}
        onOpenChange={(open) => {
          if (!open) {
            setActiveTab('overview')
            setShowEffectiveDrawer(false)
            onClose()
          }
        }}
      >
        <Modal.Container placement="center">
          <Modal.Dialog className="w-full max-w-[760px]">
            <Modal.CloseTrigger />
            <Modal.Header className="border-b border-separator pb-3">
              <Modal.Heading className="flex flex-wrap items-center justify-between gap-2 pe-9 text-base font-semibold text-foreground">
                <span className="flex items-center gap-2 whitespace-nowrap">
                  <UserCheck className="size-4 shrink-0 text-accent" aria-hidden="true" />
                  员工详情
                </span>
                {detail ? (
                  <div className="flex flex-wrap items-center gap-1.5">
                    <AiSummary
                      pageKey="users.employee"
                      target={{ record_id: detail.employee_id }}
                      requiredPermission="user:employee:read"
                      label="AI 摘要"
                      sessionManager={sessionManager}
                    />
                    {canReadEffective ? (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        className="shrink-0 whitespace-nowrap"
                        onPress={() => {
                          setShowEffectiveDrawer(true)
                        }}
                      >
                        <ShieldCheck className="size-3.5" aria-hidden="true" />
                        有效权限
                      </Button>
                    ) : null}
                  </div>
                ) : null}
              </Modal.Heading>
            </Modal.Header>

            <Modal.Body className="py-3">
              {detailQuery.isPending ? (
                <div className="flex min-h-56 flex-col items-center justify-center gap-3">
                  <Spinner size="md" />
                  <p className="text-sm text-muted">正在加载员工详情…</p>
                </div>
              ) : detailQuery.isError || !detail ? (
                <Alert status="danger" role="alert">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>无法加载员工详情</Alert.Title>
                    <Alert.Description>该员工可能已不在您的可见数据范围内，请刷新列表后重试。</Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : (
                <div className="flex flex-col gap-4">
                  {canReadGrantRules ? (
                    <Tabs
                      selectedKey={activeTab}
                      onSelectionChange={(key) => {
                        setActiveTab(String(key) === 'grants' ? 'grants' : 'overview')
                      }}
                    >
                      <Tabs.ListContainer>
                        <Tabs.List aria-label="员工详情页签">
                          <Tabs.Tab id="overview">
                            基础资料与角色
                            <Tabs.Indicator />
                          </Tabs.Tab>
                          <Tabs.Tab id="grants">
                            授权
                            <Tabs.Indicator />
                          </Tabs.Tab>
                        </Tabs.List>
                      </Tabs.ListContainer>
                    </Tabs>
                  ) : null}

                  {activeTab === 'grants' && canReadGrantRules ? (
                    <EmployeeGrantRulesTab
                      employeeId={detail.employee_id}
                      sessionManager={sessionManager}
                      onChanged={() => {
                        onAssignmentsChanged(detail.employee_id)
                      }}
                    />
                  ) : (
                    <div className="flex flex-col gap-5">
                      <section aria-label="员工基础资料" className="flex flex-col gap-3">
                        <h3 className="text-sm font-semibold text-foreground">基础资料</h3>
                        <div className="grid grid-cols-1 gap-3 rounded-md border border-separator bg-surface-secondary p-3.5 sm:grid-cols-2">
                          <div>
                            <span className="text-xs text-muted">姓名</span>
                            <p className="mt-0.5 text-sm font-semibold text-foreground">{detail.display_name}</p>
                          </div>
                          <div>
                            <span className="text-xs text-muted">工号</span>
                            <p className="mt-0.5 font-mono text-sm font-medium text-foreground">{detail.employee_no}</p>
                          </div>
                          <div>
                            <span className="text-xs text-muted">登录账号</span>
                            <p className="mt-0.5 font-mono text-sm text-foreground">{detail.username}</p>
                          </div>
                          <div>
                            <span className="text-xs text-muted">邮箱</span>
                            <p className="mt-0.5 text-sm text-foreground">{detail.email}</p>
                          </div>
                          <div>
                            <span className="text-xs text-muted">手机号</span>
                            <div className="mt-0.5 text-sm">
                              <EmployeePhoneValue phone={detail.phone} phoneLevel={detail.phone_level} />
                            </div>
                          </div>
                          <div>
                            <span className="text-xs text-muted">岗位</span>
                            <p className="mt-0.5 text-sm text-foreground">{detail.position ?? EMPTY_DISPLAY}</p>
                          </div>
                          <div>
                            <span className="text-xs text-muted">成员状态</span>
                            <div className="mt-1">
                              <ProStatusDot
                                tone={detail.member_status === TenantMembershipStatus.active ? 'success' : 'danger'}
                                label={detail.member_status === TenantMembershipStatus.active ? '正常' : '已停用'}
                              />
                            </div>
                          </div>
                          <div>
                            <span className="text-xs text-muted">最后登录时间</span>
                            <p className="mt-0.5 text-xs text-muted tabular-nums">
                              {formatDateTime(detail.last_login_at, { emptyText: '从未登录' })}
                            </p>
                          </div>
                        </div>
                      </section>

                      <section aria-label="部门归属" className="flex flex-col gap-2.5">
                        <h3 className="text-sm font-semibold text-foreground">部门归属</h3>
                        <div className="flex flex-col gap-2.5 rounded-md border border-separator bg-surface-secondary p-3.5">
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-xs text-muted">主部门</span>
                            <span className="text-xs font-semibold text-foreground">
                              {detail.primary_department.name}
                            </span>
                          </div>
                          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-separator pt-2.5">
                            <span className="text-xs text-muted">兼职部门</span>
                            {detail.part_time_departments.length > 0 ? (
                              <div className="flex flex-wrap gap-1.5">
                                {detail.part_time_departments.map((dept) => (
                                  <ProChip key={dept.department_id}>{dept.name}</ProChip>
                                ))}
                              </div>
                            ) : (
                              <span className="text-xs text-muted">{EMPTY_DISPLAY}</span>
                            )}
                          </div>
                        </div>
                      </section>

                      <EmployeeRoleAssignmentsSection
                        employeeId={detail.employee_id}
                        employeeDisplayName={detail.display_name}
                        assignments={detail.role_assignments}
                        sessionManager={sessionManager}
                        fallbackDepartments={fallbackDepartments}
                        fallbackRoles={fallbackRoles}
                        onChanged={() => {
                          onAssignmentsChanged(detail.employee_id)
                        }}
                      />
                    </div>
                  )}
                </div>
              )}
            </Modal.Body>

            <Modal.Footer className="flex justify-end border-t border-separator pt-3">
              <Button type="button" size="sm" variant="outline" onPress={onClose}>
                关闭
              </Button>
            </Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>

      <EffectivePermissionsDrawer
        key={showEffectiveDrawer && detail ? `eff:${detail.employee_id}` : 'eff-closed'}
        employeeId={showEffectiveDrawer && detail ? detail.employee_id : null}
        sessionManager={sessionManager}
        onClose={() => {
          setShowEffectiveDrawer(false)
        }}
      />
    </>
  )
}
