import { Alert, Button, CloseButton, Modal, Spinner } from '@heroui/react'
import { Plus, Shield, Trash2, UserPlus, UsersRound } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import type { GroupRoleAssignmentItem } from '@/api/generated/model'
import { Can, hasPermission } from '@/components/common/Can'
import { ProChip } from '@/components/common/ProChip'
import { INCOMPLETE_DATETIME_ERROR, ProDateTimePicker } from '@/components/common/ProDateTimePicker'
import { ProSelect } from '@/components/common/ProSelect'
import { GROUP_PERMISSIONS } from '@/features/groups/constants'
import {
  useAddUserGroupMembers,
  useCreateGroupRoleAssignment,
  useDeleteGroupRoleAssignment,
  useGroupAssignableRolesQuery,
  useGroupDepartmentTreeQuery,
  useGroupSelectableEmployeesQuery,
  useRemoveUserGroupMember,
  useUserGroupDetailQuery,
} from '@/features/groups/hooks'
import { resolveGroupError } from '@/features/groups/utils/group-helpers'
import { flattenDepartmentTree } from '@/features/org/utils/department-tree'
import {
  EMPTY_DISPLAY,
  formatDateTime,
  formatNumber,
  formatRemainingDuration,
  parseShanghaiDateTimeLocalToIso,
} from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface GroupDetailModalProps {
  groupId: string | null
  sessionManager?: SessionManager
  onClose: () => void
  onChanged: () => void
}

