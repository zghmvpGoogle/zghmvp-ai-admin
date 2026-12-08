import { Alert, Button, Input, Modal, Spinner, TextArea } from '@heroui/react'
import { KeyRound, Plus, Trash2 } from 'lucide-react'
import { useMemo, useState } from 'react'

import type { AssignableServiceRoleOption, ServiceAccountDetail, ServiceAccountListItem } from '@/api/generated/model'
import { FormField } from '@/components/common/FormField'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { ROLE_DATA_SCOPE_LABELS } from '@/features/service-accounts/constants'
import { useCreateServiceAccount, useUpdateServiceAccount } from '@/features/service-accounts/hooks'
import {
  extractValidationFieldErrors,
  resolveServiceAccountActionError,
  type FlatServiceDepartmentOption,
} from '@/features/service-accounts/utils/service-account-helpers'

const CODE_REGEX = /^[a-z][a-z0-9_-]{1,31}$/

export interface ServiceAccountFormModalProps {
  mode: 'create' | 'edit'
  target: ServiceAccountListItem | null
  isOpen: boolean
  departments: readonly FlatServiceDepartmentOption[]
  roles: readonly AssignableServiceRoleOption[]
  optionsLoading: boolean
  onClose: () => void
  onSaved: (detail: ServiceAccountDetail, mode: 'create' | 'edit') => void
  onVersionConflict?: () => void
}

interface RoleRowState {
  rowKey: string
  role_id: string
  department_id: string
}

interface FormFieldErrors {
  code?: string
  name?: string
  description?: string
  primary_department_id?: string
  role_assignments?: string
}

let rowCounter = 1
function nextRowKey(): string {
  rowCounter += 1
  return `sa-role-row-${String(rowCounter)}`
}

