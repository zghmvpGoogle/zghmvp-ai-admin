import { Alert, AlertDialog, Button, CloseButton, Drawer, Input, Modal, Spinner, TextArea } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Copy, FileSpreadsheet, Plus, Trash2 } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  TemplateDepartmentMode,
  TemplateItemType,
  type PermissionTemplateItemInput,
  type PermissionTemplateListItem,
} from '@/api/generated/model'
import {
  Can,
  FormField,
  hasPermission,
  ProRowActions,
  ProTable,
  type ProRowActionItem,
  type ProTableColumn,
} from '@/components/common'
import { GRANT_PERMISSIONS, GRANTS_PAGE_SIZE_OPTIONS } from '@/features/grants/constants'
import {
  getGetPermissionTemplateQueryKey,
  getListPermissionTemplatesQueryKey,
  useApplyPermissionTemplate,
  useCopyEmployeePermissions,
  useCreatePermissionTemplate,
  useDeletePermissionTemplate,
  useGrantsDepartmentTreeQuery,
  useGrantsEmployeesQuery,
  useGrantsRolesQuery,
  useGrantsUserGroupsQuery,
  usePermissionTemplateDetailQuery,
  usePermissionTemplatesQuery,
  useUpdatePermissionTemplate,
} from '@/features/grants/hooks'
import { resolveGrantError, type GrantsPagedSearchParams } from '@/features/grants/utils/grant-helpers'
import { flattenDepartmentTree } from '@/features/org'
import { formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface PermissionTemplatesPageProps {
  search: GrantsPagedSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: GrantsPagedSearchParams) => void
}

type EditorTarget = { mode: 'create' } | { mode: 'edit'; templateId: string }

interface DraftTemplateItem {
  key: string
  item_type: TemplateItemType
  role_id: string
  department_mode: TemplateDepartmentMode
  department_id: string
  group_id: string
}

let draftSeq = 1
function createEmptyItem(): DraftTemplateItem {
  draftSeq += 1
  return {
    key: `item-${String(draftSeq)}`,
    item_type: TemplateItemType.role,
    role_id: '',
    department_mode: TemplateDepartmentMode.target_primary,
    department_id: '',
    group_id: '',
  }
}

