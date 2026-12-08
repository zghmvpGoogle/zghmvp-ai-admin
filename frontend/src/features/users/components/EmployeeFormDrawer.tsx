import { Alert, Button, Checkbox, Input, Modal, Spinner } from '@heroui/react'
import { UserPlus } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { useForm, useWatch } from 'react-hook-form'

import { ErrorCode, FieldPolicyLevel, type EmployeeCreatedResponse, type EmployeeDetail } from '@/api/generated/model'
import { createEmployee } from '@/api/generated/react-query/users/users'
import { applyServerValidationErrors } from '@/components/common/form-validation'
import { FormField } from '@/components/common/FormField'
import { ProRadioGroup } from '@/components/common/ProRadioGroup'
import { ProSelect } from '@/components/common/ProSelect'
import { flattenDepartmentTree } from '@/features/org/utils/department-tree'
import { useEmployeeDetailQuery, useUpdateEmployee, useUsersDepartmentTreeQuery } from '@/features/users/hooks'
import { resolveEmployeeActionError, type FlatFilterDepartmentOption } from '@/features/users/utils/user-helpers'
import { ApiError } from '@/lib/api-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export type EmployeeFormTarget = { mode: 'create' } | { mode: 'edit'; employeeId: string }

interface EmployeeFormValues {
  accountMode: 'existing' | 'new'
  account: {
    login: string
    username: string
    display_name: string
    email: string
  }
  employee_no: string
  display_name: string
  phone: string
  primary_department_id: string
  part_time_department_ids: string[]
  position: string
}

export type SafeEmployeeCreatedSummary = Omit<EmployeeCreatedResponse, 'initial_password'>

export interface EmployeeFormDrawerProps {
  target: EmployeeFormTarget | null
  fallbackDepartments: readonly FlatFilterDepartmentOption[]
  sessionManager?: SessionManager
  onClose: () => void
  onCreated: (created: SafeEmployeeCreatedSummary, oneTimeInitialPassword: string | null) => void
  onUpdated: (updated: EmployeeDetail) => void
  onConflictRefresh: (message: string) => void
}

