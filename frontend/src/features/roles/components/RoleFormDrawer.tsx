import { Alert, Button, Checkbox, Description, Drawer, Input, Label, Radio, RadioGroup, Spinner } from '@heroui/react'
import { KeyRound } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { useForm, useWatch } from 'react-hook-form'
import { useStore } from 'zustand'

import {
  ErrorCode,
  FieldPolicyLevel,
  TenantDataScopeType,
  type RoleDetail,
  type RoleFieldDenyItem,
  type RoleFieldPolicyItem,
} from '@/api/generated/model'
import { applyServerValidationErrors, FormField, hasPermission, ProChip, ProSelect } from '@/components/common'
import { flattenDepartmentTree } from '@/features/org'
import { DATA_SCOPE_OPTIONS, FIELD_POLICY_LEVEL_LABELS, ROLE_PERMISSIONS } from '@/features/roles/constants'
import {
  useAssignableRolesQuery,
  useCreateRole,
  useFieldCatalogQuery,
  usePermissionCatalogQuery,
  useRoleDetailQuery,
  useRolesDepartmentTreeQuery,
  useUpdateRole,
} from '@/features/roles/hooks'
import { collectSelfAndDescendantRoleIds, resolveRoleActionError } from '@/features/roles/utils/role-helpers'
import { ApiError } from '@/lib/api-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export type RoleDrawerTarget = { mode: 'create' } | { mode: 'edit'; roleId: string }

interface RoleFormValues {
  code: string
  name: string
  description: string
  parent_role_id: string
  permission_codes: string[]
  data_scope_type: TenantDataScopeType
  custom_department_ids: string[]
  field_levels: Record<string, FieldPolicyLevel>
  deny_permission_codes: string[]
  field_denies: Record<string, '' | 'plain' | 'mask'>
}

export interface RoleFormDrawerProps {
  target: RoleDrawerTarget | null
  sessionManager?: SessionManager
  onClose: () => void
  onSaved: (mode: 'create' | 'edit', role: RoleDetail) => void
  onConflictRefresh: (message: string) => void
}