export function PermissionTemplatesPage({
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
}: PermissionTemplatesPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canUpdate = hasPermission(permissions, GRANT_PERMISSIONS.templateUpdate)
  const canApply = hasPermission(permissions, GRANT_PERMISSIONS.templateApply)

  const [editorTarget, setEditorTarget] = useState<EditorTarget | null>(null)
  const [applyTarget, setApplyTarget] = useState<PermissionTemplateListItem | null>(null)
  const [isCopyOpen, setIsCopyOpen] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<PermissionTemplateListItem | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  // Editor state (null 表示尚未编辑，直接取 detail 初始值，避免 effect 内 setState)
  const [draftCode, setDraftCode] = useState<string | null>(null)
  const [draftName, setDraftName] = useState<string | null>(null)
  const [draftDescription, setDraftDescription] = useState<string | null>(null)
  const [customDraftItems, setCustomDraftItems] = useState<DraftTemplateItem[] | null>(null)
  const [editorError, setEditorError] = useState<string | null>(null)

  // Apply / Copy modal state
  const [applyEmployeeId, setApplyEmployeeId] = useState('')
  const [applyError, setApplyError] = useState<string | null>(null)
  const [copySourceId, setCopySourceId] = useState('')
  const [copyTargetId, setCopyTargetId] = useState('')
  const [copyError, setCopyError] = useState<string | null>(null)

  const listQuery = usePermissionTemplatesQuery({ page: search.page, page_size: search.page_size }, sessionManager)
  const editingTemplateId = editorTarget?.mode === 'edit' ? editorTarget.templateId : null
  const detailQuery = usePermissionTemplateDetailQuery(editingTemplateId, sessionManager, {
    enabled: editingTemplateId !== null,
  })
  const detail = detailQuery.data?.status === 200 ? detailQuery.data.data : null

  const needRefs = editorTarget !== null || applyTarget !== null || isCopyOpen
  const rolesQuery = useGrantsRolesQuery(sessionManager, { enabled: editorTarget !== null })
  const groupsQuery = useGrantsUserGroupsQuery(sessionManager, { enabled: editorTarget !== null })
  const deptTreeQuery = useGrantsDepartmentTreeQuery(sessionManager, { enabled: editorTarget !== null })
  const employeesQuery = useGrantsEmployeesQuery(sessionManager, { enabled: needRefs })

  const createMutation = useCreatePermissionTemplate()
  const updateMutation = useUpdatePermissionTemplate()
  const deleteMutation = useDeletePermissionTemplate()
  const applyMutation = useApplyPermissionTemplate()
  const copyMutation = useCopyEmployeePermissions()

  const roles = useMemo(
    () => (rolesQuery.data?.status === 200 ? rolesQuery.data.data.items.filter((r) => r.code !== 'tenant_admin') : []),
    [rolesQuery.data],
  )
  const groups = useMemo(
    () => (groupsQuery.data?.status === 200 ? groupsQuery.data.data.items : []),
    [groupsQuery.data],
  )
  const flatDepartments = useMemo(() => {
    const root = deptTreeQuery.data?.status === 200 ? deptTreeQuery.data.data.root : null
    return root ? flattenDepartmentTree(root) : []
  }, [deptTreeQuery.data])
  const employees = useMemo(
    () => (employeesQuery.data?.status === 200 ? employeesQuery.data.data.items : []),
    [employeesQuery.data],
  )
  const departmentNameById = useMemo(
    () => new Map(flatDepartments.map((e) => [e.node.department_id, e.node.name])),
    [flatDepartments],
  )
  const employeeNameById = useMemo(() => new Map(employees.map((e) => [e.employee_id, e.display_name])), [employees])

  const code = draftCode ?? (editorTarget?.mode === 'edit' ? (detail?.code ?? '') : '')
  const name = draftName ?? (editorTarget?.mode === 'edit' ? (detail?.name ?? '') : '')
  const description = draftDescription ?? (editorTarget?.mode === 'edit' ? (detail?.description ?? '') : '')
  const draftItems = useMemo<DraftTemplateItem[]>(() => {
    if (customDraftItems !== null) {
      return customDraftItems
    }
    if (editorTarget?.mode === 'edit' && detail && detail.items.length > 0) {
      return detail.items.map((item) => ({
        key: item.item_id,
        item_type: item.item_type,
        role_id: item.role?.role_id ?? '',
        department_mode: item.department_mode ?? TemplateDepartmentMode.target_primary,
        department_id: item.department?.department_id ?? '',
        group_id: item.group?.group_id ?? '',
      }))
    }
    return [createEmptyItem()]
  }, [customDraftItems, detail, editorTarget?.mode])

  const updateDraftItems = (updater: (prev: DraftTemplateItem[]) => DraftTemplateItem[]) => {
    setCustomDraftItems((prev) => updater(prev ?? draftItems))
  }

  const refreshTemplates = async (templateId?: string) => {
    await queryClient.invalidateQueries({ queryKey: getListPermissionTemplatesQueryKey() })
    if (templateId) {
      await queryClient.invalidateQueries({ queryKey: getGetPermissionTemplateQueryKey(templateId) })
    }
  }

  const openCreate = () => {
    setDraftCode('')
    setDraftName('')
    setDraftDescription('')
    setCustomDraftItems([createEmptyItem()])
    setEditorError(null)
    setEditorTarget({ mode: 'create' })
  }

  const handleSaveTemplate = async () => {
    if (!editorTarget) {
      return
    }
    const trimmedCode = code.trim()
    const trimmedName = name.trim()
    if (editorTarget.mode === 'create' && !/^[a-z][a-z0-9_]{1,63}$/.test(trimmedCode)) {
      setEditorError('模板编码须以小写字母开头，由 2–64 位小写字母、数字或下划线组成')
      return
    }
    if (!trimmedName || trimmedName.length > 64) {
      setEditorError('请输入 1–64 个字符的模板名称')
      return
    }
    if (draftItems.length === 0) {
      setEditorError('模板至少需要包含 1 条角色或用户组条目')
      return
    }

    const payloadItems: PermissionTemplateItemInput[] = []
    for (const item of draftItems) {
      if (item.item_type === TemplateItemType.role) {
        if (!item.role_id) {
          setEditorError('请为每条角色条目选择具体角色')
          return
        }
        if (item.department_mode === TemplateDepartmentMode.fixed && !item.department_id) {
          setEditorError('选择「指定部门」方式时必须指定具体部门')
          return
        }
        payloadItems.push({
          item_type: TemplateItemType.role,
          role_id: item.role_id,
          department_mode: item.department_mode,
          department_id: item.department_mode === TemplateDepartmentMode.fixed ? item.department_id : null,
          group_id: null,
        })
      } else {
        if (!item.group_id) {
          setEditorError('请为每条用户组条目选择具体用户组')
          return
        }
        payloadItems.push({
          item_type: TemplateItemType.group,
          role_id: null,
          department_mode: null,
          department_id: null,
          group_id: item.group_id,
        })
      }
    }

    setEditorError(null)
    try {
      if (editorTarget.mode === 'create') {
        const res = await createMutation.mutateAsync({
          data: {
            code: trimmedCode,
            name: trimmedName,
            description: description.trim() || null,
            items: payloadItems,
          },
        })
        if (res.status === 201) {
          setEditorTarget(null)
          setFeedback({ status: 'success', message: `已创建权限模板「${res.data.name}」` })
          void refreshTemplates(res.data.template_id)
        }
        return
      }
      if (!detail) {
        return
      }
      const res = await updateMutation.mutateAsync({
        templateId: detail.template_id,
        data: {
          name: trimmedName,
          description: description.trim() || null,
          items: payloadItems,
          version: detail.version,
        },
      })
      if (res.status === 200) {
        setEditorTarget(null)
        setFeedback({ status: 'success', message: `已更新权限模板「${res.data.name}」` })
        void refreshTemplates(res.data.template_id)
      }
    } catch (error) {
      const resolved = resolveGrantError(error, { departmentNameById, employeeNameById })
      if (resolved !== null) {
        setEditorError(resolved.message)
      }
    }
  }

  const handleApplyTemplate = async () => {
    if (!applyTarget || !applyEmployeeId) {
      setApplyError('请选择要套用模板的目标员工')
      return
    }
    setApplyError(null)
    try {
      const res = await applyMutation.mutateAsync({
        templateId: applyTarget.template_id,
        data: { employee_id: applyEmployeeId },
      })
      if (res.status === 200) {
        const c = res.data.created
        setApplyTarget(null)
        setApplyEmployeeId('')
        setFeedback({
          status: 'success',
          message: `已套用模板「${applyTarget.name}」：新增角色分配 ${formatNumber(c.role_assignments)} 条、加入用户组 ${formatNumber(c.group_memberships)} 个，跳过已存在 ${formatNumber(res.data.skipped_existing)} 项`,
        })
      }
    } catch (error) {
      const resolved = resolveGrantError(error, { departmentNameById, employeeNameById })
      if (resolved !== null) {
        setApplyError(resolved.message)
      }
    }
  }

  const handleCopyPermissions = async () => {
    if (!copySourceId || !copyTargetId) {
      setCopyError('请选择源员工和目标员工')
      return
    }
    if (copySourceId === copyTargetId) {
      setCopyError('源员工和目标员工不能相同')
      return
    }
    setCopyError(null)
    try {
      const res = await copyMutation.mutateAsync({
        data: { source_employee_id: copySourceId, target_employee_id: copyTargetId },
      })
      if (res.status === 200) {
        const c = res.data.created
        setIsCopyOpen(false)
        setCopySourceId('')
        setCopyTargetId('')
        setFeedback({
          status: 'success',
          message: `已完成权限复制：新增角色 ${formatNumber(c.role_assignments)}、用户组 ${formatNumber(c.group_memberships)}、直接授权 ${formatNumber(c.direct_grants)}、拒绝规则 ${formatNumber(c.deny_rules)}，跳过已存在 ${formatNumber(res.data.skipped_existing)} 项`,
        })
      }
    } catch (error) {
      const resolved = resolveGrantError(error, { departmentNameById, employeeNameById })
      if (resolved !== null) {
        setCopyError(resolved.message)
      }
    }
  }

  const handleDeleteTemplate = async () => {
    if (!deleteTarget) {
      return
    }
    try {
      const res = await deleteMutation.mutateAsync({ templateId: deleteTarget.template_id })
      if (res.status === 204) {
        setFeedback({ status: 'success', message: `已删除权限模板「${deleteTarget.name}」` })
        setDeleteTarget(null)
        void refreshTemplates()
      }
    } catch (error) {
      setDeleteTarget(null)
      const resolved = resolveGrantError(error)
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
      }
    }
  }

  const columns = useMemo<readonly ProTableColumn<PermissionTemplateListItem>[]>(
    () => [
      {
        id: 'code',
        header: '模板编码',
        isRowHeader: true,
        cellClassName: 'font-mono font-medium text-foreground',
        cell: (item) => item.code,
      },
      {
        id: 'name',
        header: '模板名称',
        cellClassName: 'font-medium text-foreground',
        cell: (item) => item.name,
      },
      {
        id: 'item_count',
        header: '条目数',
        cellClassName: 'tabular-nums',
        cell: (item) => `${formatNumber(item.item_count)} 条`,
      },
      {
        id: 'updated_at',
        header: '更新时间',
        cellClassName: 'text-xs text-muted tabular-nums',
        cell: (item) => formatDateTime(item.updated_at),
      },
      {
        id: 'actions',
        header: '操作',
        cell: (item) => {
          const actions: ProRowActionItem[] = []
          if (canApply) {
            actions.push({
              key: 'apply',
              label: '套用给员工',
              onPress: () => {
                setFeedback(null)
                setApplyEmployeeId('')
                setApplyError(null)
                setApplyTarget(item)
              },
            })
          }
          if (canUpdate) {
            actions.push(
              {
                key: 'edit',
                label: '编辑',
                onPress: () => {
                  setFeedback(null)
                  setDraftCode(null)
                  setDraftName(null)
                  setDraftDescription(null)
                  setCustomDraftItems(null)
                  setEditorError(null)
                  setEditorTarget({ mode: 'edit', templateId: item.template_id })
                },
              },
              {
                key: 'delete',
                label: '删除',
                tone: 'danger',
                onPress: () => {
                  setFeedback(null)
                  setDeleteTarget(item)
                },
              },
            )
          }
          return <ProRowActions items={actions} />
        },
      },
    ],
    [canApply, canUpdate],
  )

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const isSaving = createMutation.isPending || updateMutation.isPending

  return (
    <div className="flex flex-col gap-3">
      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭模板提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="权限模板与权限复制"
        description="维护岗位权限模板（角色 + 部门域方式、用户组）一键套用给新员工，或复制同事的长期权限与拒绝规则"
        ariaLabel="权限模板列表"
        minTableWidthClassName="min-w-[780px]"
        columns={columns}
        data={listData?.items ?? []}
        getRowId={(item) => item.template_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 个模板`}
        isLoading={listQuery.isPending}
        loadingText="正在加载权限模板…"
        isFetching={listQuery.isFetching}
        errorMessage={listQuery.isError ? '加载权限模板失败，请重试' : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        secondaryActions={
          <Can permission={GRANT_PERMISSIONS.templateApply}>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onPress={() => {
                setFeedback(null)
                setCopySourceId('')
                setCopyTargetId('')
                setCopyError(null)
                setIsCopyOpen(true)
              }}
            >
              <Copy className="size-3.5" aria-hidden="true" />
              复制同事权限
            </Button>
          </Can>
        }
        primaryActions={
          <Can permission={GRANT_PERMISSIONS.templateUpdate}>
            <Button type="button" size="sm" variant="primary" onPress={openCreate}>
              <Plus className="size-3.5" aria-hidden="true" />
              新建模板
            </Button>
          </Can>
        }
        pagination={{
          page: search.page,
          pageSize: listData?.page_size ?? search.page_size,
          total: listData?.total ?? 0,
          pageSizeOptions: GRANTS_PAGE_SIZE_OPTIONS,
          onChange: (next) => {
            onSearchChange({ page: next.page, page_size: next.page_size })
          },
        }}
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
            <FileSpreadsheet className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无权限模板</p>
          </div>
        }
      />

      <Drawer.Backdrop
        isOpen={editorTarget !== null}
        onOpenChange={(open) => {
          if (!open && !isSaving) {
            setEditorTarget(null)
          }
        }}
      >
        <Drawer.Content placement="right" className="max-w-[600px]">
          <Drawer.Dialog>
            <Drawer.CloseTrigger />
            <Drawer.Header>
              <Drawer.Heading className="flex items-center gap-2 text-base font-semibold text-foreground">
                <FileSpreadsheet className="size-4 text-accent" aria-hidden="true" />
                {editorTarget?.mode === 'create' ? '新建权限模板' : '编辑权限模板'}
              </Drawer.Heading>
            </Drawer.Header>
            <Drawer.Body className="flex flex-col gap-4">
              {editorTarget?.mode === 'edit' && detailQuery.isPending ? (
                <div className="flex items-center justify-center gap-2 py-8 text-xs text-muted">
                  <Spinner size="sm" />
                  <span>正在加载模板详情…</span>
                </div>
              ) : (
                <>
                  {editorError !== null ? (
                    <Alert status="danger" role="alert">
                      <Alert.Indicator />
                      <Alert.Content>
                        <Alert.Description>{editorError}</Alert.Description>
                      </Alert.Content>
                    </Alert>
                  ) : null}

                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <FormField label="模板编码" htmlFor="tpl-code" required={editorTarget?.mode === 'create'}>
                      <Input
                        id="tpl-code"
                        value={code}
                        disabled={editorTarget?.mode === 'edit' || isSaving}
                        placeholder="如 sales_onboarding"
                        className="font-mono"
                        onChange={(e) => {
                          setDraftCode(e.target.value)
                        }}
                      />
                    </FormField>
                    <FormField label="模板名称" htmlFor="tpl-name" required>
                      <Input
                        id="tpl-name"
                        value={name}
                        disabled={isSaving}
                        placeholder="如：销售专员入职模板"
                        onChange={(e) => {
                          setDraftName(e.target.value)
                        }}
                      />
                    </FormField>
                  </div>

                  <FormField label="说明（选填）" htmlFor="tpl-desc">
                    <TextArea
                      id="tpl-desc"
                      rows={2}
                      value={description}
                      disabled={isSaving}
                      placeholder="模板适用岗位与说明"
                      onChange={(e) => {
                        setDraftDescription(e.target.value)
                      }}
                    />
                  </FormField>

                  <div className="flex flex-col gap-2.5">
                    <div className="flex items-center justify-between">
                      <span className="text-xs font-semibold text-foreground">模板条目（1–50 项）</span>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        isDisabled={isSaving || draftItems.length >= 50}
                        onPress={() => {
                          updateDraftItems((prev) => [...prev, createEmptyItem()])
                        }}
                      >
                        <Plus className="size-3.5" aria-hidden="true" />
                        添加条目
                      </Button>
                    </div>

                    <div className="flex flex-col gap-2">
                      {draftItems.map((item, idx) => (
                        <div
                          key={item.key}
                          className="flex flex-col gap-2 rounded-md border border-separator bg-surface-secondary p-3"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <select
                              aria-label={`条目 ${String(idx + 1)} 类型`}
                              value={item.item_type}
                              disabled={isSaving}
                              onChange={(e) => {
                                const nextType = e.target.value as TemplateItemType
                                updateDraftItems((prev) =>
                                  prev.map((row) => (row.key === item.key ? { ...row, item_type: nextType } : row)),
                                )
                              }}
                              className="h-8 rounded-md border border-separator bg-surface px-2.5 text-xs text-foreground"
                            >
                              <option value={TemplateItemType.role}>授予角色</option>
                              <option value={TemplateItemType.group}>加入用户组</option>
                            </select>
                            {draftItems.length > 1 ? (
                              <Button
                                type="button"
                                size="sm"
                                variant="ghost"
                                className="px-2 text-xs text-danger"
                                isDisabled={isSaving}
                                onPress={() => {
                                  updateDraftItems((prev) => prev.filter((row) => row.key !== item.key))
                                }}
                              >
                                <Trash2 className="size-3.5" aria-hidden="true" />
                                移除
                              </Button>
                            ) : null}
                          </div>

                          {item.item_type === TemplateItemType.role ? (
                            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                              <select
                                aria-label={`条目 ${String(idx + 1)} 角色`}
                                value={item.role_id}
                                disabled={isSaving}
                                onChange={(e) => {
                                  const val = e.target.value
                                  updateDraftItems((prev) =>
                                    prev.map((row) => (row.key === item.key ? { ...row, role_id: val } : row)),
                                  )
                                }}
                                className="h-8 rounded-md border border-separator bg-surface px-2.5 text-xs text-foreground"
                              >
                                <option value="">选择角色</option>
                                {roles.map((r) => (
                                  <option key={r.role_id} value={r.role_id}>
                                    {r.name}（{r.code}）
                                  </option>
                                ))}
                              </select>
                              <select
                                aria-label={`条目 ${String(idx + 1)} 部门域方式`}
                                value={item.department_mode}
                                disabled={isSaving}
                                onChange={(e) => {
                                  const val = e.target.value as TemplateDepartmentMode
                                  updateDraftItems((prev) =>
                                    prev.map((row) => (row.key === item.key ? { ...row, department_mode: val } : row)),
                                  )
                                }}
                                className="h-8 rounded-md border border-separator bg-surface px-2.5 text-xs text-foreground"
                              >
                                <option value={TemplateDepartmentMode.target_primary}>目标员工主部门</option>
                                <option value={TemplateDepartmentMode.fixed}>指定固定部门</option>
                              </select>
                              {item.department_mode === TemplateDepartmentMode.fixed ? (
                                <select
                                  aria-label={`条目 ${String(idx + 1)} 指定部门`}
                                  value={item.department_id}
                                  disabled={isSaving}
                                  onChange={(e) => {
                                    const val = e.target.value
                                    updateDraftItems((prev) =>
                                      prev.map((row) => (row.key === item.key ? { ...row, department_id: val } : row)),
                                    )
                                  }}
                                  className="h-8 rounded-md border border-separator bg-surface px-2.5 text-xs text-foreground sm:col-span-2"
                                >
                                  <option value="">选择指定部门</option>
                                  {flatDepartments.map((entry) => (
                                    <option key={entry.node.department_id} value={entry.node.department_id}>
                                      {entry.depth > 0 ? `${'　'.repeat(entry.depth)}└ ` : ''}
                                      {entry.node.name}
                                    </option>
                                  ))}
                                </select>
                              ) : null}
                            </div>
                          ) : (
                            <select
                              aria-label={`条目 ${String(idx + 1)} 用户组`}
                              value={item.group_id}
                              disabled={isSaving}
                              onChange={(e) => {
                                const val = e.target.value
                                updateDraftItems((prev) =>
                                  prev.map((row) => (row.key === item.key ? { ...row, group_id: val } : row)),
                                )
                              }}
                              className="h-8 rounded-md border border-separator bg-surface px-2.5 text-xs text-foreground"
                            >
                              <option value="">选择用户组</option>
                              {groups.map((g) => (
                                <option key={g.group_id} value={g.group_id}>
                                  {g.name}（{g.code}）
                                </option>
                              ))}
                            </select>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                </>
              )}
            </Drawer.Body>
            <Drawer.Footer className="flex justify-end gap-2 border-t border-separator">
              <Button
                type="button"
                size="sm"
                variant="outline"
                isDisabled={isSaving}
                onPress={() => {
                  setEditorTarget(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="primary"
                isPending={isSaving}
                onPress={() => {
                  void handleSaveTemplate()
                }}
              >
                {editorTarget?.mode === 'create' ? '创建模板' : '保存修改'}
              </Button>
            </Drawer.Footer>
          </Drawer.Dialog>
        </Drawer.Content>
      </Drawer.Backdrop>

      <Modal.Backdrop
        isOpen={applyTarget !== null}
        onOpenChange={(open) => {
          if (!open && !applyMutation.isPending) {
            setApplyTarget(null)
          }
        }}
      >
        <Modal.Container placement="center">
          <Modal.Dialog className="sm:max-w-[440px]">
            <Modal.CloseTrigger />
            <Modal.Header>
              <Modal.Heading>套用权限模板：{applyTarget?.name}</Modal.Heading>
            </Modal.Header>
            <Modal.Body className="flex flex-col gap-3">
              {applyError !== null ? (
                <Alert status="danger" role="alert">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Description>{applyError}</Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : null}
              <FormField label="目标员工" htmlFor="apply-tpl-employee" required>
                <select
                  id="apply-tpl-employee"
                  value={applyEmployeeId}
                  disabled={applyMutation.isPending}
                  onChange={(e) => {
                    setApplyEmployeeId(e.target.value)
                  }}
                  className="h-9 w-full rounded-md border border-separator bg-surface px-3 text-sm text-foreground"
                >
                  <option value="">请选择目标员工</option>
                  {employees.map((e) => (
                    <option key={e.employee_id} value={e.employee_id}>
                      {e.display_name}（{e.employee_no} · {e.primary_department.name}）
                    </option>
                  ))}
                </select>
              </FormField>
            </Modal.Body>
            <Modal.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  setApplyTarget(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="primary"
                isPending={applyMutation.isPending}
                onPress={() => {
                  void handleApplyTemplate()
                }}
              >
                确认套用
              </Button>
            </Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>

      <Modal.Backdrop
        isOpen={isCopyOpen}
        onOpenChange={(open) => {
          if (!open && !copyMutation.isPending) {
            setIsCopyOpen(false)
          }
        }}
      >
        <Modal.Container placement="center">
          <Modal.Dialog className="sm:max-w-[460px]">
            <Modal.CloseTrigger />
            <Modal.Header>
              <Modal.Heading>复制同事权限</Modal.Heading>
            </Modal.Header>
            <Modal.Body className="flex flex-col gap-3">
              <p className="text-xs leading-5 text-muted">
                将复制源员工的长期角色分配（不含内置租户管理员）、用户组成员关系、长期直接授权与成员拒绝规则；不复制临时授权与权限委托。
              </p>
              {copyError !== null ? (
                <Alert status="danger" role="alert">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Description>{copyError}</Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : null}
              <FormField label="源员工（复制来源）" htmlFor="copy-source-employee" required>
                <select
                  id="copy-source-employee"
                  value={copySourceId}
                  disabled={copyMutation.isPending}
                  onChange={(e) => {
                    setCopySourceId(e.target.value)
                  }}
                  className="h-9 w-full rounded-md border border-separator bg-surface px-3 text-sm text-foreground"
                >
                  <option value="">请选择源员工</option>
                  {employees.map((e) => (
                    <option key={e.employee_id} value={e.employee_id}>
                      {e.display_name}（{e.employee_no} · {e.primary_department.name}）
                    </option>
                  ))}
                </select>
              </FormField>
              <FormField label="目标员工（接收授权）" htmlFor="copy-target-employee" required>
                <select
                  id="copy-target-employee"
                  value={copyTargetId}
                  disabled={copyMutation.isPending}
                  onChange={(e) => {
                    setCopyTargetId(e.target.value)
                  }}
                  className="h-9 w-full rounded-md border border-separator bg-surface px-3 text-sm text-foreground"
                >
                  <option value="">请选择目标员工</option>
                  {employees.map((e) => (
                    <option key={e.employee_id} value={e.employee_id}>
                      {e.display_name}（{e.employee_no} · {e.primary_department.name}）
                    </option>
                  ))}
                </select>
              </FormField>
            </Modal.Body>
            <Modal.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  setIsCopyOpen(false)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="primary"
                isPending={copyMutation.isPending}
                onPress={() => {
                  void handleCopyPermissions()
                }}
              >
                确认复制
              </Button>
            </Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>

      <AlertDialog.Backdrop
        isOpen={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open && !deleteMutation.isPending) {
            setDeleteTarget(null)
          }
        }}
      >
        <AlertDialog.Container>
          <AlertDialog.Dialog className="sm:max-w-[420px]">
            <AlertDialog.Header>
              <AlertDialog.Icon status="danger" />
              <AlertDialog.Heading>确认删除权限模板</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body>
              <p className="text-xs leading-5 text-muted">
                确认删除模板「{deleteTarget?.name}」？已套用给员工的授权不受影响。
              </p>
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  setDeleteTarget(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="danger-soft"
                isPending={deleteMutation.isPending}
                onPress={() => {
                  void handleDeleteTemplate()
                }}
              >
                确认删除
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </div>
  )
}