export function EmployeeFormDrawer({
  target,
  fallbackDepartments,
  sessionManager = defaultSessionManager,
  onClose,
  onCreated,
  onUpdated,
  onConflictRefresh,
}: EmployeeFormDrawerProps) {
  const isOpen = target !== null
  const editingEmployeeId = target?.mode === 'edit' ? target.employeeId : null

  const detailQuery = useEmployeeDetailQuery(editingEmployeeId, sessionManager, {
    enabled: editingEmployeeId !== null,
  })
  const deptTreeQuery = useUsersDepartmentTreeQuery(sessionManager, { enabled: isOpen })

  const [isCreating, setIsCreating] = useState(false)
  const updateMutation = useUpdateEmployee()

  const [submitError, setSubmitError] = useState<string | null>(null)

  const form = useForm<EmployeeFormValues>({
    defaultValues: {
      accountMode: 'new',
      account: {
        login: '',
        username: '',
        display_name: '',
        email: '',
      },
      employee_no: '',
      display_name: '',
      phone: '',
      primary_department_id: '',
      part_time_department_ids: [],
      position: '',
    },
  })

  const watchedAccountMode = useWatch({ control: form.control, name: 'accountMode' })
  const watchedPrimaryDeptId = useWatch({ control: form.control, name: 'primary_department_id' })
  const watchedPartTimeDeptIds = useWatch({ control: form.control, name: 'part_time_department_ids' })

  const employeeDetail = detailQuery.data?.status === 200 ? detailQuery.data.data : null

  const departmentChoices = useMemo<readonly FlatFilterDepartmentOption[]>(() => {
    const root = deptTreeQuery.data?.status === 200 ? deptTreeQuery.data.data.root : null
    if (root) {
      return flattenDepartmentTree(root).map((entry) => ({
        department_id: entry.node.department_id,
        name: entry.node.name,
        selectable: true,
        depth: entry.depth,
      }))
    }
    return fallbackDepartments
  }, [deptTreeQuery.data, fallbackDepartments])

  useEffect(() => {
    if (target === null) {
      return
    }
    if (target.mode === 'create') {
      form.reset({
        accountMode: 'new',
        account: {
          login: '',
          username: '',
          display_name: '',
          email: '',
        },
        employee_no: '',
        display_name: '',
        phone: '',
        primary_department_id: '',
        part_time_department_ids: [],
        position: '',
      })
      return
    }

    if (employeeDetail) {
      form.reset({
        accountMode: 'existing',
        account: {
          login: employeeDetail.username,
          username: employeeDetail.username,
          display_name: employeeDetail.display_name,
          email: employeeDetail.email,
        },
        employee_no: employeeDetail.employee_no,
        display_name: employeeDetail.display_name,
        phone: employeeDetail.phone ?? '',
        primary_department_id: employeeDetail.primary_department.department_id,
        part_time_department_ids: employeeDetail.part_time_departments.map((d) => d.department_id),
        position: employeeDetail.position ?? '',
      })
    }
  }, [employeeDetail, form, target])

  const isPhoneDisabledOnEdit =
    target?.mode === 'edit' && employeeDetail !== null && employeeDetail.phone_level !== FieldPolicyLevel.plain

  const isPending = isCreating || updateMutation.isPending

  const togglePartTimeDept = (deptId: string, checked: boolean) => {
    if (deptId === watchedPrimaryDeptId) {
      return
    }
    const next = new Set(watchedPartTimeDeptIds)
    if (checked) {
      next.add(deptId)
    } else {
      next.delete(deptId)
    }
    form.setValue('part_time_department_ids', Array.from(next), { shouldDirty: true })
  }

  const handleSubmit = form.handleSubmit(async (values) => {
    if (!target) {
      return
    }
    setSubmitError(null)

    const trimmedNo = values.employee_no.trim()
    const trimmedName = values.display_name.trim()
    const trimmedPhone = values.phone.trim()
    const trimmedPosition = values.position.trim()

    if (!trimmedNo) {
      form.setError('employee_no', { type: 'manual', message: '请输入员工工号' })
      return
    }
    if (!trimmedName) {
      form.setError('display_name', { type: 'manual', message: '请输入员工姓名' })
      return
    }

    const sanitizedPartTimeIds = values.part_time_department_ids.filter((id) => id !== values.primary_department_id)

    try {
      if (target.mode === 'create') {
        if (!values.primary_department_id) {
          form.setError('primary_department_id', { type: 'manual', message: '请选择主部门' })
          return
        }

        if (values.accountMode === 'existing') {
          if (!values.account.login.trim()) {
            form.setError('account.login', { type: 'manual', message: '请输入已有账号的精确用户名或邮箱' })
            return
          }
        } else {
          if (!values.account.username.trim()) {
            form.setError('account.username', { type: 'manual', message: '请输入新建平台用户名' })
            return
          }
          if (!values.account.email.trim()) {
            form.setError('account.email', { type: 'manual', message: '请输入账号邮箱' })
            return
          }
        }

        const accountPayload =
          values.accountMode === 'existing'
            ? {
                mode: 'existing' as const,
                login: values.account.login.trim(),
              }
            : {
                mode: 'new' as const,
                username: values.account.username.trim(),
                display_name: values.account.display_name.trim() || trimmedName,
                email: values.account.email.trim(),
              }

        setIsCreating(true)
        let res: Awaited<ReturnType<typeof createEmployee>>
        try {
          res = await createEmployee({
            account: accountPayload,
            employee_no: trimmedNo,
            display_name: trimmedName,
            phone: trimmedPhone.length > 0 ? trimmedPhone : null,
            primary_department_id: values.primary_department_id,
            part_time_department_ids: sanitizedPartTimeIds,
            position: trimmedPosition.length > 0 ? trimmedPosition : null,
          })
        } finally {
          setIsCreating(false)
        }
        if (res.status === 201) {
          const oneTimePassword = res.data.initial_password ?? null
          const safeSummary: EmployeeCreatedResponse = { ...res.data }
          delete safeSummary.initial_password
          ;(res.data as { initial_password?: string | null }).initial_password = null
          onCreated(safeSummary, oneTimePassword)
        }
        return
      }

      if (!employeeDetail) {
        return
      }

      const res = await updateMutation.mutateAsync({
        employeeId: employeeDetail.employee_id,
        data: {
          employee_no: trimmedNo,
          display_name: trimmedName,
          ...(isPhoneDisabledOnEdit ? {} : { phone: trimmedPhone.length > 0 ? trimmedPhone : null }),
          part_time_department_ids: sanitizedPartTimeIds,
          position: trimmedPosition.length > 0 ? trimmedPosition : null,
          version: employeeDetail.version,
        },
      })
      if (res.status === 200) {
        onUpdated(res.data)
      }
    } catch (error) {
      if (error instanceof ApiError && error.code === ErrorCode.VALIDATION_FAILED) {
        const mapped = applyServerValidationErrors(error, form.setError, {
          allowedFields: [
            'account.login',
            'account.username',
            'account.display_name',
            'account.email',
            'employee_no',
            'display_name',
            'phone',
            'primary_department_id',
            'part_time_department_ids',
            'position',
          ],
        })
        if (mapped.appliedCount > 0 && mapped.unmatchedMessages.length === 0) {
          return
        }
        if (mapped.unmatchedMessages[0]) {
          setSubmitError(mapped.unmatchedMessages[0])
          return
        }
      }

      const resolved = resolveEmployeeActionError(error)
      if (resolved === null) {
        return
      }
      if (resolved.shouldRefreshList) {
        onConflictRefresh(resolved.message)
        return
      }
      setSubmitError(resolved.message)
    }
  })

  const isInitialLoading = editingEmployeeId !== null && detailQuery.isPending

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open && !isPending) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[760px]">
          <Modal.CloseTrigger />
          <Modal.Header className="border-b border-separator pb-3">
            <Modal.Heading className="flex items-center gap-2 text-base font-semibold text-foreground">
              <UserPlus className="size-4 shrink-0 text-accent" aria-hidden="true" />
              {target?.mode === 'create' ? '新建员工' : '编辑员工'}
            </Modal.Heading>
          </Modal.Header>

          <Modal.Body className="py-3">
            {isInitialLoading ? (
              <div className="flex min-h-56 flex-col items-center justify-center gap-3">
                <Spinner size="md" />
                <p className="text-sm text-muted">正在读取员工资料…</p>
              </div>
            ) : (
              <form id="employee-form" onSubmit={(e) => void handleSubmit(e)} className="flex flex-col gap-4">
                {submitError !== null ? (
                  <Alert status="danger" role="alert">
                    <Alert.Indicator />
                    <Alert.Content>
                      <Alert.Description>{submitError}</Alert.Description>
                    </Alert.Content>
                  </Alert>
                ) : null}

                {target?.mode === 'create' ? (
                  <div className="flex flex-col gap-3 rounded-md border border-separator bg-surface-secondary p-3.5">
                    <ProRadioGroup
                      label="平台账号方式"
                      orientation="horizontal"
                      value={watchedAccountMode}
                      disabled={isPending}
                      options={[
                        { value: 'new', label: '新建平台账号' },
                        { value: 'existing', label: '关联已有账号' },
                      ]}
                      onChange={(nextMode) => {
                        form.setValue('accountMode', nextMode as 'existing' | 'new')
                        form.clearErrors('account')
                      }}
                    />

                    {watchedAccountMode === 'existing' ? (
                      <FormField
                        label="已有账号用户名或邮箱"
                        htmlFor="emp-account-login"
                        required
                        description="输入已有平台账号的准确用户名或邮箱（不作模糊搜索）"
                        error={form.formState.errors.account?.login?.message}
                      >
                        <Input
                          id="emp-account-login"
                          placeholder="如 chenjing 或 chenjing@example.com"
                          disabled={isPending}
                          aria-invalid={Boolean(form.formState.errors.account?.login) || undefined}
                          {...form.register('account.login')}
                        />
                      </FormField>
                    ) : (
                      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                        <FormField
                          label="新建登录用户名"
                          htmlFor="emp-account-username"
                          required
                          error={form.formState.errors.account?.username?.message}
                        >
                          <Input
                            id="emp-account-username"
                            placeholder="3–32 位字母/数字/下划线"
                            disabled={isPending}
                            aria-invalid={Boolean(form.formState.errors.account?.username) || undefined}
                            {...form.register('account.username')}
                          />
                        </FormField>

                        <FormField
                          label="账号邮箱"
                          htmlFor="emp-account-email"
                          required
                          error={form.formState.errors.account?.email?.message}
                        >
                          <Input
                            id="emp-account-email"
                            type="email"
                            placeholder="user@example.com"
                            disabled={isPending}
                            aria-invalid={Boolean(form.formState.errors.account?.email) || undefined}
                            {...form.register('account.email')}
                          />
                        </FormField>

                        <FormField
                          label="平台账号姓名"
                          htmlFor="emp-account-display-name"
                          description="选填，留空默认与员工姓名一致"
                          error={form.formState.errors.account?.display_name?.message}
                          className="sm:col-span-2"
                        >
                          <Input
                            id="emp-account-display-name"
                            placeholder="选填，默认同员工姓名"
                            disabled={isPending}
                            {...form.register('account.display_name')}
                          />
                        </FormField>
                      </div>
                    )}
                  </div>
                ) : null}

                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                  <FormField label="工号" htmlFor="emp-no" required error={form.formState.errors.employee_no?.message}>
                    <Input
                      id="emp-no"
                      placeholder="如 EMP001"
                      disabled={isPending}
                      aria-invalid={Boolean(form.formState.errors.employee_no) || undefined}
                      className="font-mono"
                      {...form.register('employee_no')}
                    />
                  </FormField>

                  <FormField
                    label="姓名"
                    htmlFor="emp-display-name"
                    required
                    error={form.formState.errors.display_name?.message}
                  >
                    <Input
                      id="emp-display-name"
                      placeholder="请输入员工姓名"
                      disabled={isPending}
                      aria-invalid={Boolean(form.formState.errors.display_name) || undefined}
                      {...form.register('display_name')}
                    />
                  </FormField>
                </div>

                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                  <FormField
                    label="手机号"
                    htmlFor="emp-phone"
                    description={
                      isPhoneDisabledOnEdit ? '当前无该员工手机号明文权限，手机号输入已禁用' : '选填，11 位大陆手机号'
                    }
                    error={form.formState.errors.phone?.message}
                  >
                    <Input
                      id="emp-phone"
                      placeholder={isPhoneDisabledOnEdit ? '无明文权限不可修改' : '如 13800008001'}
                      disabled={isPending || isPhoneDisabledOnEdit}
                      aria-invalid={Boolean(form.formState.errors.phone) || undefined}
                      className="font-mono tabular-nums"
                      {...form.register('phone')}
                    />
                  </FormField>

                  <FormField label="岗位" htmlFor="emp-position" error={form.formState.errors.position?.message}>
                    <Input
                      id="emp-position"
                      placeholder="选填，如 销售经理"
                      disabled={isPending}
                      {...form.register('position')}
                    />
                  </FormField>
                </div>

                {target?.mode === 'create' ? (
                  <FormField
                    label="主部门"
                    htmlFor="emp-primary-dept"
                    required
                    error={form.formState.errors.primary_department_id?.message}
                  >
                    <ProSelect
                      id="emp-primary-dept"
                      aria-label="主部门"
                      disabled={isPending}
                      isInvalid={Boolean(form.formState.errors.primary_department_id)}
                      placeholder="请选择主部门"
                      value={watchedPrimaryDeptId}
                      onChange={(nextPrimary) => {
                        form.setValue('primary_department_id', nextPrimary, { shouldDirty: true })
                        form.clearErrors('primary_department_id')
                        if (watchedPartTimeDeptIds.includes(nextPrimary)) {
                          form.setValue(
                            'part_time_department_ids',
                            watchedPartTimeDeptIds.filter((id) => id !== nextPrimary),
                          )
                        }
                      }}
                      options={departmentChoices.map((dept) => {
                        const indent = dept.depth > 0 ? `${'　'.repeat(dept.depth)}└ ` : ''
                        return {
                          value: dept.department_id,
                          label: `${indent}${dept.name}`,
                          disabled: !dept.selectable,
                        }
                      })}
                    />
                  </FormField>
                ) : employeeDetail ? (
                  <div className="rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted">
                    当前主部门：
                    <span className="font-medium text-foreground">{employeeDetail.primary_department.name}</span>
                    （如需调整主部门请使用「调岗」功能）
                  </div>
                ) : null}

                <FormField
                  label="兼职部门"
                  description="可多选，不可包含主部门"
                  error={form.formState.errors.part_time_department_ids?.message}
                >
                  <div
                    role="group"
                    aria-label="兼职部门选择"
                    className="flex max-h-44 flex-col gap-1.5 overflow-y-auto overscroll-contain rounded-md border border-separator bg-surface-secondary p-2.5"
                  >
                    {departmentChoices.map((dept) => {
                      const isPrimary = dept.department_id === watchedPrimaryDeptId
                      const checked = !isPrimary && watchedPartTimeDeptIds.includes(dept.department_id)
                      return (
                        <div key={dept.department_id} style={{ paddingLeft: `${String(dept.depth * 14)}px` }}>
                          <Checkbox
                            isSelected={checked}
                            isDisabled={isPending || isPrimary}
                            onChange={(next) => {
                              togglePartTimeDept(dept.department_id, next)
                            }}
                          >
                            <Checkbox.Content className="text-xs text-foreground">
                              <Checkbox.Control>
                                <Checkbox.Indicator />
                              </Checkbox.Control>
                              <span>
                                {dept.name}
                                {isPrimary ? '（当前主部门）' : ''}
                              </span>
                            </Checkbox.Content>
                          </Checkbox>
                        </div>
                      )
                    })}
                  </div>
                </FormField>
              </form>
            )}
          </Modal.Body>

          <Modal.Footer className="flex justify-end gap-2 border-t border-separator pt-3">
            <Button type="button" size="sm" variant="outline" isDisabled={isPending} onPress={onClose}>
              取消
            </Button>
            {!isInitialLoading ? (
              <Button type="submit" form="employee-form" size="sm" variant="primary" isPending={isPending}>
                {target?.mode === 'create' ? '创建员工' : '保存修改'}
              </Button>
            ) : null}
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