export function RoleFormDrawer({
  target,
  sessionManager = defaultSessionManager,
  onClose,
  onSaved,
  onConflictRefresh,
}: RoleFormDrawerProps) {
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canCreate = hasPermission(permissions, ROLE_PERMISSIONS.create)
  const canUpdate = hasPermission(permissions, ROLE_PERMISSIONS.update)

  const editingRoleId = target?.mode === 'edit' ? target.roleId : null
  const isOpen = target !== null

  const detailQuery = useRoleDetailQuery(editingRoleId, sessionManager, { enabled: editingRoleId !== null })
  const permCatalogQuery = usePermissionCatalogQuery(sessionManager, { enabled: isOpen })
  const fieldCatalogQuery = useFieldCatalogQuery(sessionManager, { enabled: isOpen })
  const allRolesQuery = useAssignableRolesQuery(sessionManager, { enabled: isOpen })

  const createMutation = useCreateRole()
  const updateMutation = useUpdateRole()

  const [submitError, setSubmitError] = useState<string | null>(null)

  const form = useForm<RoleFormValues>({
    defaultValues: {
      code: '',
      name: '',
      description: '',
      parent_role_id: '',
      permission_codes: [],
      data_scope_type: TenantDataScopeType.department_and_below,
      custom_department_ids: [],
      field_levels: {},
      deny_permission_codes: [],
      field_denies: {},
    },
  })

  const watchedScopeType = useWatch({ control: form.control, name: 'data_scope_type' })
  const watchedPermissions = useWatch({ control: form.control, name: 'permission_codes' })
  const watchedParentRoleId = useWatch({ control: form.control, name: 'parent_role_id' })
  const watchedCustomDepts = useWatch({ control: form.control, name: 'custom_department_ids' })
  const watchedFieldLevels = useWatch({ control: form.control, name: 'field_levels' })
  const watchedDenyPermissions = useWatch({ control: form.control, name: 'deny_permission_codes' })
  const watchedFieldDenies = useWatch({ control: form.control, name: 'field_denies' })

  const deptTreeQuery = useRolesDepartmentTreeQuery(sessionManager, {
    enabled: isOpen && watchedScopeType === TenantDataScopeType.custom_departments,
  })

  const roleDetail = detailQuery.data?.status === 200 ? detailQuery.data.data : null
  const permGroups = useMemo(
    () => (permCatalogQuery.data?.status === 200 ? permCatalogQuery.data.data : []),
    [permCatalogQuery.data],
  )
  const fieldCatalog = useMemo(
    () => (fieldCatalogQuery.data?.status === 200 ? fieldCatalogQuery.data.data : []),
    [fieldCatalogQuery.data],
  )
  const allRoles = useMemo(
    () => (allRolesQuery.data?.status === 200 ? allRolesQuery.data.data.items : []),
    [allRolesQuery.data],
  )
  const flatDepartments = useMemo(() => {
    const root = deptTreeQuery.data?.status === 200 ? deptTreeQuery.data.data.root : null
    return root ? flattenDepartmentTree(root) : []
  }, [deptTreeQuery.data])

  const blockedParentIds = useMemo(
    () => collectSelfAndDescendantRoleIds(allRoles, editingRoleId),
    [allRoles, editingRoleId],
  )
  const availableParentRoles = useMemo(
    () => allRoles.filter((item) => !blockedParentIds.has(item.role_id)),
    [allRoles, blockedParentIds],
  )

  useEffect(() => {
    if (target === null) {
      return
    }

    const defaultLevels: Record<string, FieldPolicyLevel> = {}
    for (const item of fieldCatalog) {
      defaultLevels[item.field_key] = item.levels.includes(FieldPolicyLevel.mask)
        ? FieldPolicyLevel.mask
        : (item.levels[0] ?? FieldPolicyLevel.hide)
    }

    if (target.mode === 'create') {
      form.reset({
        code: '',
        name: '',
        description: '',
        parent_role_id: '',
        permission_codes: [],
        data_scope_type: TenantDataScopeType.department_and_below,
        custom_department_ids: [],
        field_levels: defaultLevels,
        deny_permission_codes: [],
        field_denies: {},
      })
      return
    }

    if (roleDetail) {
      const mergedLevels: Record<string, FieldPolicyLevel> = { ...defaultLevels }
      for (const policy of roleDetail.field_policies) {
        mergedLevels[policy.field_key] = policy.level
      }
      const mappedFieldDenies: Record<string, '' | 'plain' | 'mask'> = {}
      for (const denyItem of roleDetail.field_denies ?? []) {
        if (denyItem.denied_level === FieldPolicyLevel.plain || denyItem.denied_level === FieldPolicyLevel.mask) {
          mappedFieldDenies[denyItem.field_key] = denyItem.denied_level
        }
      }
      form.reset({
        code: roleDetail.code,
        name: roleDetail.name,
        description: roleDetail.description ?? '',
        parent_role_id: roleDetail.parent_role?.role_id ?? '',
        permission_codes: [...roleDetail.permission_codes],
        data_scope_type: roleDetail.data_scope.type,
        custom_department_ids: [...(roleDetail.data_scope.department_ids ?? [])],
        field_levels: mergedLevels,
        deny_permission_codes: [...(roleDetail.deny_permission_codes ?? [])],
        field_denies: mappedFieldDenies,
      })
    }
  }, [fieldCatalog, form, roleDetail, target])

  const isBuiltinReadOnly = Boolean(roleDetail?.builtin)
  const canSubmitMode = target?.mode === 'create' ? canCreate : canUpdate && !isBuiltinReadOnly
  const isReadOnly = !canSubmitMode
  const isPending = createMutation.isPending || updateMutation.isPending

  const togglePermissionCode = (code: string, checked: boolean) => {
    const current = new Set(watchedPermissions)
    if (checked) {
      current.add(code)
      if (watchedDenyPermissions.includes(code)) {
        form.setValue(
          'deny_permission_codes',
          watchedDenyPermissions.filter((c) => c !== code),
          { shouldDirty: true },
        )
      }
    } else {
      current.delete(code)
    }
    form.setValue('permission_codes', Array.from(current), { shouldDirty: true })
  }

  const toggleDenyPermissionCode = (code: string, checked: boolean) => {
    const current = new Set(watchedDenyPermissions)
    if (checked) {
      current.add(code)
      if (watchedPermissions.includes(code)) {
        form.setValue(
          'permission_codes',
          watchedPermissions.filter((c) => c !== code),
          { shouldDirty: true },
        )
      }
    } else {
      current.delete(code)
    }
    form.setValue('deny_permission_codes', Array.from(current), { shouldDirty: true })
  }

  const toggleCustomDepartment = (deptId: string, checked: boolean) => {
    const current = new Set(watchedCustomDepts)
    if (checked) {
      current.add(deptId)
    } else {
      current.delete(deptId)
    }
    form.setValue('custom_department_ids', Array.from(current), { shouldDirty: true })
    form.clearErrors('custom_department_ids')
  }

  const handleSubmit = form.handleSubmit(async (values) => {
    if (!target || isReadOnly) {
      return
    }
    setSubmitError(null)

    const trimmedCode = values.code.trim()
    const trimmedName = values.name.trim()
    const trimmedDesc = values.description.trim()

    if (target.mode === 'create') {
      if (!/^[a-z][a-z0-9_]{1,31}$/.test(trimmedCode)) {
        form.setError('code', {
          type: 'manual',
          message: '角色编码须以小写字母开头，由 2–32 位小写字母、数字或下划线组成',
        })
        return
      }
    }

    if (trimmedName.length === 0 || trimmedName.length > 64) {
      form.setError('name', { type: 'manual', message: '请输入 1–64 个字符的角色名称' })
      return
    }

    if (
      values.data_scope_type === TenantDataScopeType.custom_departments &&
      values.custom_department_ids.length === 0
    ) {
      form.setError('custom_department_ids', { type: 'manual', message: '指定部门范围至少需要选择一个部门' })
      return
    }

    const dataScopePayload =
      values.data_scope_type === TenantDataScopeType.custom_departments
        ? {
            type: TenantDataScopeType.custom_departments,
            department_ids: values.custom_department_ids,
          }
        : {
            type: values.data_scope_type,
          }

    const fieldPoliciesPayload: RoleFieldPolicyItem[] = fieldCatalog.map((item) => ({
      field_key: item.field_key,
      level: values.field_levels[item.field_key] ?? FieldPolicyLevel.mask,
    }))

    const fieldDeniesPayload: RoleFieldDenyItem[] = Object.entries(values.field_denies)
      .filter((entry): entry is [string, 'plain' | 'mask'] => entry[1] === 'plain' || entry[1] === 'mask')
      .map(([field_key, denied_level]) => ({
        field_key,
        denied_level,
      }))

    try {
      if (target.mode === 'create') {
        const res = await createMutation.mutateAsync({
          data: {
            code: trimmedCode,
            name: trimmedName,
            description: trimmedDesc.length > 0 ? trimmedDesc : null,
            parent_role_id: values.parent_role_id || null,
            permission_codes: values.permission_codes,
            data_scope: dataScopePayload,
            field_policies: fieldPoliciesPayload,
            deny_permission_codes: values.deny_permission_codes,
            field_denies: fieldDeniesPayload,
          },
        })
        if (res.status === 201) {
          onSaved('create', res.data)
        }
        return
      }

      if (!roleDetail) {
        return
      }

      const res = await updateMutation.mutateAsync({
        roleId: roleDetail.role_id,
        data: {
          name: trimmedName,
          description: trimmedDesc.length > 0 ? trimmedDesc : null,
          parent_role_id: values.parent_role_id || null,
          permission_codes: values.permission_codes,
          data_scope: dataScopePayload,
          field_policies: fieldPoliciesPayload,
          deny_permission_codes: values.deny_permission_codes,
          field_denies: fieldDeniesPayload,
          version: roleDetail.version,
        },
      })
      if (res.status === 200) {
        onSaved('edit', res.data)
      }
    } catch (error) {
      if (error instanceof ApiError && error.code === ErrorCode.VALIDATION_FAILED) {
        const mapped = applyServerValidationErrors(error, form.setError, {
          allowedFields: ['code', 'name', 'description', 'parent_role_id', 'permission_codes', 'custom_department_ids'],
          fieldMap: {
            'data_scope.department_ids': 'custom_department_ids',
            data_scope: 'custom_department_ids',
          },
        })
        if (mapped.appliedCount > 0 && mapped.unmatchedMessages.length === 0) {
          return
        }
        if (mapped.unmatchedMessages[0]) {
          setSubmitError(mapped.unmatchedMessages[0])
          return
        }
      }

      const resolved = resolveRoleActionError(error)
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

  const isInitialLoading = editingRoleId !== null && detailQuery.isPending

  return (
    <Drawer.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open && !isPending) {
          onClose()
        }
      }}
    >
      <Drawer.Content placement="right" className="max-w-[580px]">
        <Drawer.Dialog>
          <Drawer.CloseTrigger />
          <Drawer.Header>
            <Drawer.Heading className="flex items-center gap-2 text-base font-semibold text-foreground">
              <KeyRound className="size-4 text-accent" aria-hidden="true" />
              {target?.mode === 'create' ? '新建角色' : isBuiltinReadOnly ? '查看内置角色' : '编辑角色'}
              {isBuiltinReadOnly ? <ProChip tone="accent">系统内置</ProChip> : null}
            </Drawer.Heading>
          </Drawer.Header>

          <Drawer.Body>
            {isInitialLoading ? (
              <div className="flex min-h-56 flex-col items-center justify-center gap-3">
                <Spinner size="md" />
                <p className="text-sm text-muted">正在加载角色详情…</p>
              </div>
            ) : detailQuery.isError ? (
              <Alert status="danger" role="alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>加载角色详情失败</Alert.Title>
                  <Alert.Description>无法读取该角色配置，请关闭后刷新列表重试。</Alert.Description>
                </Alert.Content>
              </Alert>
            ) : (
              <form id="role-form" onSubmit={(e) => void handleSubmit(e)} className="flex flex-col gap-5">
                {isBuiltinReadOnly ? (
                  <Alert status="accent" role="status">
                    <Alert.Indicator />
                    <Alert.Content>
                      <Alert.Title>系统内置角色只读</Alert.Title>
                      <Alert.Description>
                        内置「租户管理员」角色拥有当前套餐全部权限与全租户数据范围，不允许修改或删除。
                      </Alert.Description>
                    </Alert.Content>
                  </Alert>
                ) : null}

                {submitError !== null ? (
                  <Alert status="danger" role="alert">
                    <Alert.Indicator />
                    <Alert.Content>
                      <Alert.Description>{submitError}</Alert.Description>
                    </Alert.Content>
                  </Alert>
                ) : null}

                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                  <FormField
                    label="角色编码"
                    htmlFor="role-code"
                    required={target?.mode === 'create'}
                    description={target?.mode === 'create' ? '创建后不可修改（如 dept_manager）' : '角色编码不可修改'}
                    error={form.formState.errors.code?.message}
                  >
                    <Input
                      id="role-code"
                      placeholder="如 dept_manager"
                      disabled={target?.mode !== 'create' || isReadOnly || isPending}
                      aria-invalid={Boolean(form.formState.errors.code) || undefined}
                      className="font-mono"
                      {...form.register('code')}
                    />
                  </FormField>

                  <FormField
                    label="角色名称"
                    htmlFor="role-name"
                    required={!isReadOnly}
                    error={form.formState.errors.name?.message}
                  >
                    <Input
                      id="role-name"
                      placeholder="请输入角色名称"
                      disabled={isReadOnly || isPending}
                      aria-invalid={Boolean(form.formState.errors.name) || undefined}
                      {...form.register('name')}
                    />
                  </FormField>
                </div>

                <FormField
                  label="角色说明"
                  htmlFor="role-description"
                  error={form.formState.errors.description?.message}
                >
                  <Input
                    id="role-description"
                    placeholder="选填，描述角色适用职责范围"
                    disabled={isReadOnly || isPending}
                    {...form.register('description')}
                  />
                </FormField>

                <FormField
                  label="上级继承角色"
                  htmlFor="role-parent"
                  description="仅继承上级角色的功能权限码（已自动排除自身与下级角色）"
                  error={form.formState.errors.parent_role_id?.message}
                >
                  <ProSelect
                    id="role-parent"
                    aria-label="上级继承角色"
                    disabled={isReadOnly || isPending}
                    isInvalid={Boolean(form.formState.errors.parent_role_id)}
                    value={watchedParentRoleId}
                    onChange={(nextValue) => {
                      form.setValue('parent_role_id', nextValue, { shouldDirty: true })
                      form.clearErrors('parent_role_id')
                    }}
                    options={[
                      { value: '', label: '不继承上级角色' },
                      ...availableParentRoles.map((parentOption) => ({
                        value: parentOption.role_id,
                        label: `${parentOption.name}（${parentOption.code}）`,
                      })),
                    ]}
                  />
                </FormField>

                <div className="flex flex-col gap-2">
                  <span className="text-xs font-semibold text-foreground">功能权限码（当前套餐可用）</span>
                  {permCatalogQuery.isPending ? (
                    <div className="flex items-center gap-2 py-3 text-xs text-muted">
                      <Spinner size="sm" />
                      <span>正在加载权限目录…</span>
                    </div>
                  ) : permGroups.length === 0 ? (
                    <p className="text-xs text-muted">当前套餐暂无可分配权限码</p>
                  ) : (
                    <div className="flex flex-col gap-3 rounded-md border border-separator bg-surface-secondary p-3">
                      {permGroups.map((group) => (
                        <div key={group.module} className="flex flex-col gap-2">
                          <span className="text-xs font-semibold text-foreground">{group.module_title}</span>
                          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                            {group.permissions.map((perm) => {
                              const checked = watchedPermissions.includes(perm.code)
                              return (
                                <Checkbox
                                  key={perm.code}
                                  isSelected={checked}
                                  isDisabled={isReadOnly || isPending}
                                  onChange={(next) => {
                                    togglePermissionCode(perm.code, next)
                                  }}
                                >
                                  <Checkbox.Content className="text-xs text-foreground">
                                    <Checkbox.Control>
                                      <Checkbox.Indicator />
                                    </Checkbox.Control>
                                    <span>{perm.title}</span>
                                  </Checkbox.Content>
                                </Checkbox>
                              )
                            })}
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>

                <div className="flex flex-col gap-2">
                  <RadioGroup
                    value={watchedScopeType}
                    isDisabled={isReadOnly || isPending}
                    onChange={(nextValue) => {
                      form.setValue('data_scope_type', nextValue as TenantDataScopeType, { shouldDirty: true })
                    }}
                  >
                    <Label className="text-xs font-semibold text-foreground">数据范围</Label>
                    <div className="flex flex-col gap-1.5 rounded-md border border-separator bg-surface p-2.5">
                      {DATA_SCOPE_OPTIONS.map((scopeOpt) => (
                        <Radio
                          key={scopeOpt.value}
                          value={scopeOpt.value}
                          className="rounded-md px-2 py-1.5 data-[selected=true]:bg-accent-soft"
                        >
                          <Radio.Control>
                            <Radio.Indicator />
                          </Radio.Control>
                          <Radio.Content>
                            <Label className="text-xs font-medium text-foreground">{scopeOpt.label}</Label>
                            <Description className="text-[11px] text-muted">{scopeOpt.description}</Description>
                          </Radio.Content>
                        </Radio>
                      ))}
                    </div>
                  </RadioGroup>

                  {watchedScopeType === TenantDataScopeType.custom_departments ? (
                    <FormField
                      label="勾选指定部门"
                      required={!isReadOnly}
                      error={form.formState.errors.custom_department_ids?.message}
                    >
                      {deptTreeQuery.isPending ? (
                        <div className="flex items-center gap-2 py-2 text-xs text-muted">
                          <Spinner size="sm" />
                          <span>正在加载部门树…</span>
                        </div>
                      ) : (
                        <div
                          role="group"
                          aria-label="指定部门多选树"
                          className="flex max-h-52 flex-col gap-1.5 overflow-y-auto rounded-md border border-separator bg-surface-secondary p-2.5"
                        >
                          {flatDepartments.map((entry) => {
                            const checked = watchedCustomDepts.includes(entry.node.department_id)
                            return (
                              <div
                                key={entry.node.department_id}
                                style={{ paddingLeft: `${String(entry.depth * 16)}px` }}
                              >
                                <Checkbox
                                  isSelected={checked}
                                  isDisabled={isReadOnly || isPending}
                                  onChange={(next) => {
                                    toggleCustomDepartment(entry.node.department_id, next)
                                  }}
                                >
                                  <Checkbox.Content className="text-xs text-foreground">
                                    <Checkbox.Control>
                                      <Checkbox.Indicator />
                                    </Checkbox.Control>
                                    <span>{entry.node.name}</span>
                                  </Checkbox.Content>
                                </Checkbox>
                              </div>
                            )
                          })}
                        </div>
                      )}
                    </FormField>
                  ) : null}
                </div>

                <div className="flex flex-col gap-2">
                  <span className="text-xs font-semibold text-foreground">敏感字段可见策略</span>
                  {fieldCatalog.map((fieldItem) => {
                    const currentLevel = watchedFieldLevels[fieldItem.field_key] ?? FieldPolicyLevel.mask
                    return (
                      <div
                        key={fieldItem.field_key}
                        className="rounded-md border border-separator bg-surface-secondary p-3"
                      >
                        <RadioGroup
                          orientation="horizontal"
                          value={currentLevel}
                          isDisabled={isReadOnly || isPending}
                          onChange={(nextLevel) => {
                            form.setValue(
                              'field_levels',
                              {
                                ...watchedFieldLevels,
                                [fieldItem.field_key]: nextLevel as FieldPolicyLevel,
                              },
                              { shouldDirty: true },
                            )
                          }}
                        >
                          <Label className="text-xs font-medium text-foreground">{fieldItem.title}</Label>
                          <div className="mt-1.5 flex flex-wrap gap-4">
                            {fieldItem.levels.map((lvl) => (
                              <Radio key={lvl} value={lvl}>
                                <Radio.Control>
                                  <Radio.Indicator />
                                </Radio.Control>
                                <Radio.Content>
                                  <Label className="text-xs text-foreground">{FIELD_POLICY_LEVEL_LABELS[lvl]}</Label>
                                </Radio.Content>
                              </Radio>
                            ))}
                          </div>
                        </RadioGroup>
                      </div>
                    )
                  })}
                </div>

                {!isBuiltinReadOnly ? (
                  <div className="flex flex-col gap-2.5" aria-label="角色级拒绝规则">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-xs font-semibold text-foreground">
                        角色级拒绝规则（在该角色生效域内优先于其他允许来源）
                      </span>
                      <ProChip tone="danger">
                        已选{' '}
                        {String(
                          watchedDenyPermissions.length + Object.values(watchedFieldDenies).filter(Boolean).length,
                        )}{' '}
                        项
                      </ProChip>
                    </div>

                    {permGroups.length > 0 ? (
                      <div className="flex flex-col gap-2.5 rounded-md border border-separator bg-surface-secondary p-3">
                        <span className="text-[11px] font-medium text-muted">
                          拒绝权限码（勾选后将自动取消上方同名允许项）
                        </span>
                        {permGroups.map((group) => (
                          <div key={`deny-${group.module}`} className="flex flex-col gap-1.5">
                            <span className="text-xs font-semibold text-foreground">{group.module_title}</span>
                            <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                              {group.permissions.map((perm) => (
                                <Checkbox
                                  key={`deny-${perm.code}`}
                                  isSelected={watchedDenyPermissions.includes(perm.code)}
                                  isDisabled={isReadOnly || isPending}
                                  onChange={(next) => {
                                    toggleDenyPermissionCode(perm.code, next)
                                  }}
                                >
                                  <Checkbox.Content className="text-xs text-foreground">
                                    <Checkbox.Control>
                                      <Checkbox.Indicator />
                                    </Checkbox.Control>
                                    <span>拒绝：{perm.title}</span>
                                  </Checkbox.Content>
                                </Checkbox>
                              ))}
                            </div>
                          </div>
                        ))}
                      </div>
                    ) : null}

                    {fieldCatalog.length > 0 ? (
                      <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface-secondary p-3">
                        <span className="text-[11px] font-medium text-muted">角色级敏感字段压降</span>
                        {fieldCatalog.map((fieldItem) => (
                          <div
                            key={`deny-field-${fieldItem.field_key}`}
                            className="flex items-center justify-between gap-2"
                          >
                            <span className="text-xs text-foreground">{fieldItem.title}</span>
                            <ProSelect
                              aria-label={`角色级拒绝字段：${fieldItem.title}`}
                              size="sm"
                              fullWidth={false}
                              className="w-52"
                              value={watchedFieldDenies[fieldItem.field_key] ?? ''}
                              disabled={isReadOnly || isPending}
                              onChange={(nextValue) => {
                                const val = nextValue as '' | 'plain' | 'mask'
                                form.setValue(
                                  'field_denies',
                                  { ...watchedFieldDenies, [fieldItem.field_key]: val },
                                  { shouldDirty: true },
                                )
                              }}
                              options={[
                                { value: '', label: '不设置拒绝' },
                                { value: 'plain', label: '拒绝明文（压降至脱敏）' },
                                { value: 'mask', label: '拒绝脱敏（压降至隐藏）' },
                              ]}
                            />
                          </div>
                        ))}
                      </div>
                    ) : null}
                  </div>
                ) : null}
              </form>
            )}
          </Drawer.Body>

          <Drawer.Footer className="flex justify-end gap-2 border-t border-separator">
            <Button type="button" size="sm" variant="outline" isDisabled={isPending} onPress={onClose}>
              {isReadOnly ? '关闭' : '取消'}
            </Button>
            {!isReadOnly && !isInitialLoading && !detailQuery.isError ? (
              <Button type="submit" form="role-form" size="sm" variant="primary" isPending={isPending}>
                {target?.mode === 'create' ? '创建角色' : '保存修改'}
              </Button>
            ) : null}
          </Drawer.Footer>
        </Drawer.Dialog>
      </Drawer.Content>
    </Drawer.Backdrop>
  )
}