function ServiceAccountFormModalContent({
  mode,
  target,
  departments,
  roles,
  optionsLoading,
  onClose,
  onSaved,
  onVersionConflict,
}: Omit<ServiceAccountFormModalProps, 'isOpen'>) {
  const createMutation = useCreateServiceAccount()
  const updateMutation = useUpdateServiceAccount()

  const firstSelectableDeptId = useMemo(
    () => departments.find((item) => item.selectable)?.department_id ?? '',
    [departments],
  )

  const [code, setCode] = useState(() => (mode === 'edit' && target ? target.code : ''))
  const [name, setName] = useState(() => (mode === 'edit' && target ? target.name : ''))
  const [description, setDescription] = useState(() => (mode === 'edit' && target ? (target.description ?? '') : ''))
  const [primaryDepartmentId, setPrimaryDepartmentId] = useState(() =>
    mode === 'edit' && target ? target.primary_department_id : firstSelectableDeptId,
  )
  const [roleRows, setRoleRows] = useState<RoleRowState[]>(() => {
    if (mode === 'edit' && target) {
      return target.role_assignments.map((item) => ({
        rowKey: item.assignment_id,
        role_id: item.role_id,
        department_id: item.department_id,
      }))
    }
    return []
  })
  const [fieldErrors, setFieldErrors] = useState<FormFieldErrors>({})
  const [submitError, setSubmitError] = useState<string | null>(null)

  const departmentOptions: ProSelectOption[] = useMemo(
    () =>
      departments.map((dept) => ({
        value: dept.department_id,
        label: dept.label,
        disabled: !dept.selectable,
      })),
    [departments],
  )

  const roleOptions: ProSelectOption[] = useMemo(
    () =>
      roles.map((role) => ({
        value: role.role_id,
        label: role.name,
        meta: ROLE_DATA_SCOPE_LABELS[role.data_scope_type] ?? role.data_scope_type,
        description: role.code,
      })),
    [roles],
  )

  const effectivePrimaryDeptId = primaryDepartmentId || firstSelectableDeptId
  const isSubmitting = createMutation.isPending || updateMutation.isPending

  const handleAddRoleRow = () => {
    setRoleRows((prev) => [
      ...prev,
      {
        rowKey: nextRowKey(),
        role_id: roles[0]?.role_id ?? '',
        department_id: effectivePrimaryDeptId,
      },
    ])
    setFieldErrors((prev) => ({ ...prev, role_assignments: undefined }))
  }

  const handleUpdateRoleRow = (rowKey: string, patch: Partial<Pick<RoleRowState, 'role_id' | 'department_id'>>) => {
    setRoleRows((prev) => prev.map((row) => (row.rowKey === rowKey ? { ...row, ...patch } : row)))
    setFieldErrors((prev) => ({ ...prev, role_assignments: undefined }))
  }

  const handleRemoveRoleRow = (rowKey: string) => {
    setRoleRows((prev) => prev.filter((row) => row.rowKey !== rowKey))
    setFieldErrors((prev) => ({ ...prev, role_assignments: undefined }))
  }

  const validateBeforeSubmit = (): boolean => {
    const errors: FormFieldErrors = {}
    const cleanCode = code.trim()
    const cleanName = name.trim()
    const cleanDesc = description.trim()

    if (mode === 'create') {
      if (!cleanCode) {
        errors.code = '请输入服务账号编码'
      } else if (!CODE_REGEX.test(cleanCode)) {
        errors.code = '须以小写字母开头，仅含小写字母、数字、下划线或连字符，长度 2–32 位'
      }
    }

    if (!cleanName) {
      errors.name = '请输入服务账号名称'
    } else if (cleanName.length > 64) {
      errors.name = '服务账号名称长度不能超过 64 个字符'
    }

    if (cleanDesc.length > 200) {
      errors.description = '用途说明长度不能超过 200 个字符'
    }

    if (!effectivePrimaryDeptId) {
      errors.primary_department_id = '请选择归属主部门'
    }

    const seenPairs = new Set<string>()
    for (const row of roleRows) {
      if (!row.role_id || !row.department_id) {
        errors.role_assignments = '请为每条角色授权选择完整的角色与生效部门域'
        break
      }
      const pairKey = `${row.role_id}:${row.department_id}`
      if (seenPairs.has(pairKey)) {
        errors.role_assignments = '存在重复的角色与部门域组合，请移除重复项'
        break
      }
      seenPairs.add(pairKey)
    }

    setFieldErrors(errors)
    return Object.keys(errors).length === 0
  }

  const handleSubmit = async () => {
    setSubmitError(null)
    if (!validateBeforeSubmit()) {
      return
    }

    const assignmentsPayload = roleRows.map((row) => ({
      role_id: row.role_id,
      department_id: row.department_id,
    }))

    try {
      if (mode === 'create') {
        const res = await createMutation.mutateAsync({
          data: {
            code: code.trim(),
            name: name.trim(),
            description: description.trim() || null,
            primary_department_id: effectivePrimaryDeptId,
            role_assignments: assignmentsPayload,
          },
        })
        if (res.status === 201) {
          onSaved(res.data, 'create')
        }
      } else if (target) {
        const res = await updateMutation.mutateAsync({
          serviceAccountId: target.id,
          data: {
            expected_version: target.version,
            name: name.trim(),
            description: description.trim() || null,
            primary_department_id: effectivePrimaryDeptId,
            role_assignments: assignmentsPayload,
          },
        })
        if (res.status === 200) {
          onSaved(res.data, 'edit')
        }
      }
    } catch (error) {
      const serverErrors = extractValidationFieldErrors(error, [
        'code',
        'name',
        'description',
        'primary_department_id',
        'role_assignments',
      ])
      if (Object.keys(serverErrors).length > 0) {
        setFieldErrors({
          code: serverErrors.code,
          name: serverErrors.name,
          description: serverErrors.description,
          primary_department_id: serverErrors.primary_department_id,
          role_assignments: serverErrors.role_assignments,
        })
      }
      const resolved = resolveServiceAccountActionError(error)
      if (resolved !== null) {
        setSubmitError(resolved.message)
        if (resolved.shouldRefresh) {
          onVersionConflict?.()
        }
      }
    }
  }

  return (
    <>
      <Modal.Header className="shrink-0">
        <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
          <KeyRound className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <Modal.Heading>{mode === 'create' ? '新建服务账号' : '编辑服务账号'}</Modal.Heading>
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain">
        {submitError ? (
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>{submitError}</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <FormField
            htmlFor="sa-code-input"
            label="服务账号编码"
            required
            description={
              mode === 'create' ? '小写字母开头，可含数字、下划线或连字符，创建后不可修改' : '编码创建后不可修改'
            }
            error={fieldErrors.code}
          >
            <Input
              id="sa-code-input"
              value={code}
              disabled={mode === 'edit' || isSubmitting}
              placeholder="例如：bi_sync"
              onChange={(event) => {
                setCode(event.target.value)
                setFieldErrors((prev) => ({ ...prev, code: undefined }))
              }}
            />
          </FormField>

          <FormField htmlFor="sa-name-input" label="服务账号名称" required error={fieldErrors.name}>
            <Input
              id="sa-name-input"
              value={name}
              disabled={isSubmitting}
              placeholder="例如：BI 数据同步服务"
              onChange={(event) => {
                setName(event.target.value)
                setFieldErrors((prev) => ({ ...prev, name: undefined }))
              }}
            />
          </FormField>
        </div>

        <FormField
          htmlFor="sa-dept-select"
          label="归属主部门"
          required
          description="用于界定服务账号所属组织范围，仅拥有该部门管理权限的管理员可见与维护"
          error={fieldErrors.primary_department_id}
        >
          <ProSelect
            id="sa-dept-select"
            aria-label="归属主部门"
            value={effectivePrimaryDeptId}
            options={departmentOptions}
            disabled={isSubmitting || optionsLoading}
            placeholder={optionsLoading ? '加载部门中…' : '请选择归属主部门'}
            onChange={(next) => {
              setPrimaryDepartmentId(next)
              setFieldErrors((prev) => ({ ...prev, primary_department_id: undefined }))
            }}
          />
        </FormField>

        <FormField
          htmlFor="sa-description-input"
          label="用途说明"
          description="可选，最多 200 字，记录对接系统或调用场景便于后续权限复核"
          error={fieldErrors.description}
        >
          <TextArea
            id="sa-description-input"
            rows={2}
            value={description}
            disabled={isSubmitting}
            placeholder="例如：供内部报表平台每小时只读拉取脱敏组织与员工名单"
            onChange={(event) => {
              setDescription(event.target.value)
              setFieldErrors((prev) => ({ ...prev, description: undefined }))
            }}
          />
        </FormField>

        <div className="flex flex-col gap-2.5 rounded-lg border border-separator bg-surface-secondary p-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-col gap-0.5">
              <span className="text-sm font-medium text-foreground">角色与数据范围授权</span>
              <span className="text-xs text-muted">已自动排除内置租户管理员及含服务账号管理、高危审批权限的角色</span>
            </div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              isDisabled={isSubmitting || optionsLoading || roles.length === 0}
              onPress={handleAddRoleRow}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              添加角色授权
            </Button>
          </div>

          {optionsLoading ? (
            <div className="flex items-center gap-2 py-2 text-xs text-muted">
              <Spinner size="sm" />
              正在加载可分配角色与部门…
            </div>
          ) : roleRows.length === 0 ? (
            <p className="py-2 text-xs text-muted">
              尚未配置角色授权。未授权角色的服务账号无法调用任何租户业务接口，可在创建后随时补充。
            </p>
          ) : (
            <div className="flex flex-col gap-2">
              {roleRows.map((row, idx) => (
                <div
                  key={row.rowKey}
                  className="grid grid-cols-1 items-end gap-2 rounded-md border border-separator bg-surface p-2.5 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto]"
                >
                  <div className="flex min-w-0 flex-col gap-1">
                    <span className="text-xs text-muted">角色 #{idx + 1}</span>
                    <ProSelect
                      aria-label={`选择角色 ${String(idx + 1)}`}
                      size="sm"
                      value={row.role_id}
                      options={roleOptions}
                      disabled={isSubmitting}
                      placeholder="请选择角色"
                      onChange={(next) => {
                        handleUpdateRoleRow(row.rowKey, { role_id: next })
                      }}
                    />
                  </div>
                  <div className="flex min-w-0 flex-col gap-1">
                    <span className="text-xs text-muted">生效部门域</span>
                    <ProSelect
                      aria-label={`选择生效部门域 ${String(idx + 1)}`}
                      size="sm"
                      value={row.department_id}
                      options={departmentOptions}
                      disabled={isSubmitting}
                      placeholder="请选择生效部门域"
                      onChange={(next) => {
                        handleUpdateRoleRow(row.rowKey, { department_id: next })
                      }}
                    />
                  </div>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    aria-label={`移除第 ${String(idx + 1)} 条角色授权`}
                    className="text-danger"
                    isDisabled={isSubmitting}
                    onPress={() => {
                      handleRemoveRoleRow(row.rowKey)
                    }}
                  >
                    <Trash2 className="size-4" aria-hidden="true" />
                  </Button>
                </div>
              ))}
            </div>
          )}

          {fieldErrors.role_assignments ? (
            <p role="alert" className="text-xs text-danger">
              {fieldErrors.role_assignments}
            </p>
          ) : null}
        </div>
      </Modal.Body>

      <Modal.Footer className="shrink-0">
        <Button type="button" size="sm" variant="outline" isDisabled={isSubmitting} onPress={onClose}>
          取消
        </Button>
        <Button
          type="button"
          size="sm"
          variant="primary"
          isPending={isSubmitting}
          onPress={() => {
            void handleSubmit()
          }}
        >
          {mode === 'create' ? '创建服务账号' : '保存修改'}
        </Button>
      </Modal.Footer>
    </>
  )
}

export function ServiceAccountFormModal(props: ServiceAccountFormModalProps) {
  const { isOpen, mode, target, onClose } = props
  const contentKey = mode === 'edit' && target ? `edit-${target.id}-${String(target.version)}` : 'create'

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[760px] flex-col overflow-hidden rounded-lg">
          {isOpen ? <ServiceAccountFormModalContent key={contentKey} {...props} /> : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