export function GroupDetailModal({
  groupId,
  sessionManager = defaultSessionManager,
  onClose,
  onChanged,
}: GroupDetailModalProps) {
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canUpdateGroup = hasPermission(permissions, GROUP_PERMISSIONS.update)
  const canAssignRole = hasPermission(permissions, GROUP_PERMISSIONS.assignmentUpdate)

  const detailQuery = useUserGroupDetailQuery(groupId, sessionManager, { enabled: groupId !== null })
  const employeesQuery = useGroupSelectableEmployeesQuery(sessionManager, {
    enabled: groupId !== null && canUpdateGroup,
  })
  const rolesQuery = useGroupAssignableRolesQuery(sessionManager, { enabled: groupId !== null && canAssignRole })
  const deptTreeQuery = useGroupDepartmentTreeQuery(sessionManager, { enabled: groupId !== null && canAssignRole })

  const addMembersMutation = useAddUserGroupMembers()
  const removeMemberMutation = useRemoveUserGroupMember()
  const createAssignMutation = useCreateGroupRoleAssignment()
  const deleteAssignMutation = useDeleteGroupRoleAssignment()

  const [selectedEmployeeId, setSelectedEmployeeId] = useState('')
  const [selectedRoleId, setSelectedRoleId] = useState('')
  const [selectedDepartmentId, setSelectedDepartmentId] = useState('')
  const [expiresAtLocal, setExpiresAtLocal] = useState('')
  const [expiresAtIncomplete, setExpiresAtIncomplete] = useState(false)
  const [expiresAtError, setExpiresAtError] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const detail = detailQuery.data?.status === 200 ? detailQuery.data.data : null

  const flatDepartments = useMemo(() => {
    const root = deptTreeQuery.data?.status === 200 ? deptTreeQuery.data.data.root : null
    return root ? flattenDepartmentTree(root) : []
  }, [deptTreeQuery.data])

  const departmentNameById = useMemo(() => {
    const map = new Map<string, string>()
    for (const entry of flatDepartments) {
      map.set(entry.node.department_id, entry.node.name)
    }
    return map
  }, [flatDepartments])

  const existingMemberIds = useMemo(() => new Set((detail?.members ?? []).map((m) => m.employee_id)), [detail?.members])
  const availableEmployees = useMemo(() => {
    const all = employeesQuery.data?.status === 200 ? employeesQuery.data.data.items : []
    return all.filter((emp) => !existingMemberIds.has(emp.employee_id))
  }, [employeesQuery.data, existingMemberIds])

  const assignableRoles = useMemo(() => {
    const all = rolesQuery.data?.status === 200 ? rolesQuery.data.data.items : []
    return all.filter((role) => role.code !== 'tenant_admin')
  }, [rolesQuery.data])

  const isMutating =
    addMembersMutation.isPending ||
    removeMemberMutation.isPending ||
    createAssignMutation.isPending ||
    deleteAssignMutation.isPending

  const handleAddMember = async () => {
    if (!groupId || !selectedEmployeeId) {
      return
    }
    setFeedback(null)
    try {
      const res = await addMembersMutation.mutateAsync({
        groupId,
        data: { employee_ids: [selectedEmployeeId] },
      })
      if (res.status === 200) {
        setSelectedEmployeeId('')
        setFeedback({ status: 'success', message: '已将员工加入用户组' })
        void detailQuery.refetch()
        onChanged()
      }
    } catch (error) {
      const resolved = resolveGroupError(error, { departmentNameById })
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
      }
    }
  }

  const handleRemoveMember = async (employeeId: string, displayName: string) => {
    if (!groupId) {
      return
    }
    setFeedback(null)
    try {
      const res = await removeMemberMutation.mutateAsync({ groupId, employeeId })
      if (res.status === 204) {
        setFeedback({ status: 'success', message: `已将「${displayName}」移出用户组` })
        void detailQuery.refetch()
        onChanged()
      }
    } catch (error) {
      const resolved = resolveGroupError(error, { departmentNameById })
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
      }
    }
  }

  const handleAddRoleAssignment = async () => {
    if (!groupId || !selectedRoleId || !selectedDepartmentId) {
      setFeedback({ status: 'danger', message: '请先选择授予角色与生效部门域' })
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
    try {
      const res = await createAssignMutation.mutateAsync({
        groupId,
        data: {
          role_id: selectedRoleId,
          department_id: selectedDepartmentId,
          expires_at: expiresAtIso,
        },
      })
      if (res.status === 201) {
        setSelectedRoleId('')
        setExpiresAtLocal('')
        setExpiresAtIncomplete(false)
        setExpiresAtError(null)
        setFeedback({
          status: 'success',
          message: `已为用户组授予角色「${res.data.role.name}」（生效域：${res.data.department.name}）`,
        })
        void detailQuery.refetch()
        onChanged()
      }
    } catch (error) {
      const resolved = resolveGroupError(error, { departmentNameById })
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
      }
    }
  }

  const handleDeleteRoleAssignment = async (item: GroupRoleAssignmentItem) => {
    if (!groupId) {
      return
    }
    setFeedback(null)
    try {
      const res = await deleteAssignMutation.mutateAsync({
        groupId,
        assignmentId: item.assignment_id,
      })
      if (res.status === 204) {
        setFeedback({
          status: 'success',
          message: `已移除组角色授权「${item.role.name}」（${item.department.name}）`,
        })
        void detailQuery.refetch()
        onChanged()
      }
    } catch (error) {
      const resolved = resolveGroupError(error, { departmentNameById })
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
      }
    }
  }

  return (
    <Modal.Backdrop
      isOpen={groupId !== null}
      onOpenChange={(open) => {
        if (!open && !isMutating) {
          setFeedback(null)
          setExpiresAtIncomplete(false)
          setExpiresAtError(null)
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[760px]">
          <Modal.CloseTrigger />
          <Modal.Header className="border-b border-separator pb-3">
            <Modal.Heading className="flex items-center gap-2 text-base font-semibold text-foreground">
              <UsersRound className="size-4 shrink-0 text-accent" aria-hidden="true" />
              用户组详情与授权
            </Modal.Heading>
          </Modal.Header>

          <Modal.Body className="py-3">
            {detailQuery.isPending ? (
              <div className="flex min-h-56 flex-col items-center justify-center gap-3">
                <Spinner size="md" />
                <p className="text-sm text-muted">正在加载用户组详情…</p>
              </div>
            ) : detailQuery.isError || !detail ? (
              <Alert status="danger" role="alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>无法加载用户组详情</Alert.Title>
                  <Alert.Description>该用户组可能已被删除，请刷新列表后重试。</Alert.Description>
                </Alert.Content>
              </Alert>
            ) : (
              <div className="flex flex-col gap-5">
                {feedback !== null ? (
                  <Alert status={feedback.status} role={feedback.status === 'danger' ? 'alert' : 'status'}>
                    <Alert.Indicator />
                    <Alert.Content>
                      <Alert.Description>{feedback.message}</Alert.Description>
                    </Alert.Content>
                    <CloseButton
                      aria-label="关闭用户组详情提示"
                      onPress={() => {
                        setFeedback(null)
                      }}
                    />
                  </Alert>
                ) : null}

                <section
                  aria-label="用户组基本信息"
                  className="rounded-md border border-separator bg-surface-secondary p-3.5"
                >
                  <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                    <div>
                      <span className="text-xs text-muted">组名称</span>
                      <p className="mt-0.5 text-sm font-semibold text-foreground">{detail.name}</p>
                    </div>
                    <div>
                      <span className="text-xs text-muted">组编码</span>
                      <p className="mt-0.5 font-mono text-sm text-foreground">{detail.code}</p>
                    </div>
                    <div className="sm:col-span-2">
                      <span className="text-xs text-muted">说明</span>
                      <p className="mt-0.5 text-xs text-foreground">{detail.description || EMPTY_DISPLAY}</p>
                    </div>
                  </div>
                </section>

                <section aria-label="用户组成员" className="flex flex-col gap-2.5">
                  <div className="flex items-center justify-between gap-2">
                    <h3 className="flex items-center gap-1.5 text-sm font-semibold text-foreground">
                      <UserPlus className="size-4 text-accent" aria-hidden="true" />
                      组成员（<span className="tabular-nums">{formatNumber(detail.member_count)}</span>）
                    </h3>
                    {detail.hidden_member_count > 0 ? (
                      <span className="text-xs text-muted tabular-nums">
                        另有 {formatNumber(detail.hidden_member_count)} 名成员不在您的可见部门范围内
                      </span>
                    ) : null}
                  </div>

                  {detail.members.length === 0 ? (
                    <div className="rounded-md border border-separator bg-surface-secondary px-3 py-4 text-center text-xs text-muted">
                      暂无可见成员
                    </div>
                  ) : (
                    <div className="flex flex-col divide-y divide-separator rounded-md border border-separator bg-surface">
                      {detail.members.map((member) => (
                        <div
                          key={member.employee_id}
                          className="flex items-center justify-between gap-2 px-3 py-2 text-xs"
                        >
                          <div className="flex items-center gap-2">
                            <span className="font-medium text-foreground">{member.display_name}</span>
                            <ProChip>{member.primary_department_name}</ProChip>
                          </div>
                          <Can permission={GROUP_PERMISSIONS.update}>
                            <Button
                              type="button"
                              size="sm"
                              variant="ghost"
                              className="px-2 text-xs text-danger"
                              isDisabled={isMutating}
                              onPress={() => {
                                void handleRemoveMember(member.employee_id, member.display_name)
                              }}
                            >
                              <Trash2 className="size-3.5" aria-hidden="true" />
                              移出
                            </Button>
                          </Can>
                        </div>
                      ))}
                    </div>
                  )}

                  <Can permission={GROUP_PERMISSIONS.update}>
                    <div className="flex flex-wrap items-center gap-2 rounded-md border border-separator bg-surface-secondary p-2.5">
                      <ProSelect
                        aria-label="选择要加入用户组的员工"
                        placeholder="请选择要加入的员工"
                        value={selectedEmployeeId}
                        disabled={isMutating}
                        onChange={(nextValue) => {
                          setSelectedEmployeeId(nextValue)
                        }}
                        className="min-w-[200px] flex-1"
                        options={availableEmployees.map((emp) => ({
                          value: emp.employee_id,
                          label: `${emp.display_name}（${emp.employee_no} · ${emp.primary_department.name}）`,
                        }))}
                      />
                      <Button
                        type="button"
                        size="sm"
                        variant="primary"
                        isDisabled={isMutating || !selectedEmployeeId}
                        isPending={addMembersMutation.isPending}
                        onPress={() => {
                          void handleAddMember()
                        }}
                      >
                        <Plus className="size-3.5" aria-hidden="true" />
                        加入成员
                      </Button>
                    </div>
                  </Can>
                </section>

                <section aria-label="组角色授权" className="flex flex-col gap-2.5">
                  <h3 className="flex items-center gap-1.5 text-sm font-semibold text-foreground">
                    <Shield className="size-4 text-accent" aria-hidden="true" />
                    组角色授权（<span className="tabular-nums">{formatNumber(detail.role_assignments.length)}</span>）
                  </h3>

                  {detail.role_assignments.length === 0 ? (
                    <div className="rounded-md border border-separator bg-surface-secondary px-3 py-4 text-center text-xs text-muted">
                      暂未对该用户组授予任何角色
                    </div>
                  ) : (
                    <div className="flex flex-col divide-y divide-separator rounded-md border border-separator bg-surface">
                      {detail.role_assignments.map((assign) => (
                        <div
                          key={assign.assignment_id}
                          className="flex flex-wrap items-center justify-between gap-2 px-3 py-2.5 text-xs"
                        >
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="font-semibold text-foreground">{assign.role.name}</span>
                            <ProChip tone="accent">部门域：{assign.department.name}</ProChip>
                            {assign.expires_at ? (
                              <ProChip tone={assign.expired ? 'danger' : 'warning'}>
                                {assign.expired
                                  ? `已到期（${formatDateTime(assign.expires_at)}）`
                                  : `临时 · ${formatDateTime(assign.expires_at)}（${formatRemainingDuration(assign.expires_at)}）`}
                              </ProChip>
                            ) : (
                              <ProChip>长期有效</ProChip>
                            )}
                          </div>
                          <Can permission={GROUP_PERMISSIONS.assignmentUpdate}>
                            <Button
                              type="button"
                              size="sm"
                              variant="ghost"
                              className="px-2 text-xs text-danger"
                              isDisabled={isMutating}
                              onPress={() => {
                                void handleDeleteRoleAssignment(assign)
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

                  <Can permission={GROUP_PERMISSIONS.assignmentUpdate}>
                    <div className="flex flex-col gap-2.5 rounded-md border border-separator bg-surface-secondary p-3">
                      <span className="text-xs font-medium text-foreground">
                        新增组角色授权（内置「租户管理员」不可授予用户组）
                      </span>
                      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                        <ProSelect
                          aria-label="选择组授权角色"
                          placeholder="请选择角色"
                          value={selectedRoleId}
                          disabled={isMutating}
                          onChange={(nextValue) => {
                            setSelectedRoleId(nextValue)
                          }}
                          options={assignableRoles.map((role) => ({
                            value: role.role_id,
                            label: `${role.name}（${role.code}）`,
                          }))}
                        />

                        <ProSelect
                          aria-label="选择组授权生效部门域"
                          placeholder="请选择生效部门域"
                          value={selectedDepartmentId}
                          disabled={isMutating}
                          onChange={(nextValue) => {
                            setSelectedDepartmentId(nextValue)
                          }}
                          options={flatDepartments.map((entry) => ({
                            value: entry.node.department_id,
                            label: `${entry.depth > 0 ? `${'　'.repeat(entry.depth)}└ ` : ''}${entry.node.name}`,
                          }))}
                        />
                      </div>

                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-2">
                          <label htmlFor="group-assign-expires" className="text-xs whitespace-nowrap text-muted">
                            可选到期时间
                          </label>
                          <ProDateTimePicker
                            id="group-assign-expires"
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
                            className="w-full sm:w-56"
                          />
                        </div>
                        <Button
                          type="button"
                          size="sm"
                          variant="primary"
                          isDisabled={isMutating || !selectedRoleId || !selectedDepartmentId}
                          isPending={createAssignMutation.isPending}
                          onPress={() => {
                            void handleAddRoleAssignment()
                          }}
                        >
                          <Plus className="size-3.5" aria-hidden="true" />
                          添加组授权
                        </Button>
                      </div>
                    </div>
                  </Can>
                </section>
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
  )
}
