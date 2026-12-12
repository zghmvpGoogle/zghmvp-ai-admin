import { Alert, Button, CloseButton } from '@heroui/react'
import { Plus, Shield, Trash2 } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import { ErrorCode, TenantApprovalActionInput, type EmployeeRoleAssignmentItem } from '@/api/generated/model'
import { Can, hasPermission } from '@/components/common/Can'
import { ProChip } from '@/components/common/ProChip'
import { INCOMPLETE_DATETIME_ERROR, ProDateTimePicker } from '@/components/common/ProDateTimePicker'
import { ProSelect } from '@/components/common/ProSelect'
import { CreateApprovalModal, type CreateApprovalTarget } from '@/features/approvals/components/CreateApprovalModal'
import { flattenDepartmentTree } from '@/features/org/utils/department-tree'
import { ROLE_PERMISSIONS } from '@/features/roles/constants'
import {
  useAssignableRolesQuery,
  useCreateRoleAssignment,
  useDeleteRoleAssignment,
  useRolesDepartmentTreeQuery,
} from '@/features/roles/hooks'
import { resolveRoleAssignmentError } from '@/features/roles/utils/role-helpers'
import { ApiError } from '@/lib/api-client'
import { formatDateTime, formatRemainingDuration, parseShanghaiDateTimeLocalToIso } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AssignableDepartmentOption {
  department_id: string
  name: string
  depth?: number
  selectable?: boolean
}

export interface AssignableRoleOption {
  role_id: string
  name: string
  code?: string
}

export interface EmployeeRoleAssignmentsSectionProps {
  employeeId: string
  employeeDisplayName?: string
  assignments: readonly EmployeeRoleAssignmentItem[]
  sessionManager?: SessionManager
  fallbackDepartments?: readonly AssignableDepartmentOption[]
  fallbackRoles?: readonly AssignableRoleOption[]
  onChanged?: () => void
}

