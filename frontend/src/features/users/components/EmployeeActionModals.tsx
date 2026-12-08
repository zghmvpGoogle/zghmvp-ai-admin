import { Alert, Button, Checkbox, Modal, Spinner } from '@heroui/react'
import { ArrowRightLeft, Check, Copy, KeyRound, ShieldAlert } from 'lucide-react'
import { useLayoutEffect, useRef, useState } from 'react'

import {
  TenantMembershipStatus,
  type EmployeeDetail,
  type EmployeeListItem,
  type EmployeeRoleAssignmentItem,
} from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import {
  useDisableEmployee,
  useEmployeeDetailQuery,
  useEnableEmployee,
  usePreviewEmployeeTransfer,
  useTransferEmployee,
} from '@/features/users/hooks'
import { resolveEmployeeActionError, type FlatFilterDepartmentOption } from '@/features/users/utils/user-helpers'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface OneTimeEmployeePasswordInfo {
  username: string
  displayName: string
  employeeNo: string
}

export interface EmployeeInitialPasswordModalProps {
  info: OneTimeEmployeePasswordInfo | null
  readPassword: () => string | null
  onClose: () => void
}

interface EmployeeInitialPasswordModalContentProps {
  info: OneTimeEmployeePasswordInfo
  readPassword: () => string | null
  onClose: () => void
}

function EmployeeInitialPasswordModalContent({
  info,
  readPassword,
  onClose,
}: EmployeeInitialPasswordModalContentProps) {
  const passwordCodeRef = useRef<HTMLElement | null>(null)
  const [copied, setCopied] = useState(false)
  const [copyError, setCopyError] = useState(false)

  // 通过命令式 DOM 写入展示一次性明文密码，避免明文进入 React props/state 或 current/alternate Fiber
  useLayoutEffect(() => {
    const node = passwordCodeRef.current
    if (node !== null) {
      node.textContent = readPassword() ?? ''
    }
    return () => {
      if (node !== null) {
        node.textContent = ''
      }
    }
  }, [readPassword])

  const handleCopy = async () => {
    const secret = readPassword()
    if (!secret) {
      setCopied(false)
      setCopyError(true)
      return
    }
    setCopyError(false)
    try {
      await navigator.clipboard.writeText(secret)
      setCopied(true)
    } catch {
      setCopied(false)
      setCopyError(true)
    }
  }

  const handleClose = () => {
    if (passwordCodeRef.current !== null) {
      passwordCodeRef.current.textContent = ''
    }
    onClose()
  }

  return (
    <>
      <Modal.Header>
        <Modal.Icon className="bg-warning-soft text-warning-soft-foreground">
          <KeyRound className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <Modal.Heading>新建账号初始密码（仅展示一次）</Modal.Heading>
      </Modal.Header>

      <Modal.Body className="flex flex-col gap-3">
        <Alert status="warning">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Description>
              请立即复制并妥善转交员工。关闭本弹窗后系统不再保存或再次显示明文初始密码，员工首次登录须强制修改密码。
            </Alert.Description>
          </Alert.Content>
        </Alert>

        <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface-secondary p-3 text-xs">
          <div className="flex items-center justify-between">
            <span className="text-muted">员工姓名 / 工号</span>
            <span className="font-medium text-foreground">
              {info.displayName}（<span className="font-mono">{info.employeeNo}</span>）
            </span>
          </div>
          <div className="flex items-center justify-between">
            <span className="text-muted">登录账号</span>
            <span className="font-mono font-medium text-foreground">{info.username}</span>
          </div>
          <div className="flex items-center justify-between gap-2 border-t border-separator pt-2">
            <span className="text-muted">初始密码</span>
            <div className="flex items-center gap-2">
              <code
                ref={passwordCodeRef}
                data-testid="employee-initial-password-value"
                className="rounded-sm border border-separator bg-surface px-2 py-1 font-mono text-sm font-semibold text-foreground select-all"
              />
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  void handleCopy()
                }}
              >
                {copied ? (
                  <>
                    <Check className="size-3.5 text-success-soft-foreground" aria-hidden="true" />
                    已复制
                  </>
                ) : (
                  <>
                    <Copy className="size-3.5" aria-hidden="true" />
                    复制密码
                  </>
                )}
              </Button>
            </div>
          </div>
        </div>

        {copyError ? (
          <p role="alert" className="text-xs text-danger">
            自动复制失败，请手动选中上方初始密码进行复制。
          </p>
        ) : null}
      </Modal.Body>

      <Modal.Footer>
        <Button type="button" size="sm" variant="primary" onPress={handleClose}>
          我已保存，关闭
        </Button>
      </Modal.Footer>
    </>
  )
}