export function EmployeeRoleAssignmentsSection({
  employeeId,
  employeeDisplayName,
  assignments,
  sessionManager = defaultSessionManager,
  fallbackDepartments = [],
  fallbackRoles = [],
  onChanged,
}: EmployeeRoleAssignmentsSectionProps) {
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canManage = hasPermission(permissions, ROLE_PERMISSIONS.assignmentUpdate)

  const deptTreeQuery = useRolesDepartmentTreeQuery(sessionManager, { enabled: canManage })
  const rolesQuery = useAssignableRolesQuery(sessionManager, { enabled: canManage })

  const createAssignmentMutation = useCreateRoleAssignment()
  const deleteAssignmentMutation = useDeleteRoleAssignment()

  const [selectedDepartmentId, setSelectedDepartmentId] = useState('')
  const [selectedRoleId, setSelectedRoleId] = useState('')
  const [expiresAtLocal, setExpiresAtLocal] = useState('')
  const [expiresAtIncomplete, setExpiresAtIncomplete] = useState(false)
  const [expiresAtError, setExpiresAtError] = useState<string | null>(null)
  const [pendingApprovalPayload, setPendingApprovalPayload] = useState<CreateApprovalTarget | null>(null)
  const [approvalTarget, setApprovalTarget] = useState<CreateApprovalTarget | null>(null)
  const [revokingId, setRevokingId] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const departmentOptions = useMemo<readonly AssignableDepartmentOption[]>(() => {
    const root = deptTreeQuery.data?.status === 200 ? deptTreeQuery.data.data.root : null
    if (root) {
      return flattenDepartmentTree(root).map((entry) => ({
        department_id: entry.node.department_id,
        name: entry.node.name,
        depth: entry.depth,
        selectable: true,
      }))
    }
    return fallbackDepartments
  }, [deptTreeQuery.data, fallbackDepartments])

  const roleOptions = useMemo<readonly AssignableRoleOption[]>(() => {
    const loaded = rolesQuery.data?.status === 200 ? rolesQuery.data.data.items : null
    if (loaded && loaded.length > 0) {
      return loaded.map((item) => ({
        role_id: item.role_id,
        code: item.code,
        name: item.name,
      }))
    }
    return fallbackRoles
  }, [fallbackRoles, rolesQuery.data])

  const isMutating = createAssignmentMutation.isPending || deleteAssignmentMutation.isPending

  const handleAddAssignment = async () => {
    if (!selectedDepartmentId || !selectedRoleId) {
      setFeedback({ status: 'danger', message: '请先选择生效部门域与角色' })
      return
    }
    if (expiresAtIncomplete) {
      setExpiresAtError(INCOMPLETE_DATETIME_ERROR)
      setFeedback({ status: 'danger', message: INCOMPLETE_DATETIME_ERROR })
      return
    }
    let expiresAtIso: string | null = null
    if (expiresAtLocal.trim()) {
      expiresAtIso = parseShanghaiDateTimeLocalToIso(expiresAtLocal)
      if (expiresAtIso === null) {
        setExpiresAtError('到期时间格式无效')
        setFeedback({ status: 'danger', message: '到期时间格式无效' })
        return
      }
    }
    setExpiresAtError(null)
    setFeedback(null)
    setPendingApprovalPayload(null)

    try {
      const res = await createAssignmentMutation.mutateAsync({
        data: {
          employee_id: employeeId,
          department_id: selectedDepartmentId,
          role_id: selectedRoleId,
          ...(expiresAtIso ? { expires_at: expiresAtIso } : {}),
        },
      })
      if (res.status === 201) {
        setSelectedRoleId('')
        setExpiresAtLocal('')
        setExpiresAtIncomplete(false)
        setExpiresAtError(null)
        setFeedback({
          status: 'success',
          message: `已为员工授予「${res.data.role.name}」（生效域：${res.data.department.name}）`,
        })
        onChanged?.()
      }
    } catch (error) {
      if (error instanceof ApiError && error.code === ErrorCode.APPROVAL_REQUIRED) {
        setFeedback({ status: 'danger', message: '授予租户管理员需走高危审批' })
        setPendingApprovalPayload({
          surface: 'tenant',
          action: TenantApprovalActionInput.grant_tenant_admin,
          employeeId: typeof error.detail?.employee_id === 'string' ? error.detail.employee_id : employeeId,
          targetLabel: employeeDisplayName ?? employeeId,
        })
        return
      }
      const msg = resolveRoleAssignmentError(error)
      if (msg !== null) {
        setFeedback({ status: 'danger', message: msg })
      }
    }
  }

  const handleRevokeAssignment = async (assignment: EmployeeRoleAssignmentItem) => {
    setFeedback(null)
    setRevokingId(assignment.assignment_id)

    try {
      const res = await deleteAssignmentMutation.mutateAsync({
        assignmentId: assignment.assignment_id,
      })
      if (res.status === 204) {
        setFeedback({
          status: 'success',
          message: `已撤销角色「${assignment.role.name}」（原生效域：${assignment.department.name}）`,
        })
        onChanged?.()
      }
    } catch (error) {
      const msg = resolveRoleAssignmentError(error)
      if (msg !== null) {
        setFeedback({ status: 'danger', message: msg })
      }
    } finally {
      setRevokingId(null)
    }
  }

  return (
    <section aria-label="角色分配" className="flex flex-col gap-3">
      <div className="flex items-center justify-between gap-2">
        <h3 className="flex items-center gap-1.5 text-sm font-semibold text-foreground">
          <Shield className="size-4 text-accent" aria-hidden="true" />
          角色分配与生效部门域
        </h3>
        <span className="text-xs text-muted tabular-nums">共 {String(assignments.length)} 条分配</span>
      </div>

      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>{feedback.message}</Alert.Description>
            </Alert.Content>
            {pendingApprovalPayload !== null ? (
              <Button
                type="button"
                size="sm"
                variant="outline"
                data-testid="open-grant-tenant-admin-approval-btn"
                onPress={() => {
                  setApprovalTarget(pendingApprovalPayload)
                }}
              >
                发起审批单
              </Button>
            ) : null}
            <CloseButton
              aria-label="关闭角色分配提示"
              onPress={() => {
                setFeedback(null)
                setPendingApprovalPayload(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      {assignments.length === 0 ? (
        <div className="rounded-md border border-separator bg-surface-secondary px-3 py-4 text-center text-xs text-muted">
          该员工当前暂无已分配的角色记录
        </div>
      ) : (
        <div className="flex flex-col divide-y divide-separator rounded-md border border-separator bg-surface">
          {assignments.map((item) => (
            <div
              key={item.assignment_id}
              data-testid={`role-assignment-row-${item.assignment_id}`}
              className="flex flex-wrap items-center justify-between gap-2 px-3 py-2.5"
            >
              <div className="flex min-w-0 flex-wrap items-center gap-2">
                <span className="text-xs font-semibold text-foreground">{item.role.name}</span>
                <ProChip tone="accent">{`部门域：${item.department.name}`}</ProChip>
                {item.expires_at ? (
                  <ProChip tone={item.expired ? 'danger' : 'warning'}>
                    {item.expired
                      ? `已到期（${formatDateTime(item.expires_at)}）`
                      : `临时 · ${formatDateTime(item.expires_at)}（${formatRemainingDuration(item.expires_at)}）`}
                  </ProChip>
                ) : null}
                {item.approval_id ? <ProChip tone="success">经高危审批</ProChip> : null}
              </div>

              <Can permission={ROLE_PERMISSIONS.assignmentUpdate}>
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  isDisabled={isMutating}
                  isPending={revokingId === item.assignment_id}
                  className="px-2 text-xs text-danger"
                  aria-label={`撤销 ${item.role.name}（${item.department.name}）`}
                  onPress={() => {
                    void handleRevokeAssignment(item)
                  }}
                >
                  <Trash2 className="size-3.5" aria-hidden="true" />
                  撤销
                </Button>
              </Can>
            </div>
          ))}
        </div>
      )}

      <Can permission={ROLE_PERMISSIONS.assignmentUpdate}>
        <div className="flex flex-col gap-2.5 rounded-md border border-separator bg-surface-secondary p-3">
          <span className="text-xs font-medium text-foreground">新增角色分配</span>
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <div className="flex flex-col gap-1">
              <label htmlFor="assign-department-select" className="text-[11px] text-muted">
                生效部门域
              </label>
              <ProSelect
                id="assign-department-select"
                aria-label="选择生效部门域"
                placeholder="请选择部门域"
                value={selectedDepartmentId}
                disabled={isMutating}
                onChange={(nextValue) => {
                  setSelectedDepartmentId(nextValue)
                }}
                options={departmentOptions.map((dept) => {
                  const prefix = dept.depth && dept.depth > 0 ? `${'　'.repeat(dept.depth)}└ ` : ''
                  return {
                    value: dept.department_id,
                    label: `${prefix}${dept.name}`,
                    disabled: dept.selectable === false,
                  }
                })}
              />
            </div>

            <div className="flex flex-col gap-1">
              <label htmlFor="assign-role-select" className="text-[11px] text-muted">
                授予角色
              </label>
              <ProSelect
                id="assign-role-select"
                aria-label="选择授予角色"
                placeholder="请选择角色"
                value={selectedRoleId}
                disabled={isMutating}
                onChange={(nextValue) => {
                  setSelectedRoleId(nextValue)
                }}
                options={roleOptions.map((role) => ({
                  value: role.role_id,
                  label: role.code ? `${role.name}（${role.code}）` : role.name,
                }))}
              />
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <label htmlFor="assign-role-expires" className="text-[11px] whitespace-nowrap text-muted">
                可选到期时间
              </label>
              <ProDateTimePicker
                id="assign-role-expires"
                aria-label="可选到期时间"
                value={expiresAtLocal}
                disabled={isMutating}
                isInvalid={Boolean(expiresAtError)}
                error={expiresAtError}
                onChange={(nextValue) => {
                  setExpiresAtLocal(nextValue)
                  setExpiresAtIncomplete(false)
                  setExpiresAtError(null)
                  setFeedback((prev) => (prev?.message === INCOMPLETE_DATETIME_ERROR ? null : prev))
                }}
                onIncompleteChange={(incomplete) => {
                  setExpiresAtIncomplete(incomplete)
                  if (!incomplete) {
                    setExpiresAtError(null)
                    setFeedback((prev) => (prev?.message === INCOMPLETE_DATETIME_ERROR ? null : prev))
                  }
                }}
                fullWidth={false}
                className="w-56"
              />
            </div>
            <Button
              type="button"
              size="sm"
              variant="primary"
              isDisabled={isMutating || !selectedDepartmentId || !selectedRoleId}
              isPending={createAssignmentMutation.isPending}
              onPress={() => {
                void handleAddAssignment()
              }}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              添加分配
            </Button>
          </div>
        </div>
      </Can>

      <CreateApprovalModal
        key={approvalTarget ? `grant-admin:${employeeId}` : 'grant-admin-closed'}
        target={approvalTarget}
        onClose={() => {
          setApprovalTarget(null)
        }}
        onCreated={(created) => {
          setPendingApprovalPayload(null)
          setFeedback({
            status: 'success',
            message: `已发起授予租户管理员高危审批单（${created.approval_id}）`,
          })
        }}
      />
    </section>
  )
}