export function EmployeeInitialPasswordModal({ info, readPassword, onClose }: EmployeeInitialPasswordModalProps) {
  return (
    <Modal.Backdrop
      isOpen={info !== null}
      isDismissable={false}
      isKeyboardDismissDisabled={true}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[480px]">
          {info !== null ? (
            <EmployeeInitialPasswordModalContent
              key={info.username}
              info={info}
              readPassword={readPassword}
              onClose={onClose}
            />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

export interface TransferEmployeeModalProps {
  employee: EmployeeListItem | null
  departments: readonly FlatFilterDepartmentOption[]
  sessionManager?: SessionManager
  onClose: () => void
  onTransferred: (updated: EmployeeDetail) => void
  onConflictRefresh: (message: string) => void
}

export function TransferEmployeeModal({
  employee,
  departments,
  sessionManager = defaultSessionManager,
  onClose,
  onTransferred,
  onConflictRefresh,
}: TransferEmployeeModalProps) {
  const detailQuery = useEmployeeDetailQuery(employee?.employee_id ?? null, sessionManager, {
    enabled: employee !== null,
  })
  const previewMutation = usePreviewEmployeeTransfer()
  const transferMutation = useTransferEmployee()

  const [targetDeptId, setTargetDeptId] = useState('')
  const [rolesToRevoke, setRolesToRevoke] = useState<readonly EmployeeRoleAssignmentItem[]>([])
  const [revokeOldRoles, setRevokeOldRoles] = useState(true)
  const [previewLoadedForDept, setPreviewLoadedForDept] = useState<string | null>(null)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)

  const handleSelectTargetDepartment = async (nextDeptId: string) => {
    setTargetDeptId(nextDeptId)
    setErrorMessage(null)
    setPreviewLoadedForDept(null)

    if (!employee || !nextDeptId) {
      setRolesToRevoke([])
      return
    }

    try {
      const res = await previewMutation.mutateAsync({
        employeeId: employee.employee_id,
        data: { to_department_id: nextDeptId },
      })
      if (res.status === 200) {
        setRolesToRevoke(res.data.roles_to_revoke)
        setRevokeOldRoles(res.data.revoke_by_default)
        setPreviewLoadedForDept(nextDeptId)
      }
    } catch (error) {
      const resolved = resolveEmployeeActionError(error)
      if (resolved) {
        if (resolved.shouldRefreshList) {
          onConflictRefresh(resolved.message)
          return
        }
        setErrorMessage(resolved.message)
      }
    }
  }

  const handleConfirmTransfer = async () => {
    const detail = detailQuery.data?.status === 200 ? detailQuery.data.data : null
    if (!employee || !detail || !targetDeptId) {
      return
    }
    setErrorMessage(null)

    try {
      const res = await transferMutation.mutateAsync({
        employeeId: employee.employee_id,
        data: {
          to_department_id: targetDeptId,
          revoke_old_roles: revokeOldRoles,
          version: detail.version,
        },
      })
      if (res.status === 200) {
        onTransferred(res.data)
      }
    } catch (error) {
      const resolved = resolveEmployeeActionError(error)
      if (resolved === null) {
        return
      }
      if (resolved.shouldRefreshList) {
        onConflictRefresh(resolved.message)
        return
      }
      setErrorMessage(resolved.message)
    }
  }

  const isBusy = previewMutation.isPending || transferMutation.isPending

  return (
    <Modal.Backdrop
      isOpen={employee !== null}
      onOpenChange={(open) => {
        if (!open && !isBusy) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[480px]">
          <Modal.CloseTrigger />
          <Modal.Header>
            <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
              <ArrowRightLeft className="size-5" aria-hidden="true" />
            </Modal.Icon>
            <Modal.Heading>员工调岗</Modal.Heading>
          </Modal.Header>

          <Modal.Body className="flex flex-col gap-3.5">
            {employee ? (
              <div className="rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted">
                员工：<span className="font-semibold text-foreground">{employee.display_name}</span>（当前主部门：
                <span className="font-medium text-foreground">{employee.primary_department.name}</span>）
              </div>
            ) : null}

            {errorMessage !== null ? (
              <Alert status="danger" role="alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Description>{errorMessage}</Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}

            <div className="flex flex-col gap-1.5">
              <label htmlFor="transfer-target-dept" className="text-xs font-medium text-foreground">
                调入目标主部门
              </label>
              <ProSelect
                id="transfer-target-dept"
                aria-label="调入目标主部门"
                placeholder="请选择目标主部门"
                value={targetDeptId}
                disabled={isBusy}
                onChange={(nextValue) => {
                  void handleSelectTargetDepartment(nextValue)
                }}
                options={departments.map((dept) => {
                  const isCurrentPrimary = dept.department_id === employee?.primary_department.department_id
                  const indent = dept.depth > 0 ? `${'　'.repeat(dept.depth)}└ ` : ''
                  return {
                    value: dept.department_id,
                    label: `${indent}${dept.name}${isCurrentPrimary ? '（当前主部门）' : ''}`,
                    disabled: isCurrentPrimary || !dept.selectable,
                  }
                })}
              />
            </div>

            {previewMutation.isPending ? (
              <div className="flex items-center gap-2 py-2 text-xs text-muted">
                <Spinner size="sm" />
                <span>正在预览原部门域角色影响…</span>
              </div>
            ) : previewLoadedForDept !== null ? (
              <div className="flex flex-col gap-2.5 rounded-md border border-separator bg-surface-secondary p-3">
                <div className="flex flex-col gap-1.5">
                  <span className="text-xs font-semibold text-foreground">原主部门域上的角色分配</span>
                  {rolesToRevoke.length === 0 ? (
                    <p className="text-xs text-muted">该员工在原主部门域上没有角色分配记录。</p>
                  ) : (
                    <div className="flex flex-wrap gap-1.5">
                      {rolesToRevoke.map((item) => (
                        <ProChip key={item.assignment_id} tone="warning">
                          {`${item.role.name}（${item.department.name}）`}
                        </ProChip>
                      ))}
                    </div>
                  )}
                </div>

                <Checkbox
                  isSelected={revokeOldRoles}
                  isDisabled={transferMutation.isPending}
                  onChange={(checked) => {
                    setRevokeOldRoles(checked)
                  }}
                >
                  <Checkbox.Content className="text-xs text-foreground">
                    <Checkbox.Control>
                      <Checkbox.Indicator />
                    </Checkbox.Control>
                    <span>回收原部门角色（同时移除原主部门域上的全部角色分配）</span>
                  </Checkbox.Content>
                </Checkbox>
              </div>
            ) : null}
          </Modal.Body>

          <Modal.Footer>
            <Button type="button" size="sm" variant="outline" isDisabled={isBusy} onPress={onClose}>
              取消
            </Button>
            <Button
              type="button"
              size="sm"
              variant="primary"
              isPending={transferMutation.isPending}
              isDisabled={isBusy || !targetDeptId || previewLoadedForDept !== targetDeptId || detailQuery.isPending}
              onPress={() => {
                void handleConfirmTransfer()
              }}
            >
              确认调岗
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

export interface EmployeeStatusAction {
  employee: EmployeeListItem
  nextStatus: TenantMembershipStatus
}

export interface EmployeeStatusDialogProps {
  action: EmployeeStatusAction | null
  currentEmployeeId: string | null
  onClose: () => void
  onChanged: (updated: EmployeeListItem, nextStatus: TenantMembershipStatus) => void
  onConflictRefresh: (message: string) => void
}

export function EmployeeStatusDialog({
  action,
  currentEmployeeId,
  onClose,
  onChanged,
  onConflictRefresh,
}: EmployeeStatusDialogProps) {
  const disableMutation = useDisableEmployee()
  const enableMutation = useEnableEmployee()

  const [errorMessage, setErrorMessage] = useState<string | null>(null)

  const isDisabling = action?.nextStatus === TenantMembershipStatus.disabled
  const isSelfDisable = isDisabling && currentEmployeeId !== null && action.employee.employee_id === currentEmployeeId
  const isPending = disableMutation.isPending || enableMutation.isPending

  const handleConfirm = async () => {
    if (!action) {
      return
    }
    if (isSelfDisable) {
      setErrorMessage('不能停用本人在当前租户的成员关系')
      return
    }
    setErrorMessage(null)

    try {
      const res = isDisabling
        ? await disableMutation.mutateAsync({
            employeeId: action.employee.employee_id,
          })
        : await enableMutation.mutateAsync({
            employeeId: action.employee.employee_id,
          })

      if (res.status === 200) {
        onChanged(res.data, action.nextStatus)
      }
    } catch (error) {
      const resolved = resolveEmployeeActionError(error, { isSelfDisable })
      if (resolved === null) {
        return
      }
      if (resolved.shouldRefreshList) {
        onConflictRefresh(resolved.message)
        return
      }
      setErrorMessage(resolved.message)
    }
  }

  return (
    <Modal.Backdrop
      isOpen={action !== null}
      onOpenChange={(open) => {
        if (!open && !isPending) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog role="alertdialog" className="w-full max-w-[480px]">
          <Modal.CloseTrigger />
          <Modal.Header>
            <Modal.Icon
              className={
                isDisabling
                  ? 'bg-danger-soft text-danger-soft-foreground'
                  : 'bg-accent-soft text-accent-soft-foreground'
              }
            >
              <ShieldAlert className="size-5" aria-hidden="true" />
            </Modal.Icon>
            <Modal.Heading>{isDisabling ? '确认停用员工成员关系' : '确认启用员工成员关系'}</Modal.Heading>
          </Modal.Header>

          <Modal.Body className="flex flex-col gap-3">
            <p className="text-sm text-foreground">
              确定要{isDisabling ? '停用' : '启用'}员工「
              <span className="font-semibold">{action?.employee.display_name}</span>（
              <span className="font-mono text-xs">{action?.employee.employee_no}</span>）」吗？
            </p>
            <p className="rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted">
              此操作仅影响本租户，不影响其平台账号与其他单位身份。
            </p>

            {isSelfDisable ? (
              <Alert status="danger" role="alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Description>不能停用本人在当前租户的成员关系</Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}

            {errorMessage !== null ? (
              <Alert status="danger" role="alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Description>{errorMessage}</Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}
          </Modal.Body>

          <Modal.Footer>
            <Button type="button" size="sm" variant="outline" isDisabled={isPending} onPress={onClose}>
              取消
            </Button>
            <Button
              type="button"
              size="sm"
              variant={isDisabling ? 'danger' : 'primary'}
              isPending={isPending}
              isDisabled={isSelfDisable}
              onPress={() => {
                void handleConfirm()
              }}
            >
              {isDisabling ? '确认停用' : '确认启用'}
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
