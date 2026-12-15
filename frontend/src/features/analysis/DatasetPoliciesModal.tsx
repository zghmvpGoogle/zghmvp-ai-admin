import { Button, Chip, Input, Modal } from '@heroui/react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Pencil, Plus, RefreshCw, Shield, ShieldAlert, Trash2 } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import type {
  AnalysisProjectItem,
  DatasetItem,
  DatasetModelAccessLevel,
  DatasetPolicyEffect,
  DatasetPolicyInput,
  DatasetPolicyInputAllowedOperationsItem,
  DatasetPolicyItem,
  DatasetRowScopeConfigInput,
  DatasetRowScopeMode,
  FieldPolicyLevel,
  ObjectGrantGranteeType,
} from '@/api/generated/model'
import {
  getListAnalysisDatasetPoliciesQueryKey,
  getListAnalysisDatasetsQueryKey,
  replaceAnalysisDatasetPolicies,
  useListAnalysisDatasetPolicies,
} from '@/api/generated/react-query/analysis/analysis'
import { hasPermission } from '@/components/common/Can'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { useDepartmentTreeQuery } from '@/features/org/hooks'
import { flattenDepartmentTree } from '@/features/org/utils/department-tree'
import { useEmployeesListQuery } from '@/features/users/hooks'
import { ApiError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

const GLOBAL_PROJECT_SENTINEL = '__global__'

const OPERATION_ITEMS: ReadonlyArray<{
  value: DatasetPolicyInputAllowedOperationsItem
  label: string
}> = [
  { value: 'read', label: '查看' },
  { value: 'run', label: '运行' },
  { value: 'edit', label: '编辑' },
  { value: 'combine', label: '组合' },
  { value: 'code', label: '代码（SQL/Python）' },
  { value: 'export', label: '导出' },
  { value: 'share', label: '分享' },
]

const OPERATION_LABEL: Record<DatasetPolicyInputAllowedOperationsItem, string> = {
  read: '查看',
  run: '运行',
  edit: '编辑',
  combine: '组合',
  code: '代码',
  export: '导出',
  share: '分享',
}

const MODEL_LEVEL_OPTIONS: ReadonlyArray<ProSelectOption> = [
  { value: 'none', label: '禁止送入模型（默认）' },
  { value: 'schema', label: '仅结构元数据（schema）' },
  { value: 'summary', label: '仅汇总结果（summary）' },
  { value: 'sample', label: '脱敏抽样（sample）' },
  { value: 'detail', label: '授权明细（detail）' },
]

const MODEL_LEVEL_LABEL: Record<DatasetModelAccessLevel, string> = {
  none: '禁止送入模型',
  schema: '仅结构',
  summary: '仅汇总',
  sample: '抽样',
  detail: '明细',
}

const FIELD_LEVEL_OPTIONS: ReadonlyArray<ProSelectOption> = [
  { value: 'default', label: '默认（明文）' },
  { value: 'plain', label: '显式明文' },
  { value: 'mask', label: '脱敏' },
  { value: 'hide', label: '隐藏' },
]

const FIELD_LEVEL_LABEL: Record<FieldPolicyLevel, string> = {
  plain: '明文',
  mask: '脱敏',
  hide: '隐藏',
}

function toFieldPolicyRecord(raw: Record<string, unknown> | undefined): Record<string, FieldPolicyLevel> {
  const out: Record<string, FieldPolicyLevel> = {}
  if (!raw) return out
  for (const [col, val] of Object.entries(raw)) {
    if (val === 'plain' || val === 'mask' || val === 'hide') {
      out[col] = val
    }
  }
  return out
}

interface FilterDraftRow {
  column: string
  valuesText: string
}

interface PolicyDraftItem extends Omit<DatasetPolicyInput, 'field_policies'> {
  field_policies: Record<string, FieldPolicyLevel>
  display_name: string
}

function isVersionConflict(error: unknown): boolean {
  return error instanceof ApiError && (error.code === 'OBJECT_VERSION_CONFLICT' || error.status === 409)
}

function splitFilterValues(raw: string): string[] {
  const seen = new Set<string>()
  const result: string[] = []
  for (const part of raw.split(/[,，\n]/)) {
    const trimmed = part.trim()
    if (!trimmed || seen.has(trimmed)) continue
    seen.add(trimmed)
    result.push(trimmed)
  }
  return result
}

function parseFilterRowsFromConfig(
  config: DatasetRowScopeConfigInput | undefined,
  fallbackColumn: string,
): FilterDraftRow[] {
  if (config?.filters && config.filters.length > 0) {
    return config.filters.map((flt) => ({
      column: flt.column,
      valuesText: flt.values.join(', '),
    }))
  }
  if (config?.column) {
    return [{ column: config.column, valuesText: (config.values ?? []).join(', ') }]
  }
  return [{ column: fallbackColumn, valuesText: '' }]
}

function buildRowScopeConfig(
  mode: DatasetRowScopeMode,
  filterRows: FilterDraftRow[],
  departmentIds: string[],
): { config: DatasetRowScopeConfigInput; error?: string } {
  if (mode === 'business_key') {
    const cleaned = filterRows
      .map((row) => ({ column: row.column.trim(), values: splitFilterValues(row.valuesText) }))
      .filter((row) => row.column || row.values.length > 0)
    if (cleaned.length === 0) {
      return { config: {}, error: '业务键限行至少需要配置一个列与取值列表' }
    }
    for (const row of cleaned) {
      if (!row.column) return { config: {}, error: '请选择业务键限行对应的列名' }
      if (row.values.length === 0)
        return { config: {}, error: `请填写列「${row.column}」允许的取值（多个值用逗号分隔）` }
    }
    if (cleaned.length === 1) {
      const only = cleaned[0]
      if (!only) return { config: {}, error: '业务键限行配置无效' }
      return { config: { column: only.column, values: only.values } }
    }
    return { config: { filters: cleaned } }
  }
  if (mode === 'department_domain') {
    const cleanDepts = departmentIds.map((id) => id.trim()).filter(Boolean)
    return { config: cleanDepts.length > 0 ? { department_ids: cleanDepts } : {} }
  }
  return { config: {} }
}

function policyKey(item: {
  project_id?: string | null
  grantee_type: ObjectGrantGranteeType
  grantee_id: string
  effect?: DatasetPolicyEffect
}): string {
  return `${item.project_id ?? GLOBAL_PROJECT_SENTINEL}:${item.grantee_type}:${item.grantee_id}:${item.effect ?? 'allow'}`
}

function describeRowScope(
  mode: DatasetRowScopeMode,
  config: DatasetRowScopeConfigInput | undefined,
  deptLabels: ReadonlyMap<string, string>,
): string {
  if (mode === 'all_rows') return '整表行范围'
  if (mode === 'none') return '无行权限'
  if (mode === 'department_domain') {
    const ids = config?.department_ids ?? []
    if (ids.length === 0) return '部门域（跟随主体所属部门）'
    const names = ids.map((id) => deptLabels.get(id) ?? id.slice(0, 8))
    return `指定部门域：${names.join('、')}`
  }
  const filters =
    config?.filters && config.filters.length > 0
      ? config.filters
      : config?.column
        ? [{ column: config.column, values: config.values ?? [] }]
        : []
  if (filters.length === 0) return '业务键限行'
  return `业务键：${filters.map((f) => `${f.column} ∈ [${f.values.join('、')}]`).join(' 且 ')}`
}

function toDraftItem(item: DatasetPolicyItem): PolicyDraftItem {
  return {
    project_id: item.project_id ?? null,
    grantee_type: item.grantee_type,
    grantee_id: item.grantee_id,
    include_descendants: Boolean(item.include_descendants),
    effect: item.effect ?? 'allow',
    row_scope_mode: item.row_scope_mode,
    row_scope_config: item.row_scope_config ?? {},
    field_policies: toFieldPolicyRecord(item.field_policies),
    allowed_operations: item.allowed_operations ?? [],
    model_access_level: item.model_access_level ?? 'none',
    display_name: item.display_name ?? item.grantee_id,
  }
}

export interface DatasetPoliciesModalProps {
  tenant: string
  dataset: DatasetItem
  projects: readonly AnalysisProjectItem[]
  close: () => void
  onSaved: () => void
}

export function DatasetPoliciesModal({ tenant, dataset, projects, close, onSaved }: DatasetPoliciesModalProps) {
  const permissions = useStore(sessionManager.store, (s) => s.session?.permissions)
  const queryClient = useQueryClient()

  const policiesQueryKey = withTenantQueryKey(getListAnalysisDatasetPoliciesQueryKey(dataset.id), tenant)
  const policiesQuery = useListAnalysisDatasetPolicies(dataset.id, {
    query: {
      queryKey: policiesQueryKey,
      refetchOnMount: 'always',
      retry: false,
    },
  })

  const isOrgOrPerson = dataset.kind === 'employees' || dataset.kind === 'departments' || dataset.person_related
  const hasNoDeptColumn =
    dataset.kind === 'file' ||
    (dataset.kind === 'external' && !dataset.person_related && dataset.has_department_mapping === false)
  const datasetColumns = useMemo(() => Object.keys(dataset.columns), [dataset.columns])
  const defaultColumn = datasetColumns[0] ?? ''
  const defaultRowScopeMode: DatasetRowScopeMode = isOrgOrPerson ? 'department_domain' : 'business_key'

  const [lastData, setLastData] = useState(policiesQuery.data)
  const [syncedVersion, setSyncedVersion] = useState<number>(dataset.version)
  const [migrationStatus, setMigrationStatus] = useState(dataset.scope_migration_status ?? 'not_applicable')
  const [policies, setPolicies] = useState<PolicyDraftItem[]>([])

  // 新建 / 编辑单条规则表单状态
  const [editingIndex, setEditingIndex] = useState<number | null>(null)
  const [projectScope, setProjectScope] = useState<string>(dataset.project_id ?? GLOBAL_PROJECT_SENTINEL)
  const [granteeType, setGranteeType] = useState<ObjectGrantGranteeType>('employee')
  const [empKeyword, setEmpKeyword] = useState('')
  const [granteeId, setGranteeId] = useState('')
  const [granteeLabel, setGranteeLabel] = useState('')
  const [includeDescendants, setIncludeDescendants] = useState(false)
  const [effect, setEffect] = useState<DatasetPolicyEffect>('allow')
  const [rowScopeMode, setRowScopeMode] = useState<DatasetRowScopeMode>(defaultRowScopeMode)
  const [filterRows, setFilterRows] = useState<FilterDraftRow[]>(() => [{ column: defaultColumn, valuesText: '' }])
  const [deptScopeIds, setDeptScopeIds] = useState<string[]>([])
  const [selectedOps, setSelectedOps] = useState<DatasetPolicyInputAllowedOperationsItem[]>(['read', 'run'])
  const [modelAccessLevel, setModelAccessLevel] = useState<DatasetModelAccessLevel>('none')
  const [fieldPolicies, setFieldPolicies] = useState<Record<string, FieldPolicyLevel>>({})
  const [formError, setFormError] = useState('')

  if (policiesQuery.data !== lastData) {
    setLastData(policiesQuery.data)
    if (policiesQuery.data?.status === 200) {
      const payload = policiesQuery.data.data
      setSyncedVersion(payload.version)
      setMigrationStatus(payload.scope_migration_status)
      setPolicies(payload.items.map(toDraftItem))
    }
  }

  const canReadEmployees = hasPermission(permissions, 'user:employee:read')
  const canReadDepartments = hasPermission(permissions, 'org:department:read')

  const employeesQuery = useEmployeesListQuery(
    { page: 1, page_size: 20, ...(empKeyword.trim() ? { keyword: empKeyword.trim() } : {}) },
    sessionManager,
    { enabled: granteeType === 'employee' && canReadEmployees, retry: false },
  )
  const deptTreeQuery = useDepartmentTreeQuery(sessionManager, {
    enabled: canReadDepartments,
  })

  const flattenedDepts = useMemo(() => {
    if (deptTreeQuery.data?.status !== 200) return []
    return flattenDepartmentTree(deptTreeQuery.data.data.root).map((d) => ({
      value: d.node.department_id,
      label: d.pathNames.join(' / '),
    }))
  }, [deptTreeQuery.data])

  const deptLabelMap = useMemo(() => {
    const map = new Map<string, string>()
    for (const d of flattenedDepts) map.set(d.value, d.label)
    return map
  }, [flattenedDepts])

  const employeeOptions = useMemo<ProSelectOption[]>(() => {
    if (employeesQuery.data?.status !== 200) return []
    return employeesQuery.data.data.items.map((e) => ({
      value: e.employee_id,
      label: e.employee_no ? `${e.display_name} · ${e.employee_no}` : e.display_name,
    }))
  }, [employeesQuery.data])

  const granteeOptions = useMemo<ProSelectOption[]>(() => {
    const base = granteeType === 'employee' ? employeeOptions : flattenedDepts
    if (granteeId && !base.some((o) => o.value === granteeId)) {
      return [{ value: granteeId, label: granteeLabel || granteeId }, ...base]
    }
    return base
  }, [granteeType, employeeOptions, flattenedDepts, granteeId, granteeLabel])

  const projectOptions = useMemo<ProSelectOption[]>(() => {
    const opts: ProSelectOption[] = [{ value: GLOBAL_PROJECT_SENTINEL, label: '独立分析 / 全局生效' }]
    for (const p of projects) {
      opts.push({
        value: p.id,
        label: p.status === 'archived' ? `${p.name}（已归档）` : p.name,
      })
    }
    return opts
  }, [projects])

  const projectNameMap = useMemo(() => {
    const map = new Map<string, string>()
    for (const p of projects) map.set(p.id, p.name)
    return map
  }, [projects])

  const rowScopeOptions = useMemo<ProSelectOption[]>(
    () => [
      {
        value: 'all_rows',
        label: '整表行范围（all_rows）',
        disabled: isOrgOrPerson && effect === 'allow',
        description: isOrgOrPerson && effect === 'allow' ? '涉人/组织数据集禁止放宽为整表' : undefined,
      },
      {
        value: 'business_key',
        label: '业务键限行（business_key）',
        disabled: isOrgOrPerson && effect === 'allow',
        description: isOrgOrPerson && effect === 'allow' ? '涉人/组织数据集须维持部门域保护' : undefined,
      },
      {
        value: 'department_domain',
        label: '部门域限行（department_domain）',
        disabled: hasNoDeptColumn,
        description: hasNoDeptColumn ? '无部门列或文件数据集不支持部门域限行' : undefined,
      },
      {
        value: 'none',
        label: '无行权限（none）',
      },
    ],
    [isOrgOrPerson, effect, hasNoDeptColumn],
  )

  const columnOptions = useMemo<ProSelectOption[]>(
    () => datasetColumns.map((col) => ({ value: col, label: col })),
    [datasetColumns],
  )

  function resetForm() {
    setEditingIndex(null)
    setProjectScope(dataset.project_id ?? GLOBAL_PROJECT_SENTINEL)
    setGranteeType('employee')
    setGranteeId('')
    setGranteeLabel('')
    setIncludeDescendants(false)
    setEffect('allow')
    setRowScopeMode(defaultRowScopeMode)
    setFilterRows([{ column: defaultColumn, valuesText: '' }])
    setDeptScopeIds([])
    setSelectedOps(['read', 'run'])
    setModelAccessLevel('none')
    setFieldPolicies({})
    setFormError('')
  }

  function startEditPolicy(idx: number) {
    const target = policies[idx]
    if (!target) return
    setEditingIndex(idx)
    setProjectScope(target.project_id ?? GLOBAL_PROJECT_SENTINEL)
    setGranteeType(target.grantee_type)
    setGranteeId(target.grantee_id)
    setGranteeLabel(target.display_name)
    setIncludeDescendants(Boolean(target.include_descendants))
    setEffect(target.effect ?? 'allow')
    setRowScopeMode(target.row_scope_mode)
    setFilterRows(parseFilterRowsFromConfig(target.row_scope_config, defaultColumn))
    setDeptScopeIds(target.row_scope_config?.department_ids ?? [])
    setSelectedOps(target.allowed_operations ?? [])
    setModelAccessLevel(target.model_access_level ?? 'none')
    setFieldPolicies({ ...target.field_policies })
    setFormError('')
  }

  function handleEffectChange(nextEffect: DatasetPolicyEffect) {
    setEffect(nextEffect)
    if (isOrgOrPerson && nextEffect === 'allow' && (rowScopeMode === 'all_rows' || rowScopeMode === 'business_key')) {
      setRowScopeMode('department_domain')
    }
    if (nextEffect === 'deny') {
      setSelectedOps([])
      setModelAccessLevel('none')
    } else if (selectedOps.length === 0) {
      setSelectedOps(['read', 'run'])
    }
  }

  function handleCommitRule() {
    setFormError('')
    if (!granteeId) {
      setFormError('请选择授权对象（员工或部门）')
      return
    }
    if (isOrgOrPerson && effect === 'allow' && (rowScopeMode === 'all_rows' || rowScopeMode === 'business_key')) {
      setFormError('涉人或内部组织数据集必须维持逐部门域保护，禁止放宽为整表或业务键范围')
      return
    }
    if (hasNoDeptColumn && rowScopeMode === 'department_domain') {
      setFormError('无内部部门列或文件数据集不支持部门域限行，请选择整表或业务键限行')
      return
    }
    const { config, error } = buildRowScopeConfig(rowScopeMode, filterRows, deptScopeIds)
    if (error) {
      setFormError(error)
      return
    }
    if (effect === 'allow' && rowScopeMode !== 'none' && selectedOps.length === 0) {
      setFormError('允许策略至少勾选一项操作许可（如查看、运行）')
      return
    }
    const nextProjectId = projectScope === GLOBAL_PROJECT_SENTINEL ? null : projectScope
    const resolvedName = granteeOptions.find((o) => o.value === granteeId)?.label ?? (granteeLabel || granteeId)
    const nextItem: PolicyDraftItem = {
      project_id: nextProjectId,
      grantee_type: granteeType,
      grantee_id: granteeId,
      include_descendants: granteeType === 'department' ? includeDescendants : false,
      effect,
      row_scope_mode: rowScopeMode,
      row_scope_config: config,
      field_policies: { ...fieldPolicies },
      allowed_operations: [...selectedOps],
      model_access_level: modelAccessLevel,
      display_name: resolvedName,
    }
    const nextKey = policyKey(nextItem)
    const duplicateIdx = policies.findIndex((p, idx) => idx !== editingIndex && policyKey(p) === nextKey)
    if (duplicateIdx >= 0) {
      setFormError('同一范围、主体与效果的策略已存在，请先编辑或移除已有条目')
      return
    }
    if (editingIndex !== null) {
      setPolicies((prev) => prev.map((item, idx) => (idx === editingIndex ? nextItem : item)))
    } else {
      setPolicies((prev) => [...prev, nextItem])
    }
    resetForm()
  }

  const saveMutation = useMutation({
    mutationFn: async () => {
      const payloadPolicies: DatasetPolicyInput[] = policies.map((item) => ({
        project_id: item.project_id,
        grantee_type: item.grantee_type,
        grantee_id: item.grantee_id,
        include_descendants: item.include_descendants,
        effect: item.effect,
        row_scope_mode: item.row_scope_mode,
        row_scope_config: item.row_scope_config,
        field_policies: item.field_policies,
        allowed_operations: item.allowed_operations,
        model_access_level: item.model_access_level,
      }))
      const res = await replaceAnalysisDatasetPolicies(dataset.id, {
        version: syncedVersion,
        policies: payloadPolicies,
      })
      if (res.status !== 200) throw new Error('保存五级授权策略失败')
      return res.data
    },
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: policiesQueryKey }),
        queryClient.invalidateQueries({
          predicate: (q) => q.queryKey[0] === getListAnalysisDatasetsQueryKey()[0],
        }),
      ])
      onSaved()
    },
  })

  const conflictError = saveMutation.isError && isVersionConflict(saveMutation.error)

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !saveMutation.isPending) close()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(90dvh,900px)] w-full max-w-[780px] flex-col overflow-hidden rounded-lg">
          <Modal.Header className="shrink-0">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <Modal.Heading className="flex items-center gap-2">
                <Shield size={18} className="text-accent" aria-hidden />
                <span>{dataset.name} · 五级数据授权策略</span>
              </Modal.Heading>
              <div className="flex flex-wrap items-center gap-1.5">
                <Chip size="sm" variant="soft" className="tabular-nums">
                  版本 v{formatNumber(syncedVersion)}
                </Chip>
                {dataset.person_related ? (
                  <Chip size="sm" variant="soft" color="warning">
                    <ShieldAlert size={12} className="me-1 inline" aria-hidden />
                    涉人保护
                  </Chip>
                ) : (
                  <Chip size="sm" variant="soft">
                    非涉人
                  </Chip>
                )}
                {migrationStatus === 'pending_manual_review' && (
                  <Chip size="sm" variant="soft" color="danger">
                    待人工核对
                  </Chip>
                )}
              </div>
            </div>
          </Modal.Header>

          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain text-sm">
            {migrationStatus === 'pending_manual_review' ? (
              <div
                role="status"
                className="rounded-md border border-warning-border bg-warning-soft px-3 py-2 text-xs text-warning-soft-foreground"
              >
                该存量外部表在权限迁移核对中存在歧义，已自动阻断读取与运行。请至少添加一条有效允许策略并保存以恢复授权访问。
              </div>
            ) : (
              <p className="rounded-md border border-separator bg-surface-secondary/60 px-3 py-2 text-xs text-muted">
                按「范围 → 主体 → 行级限行 → 字段可见性 → 操作许可 →
                模型档位」五级独立授权，拒绝优先且互不跨行放宽。模型访问默认关闭（none）。
              </p>
            )}

            {policiesQuery.isLoading ? (
              <p role="status" className="py-6 text-center text-xs text-muted">
                正在加载授权策略…
              </p>
            ) : policiesQuery.isError ? (
              <div
                role="alert"
                className="rounded-md border border-danger-border bg-danger-soft px-3 py-2 text-xs text-danger-soft-foreground"
              >
                {policiesQuery.error instanceof ApiError
                  ? policiesQuery.error.message
                  : '无法加载数据集授权策略，请检查管理权限或稍后重试。'}
              </div>
            ) : (
              <>
                <section className="flex flex-col gap-2">
                  <div className="flex items-center justify-between gap-2">
                    <h3 className="text-xs font-medium text-foreground">
                      已配置策略（<span className="tabular-nums">{formatNumber(policies.length)}</span> 条）
                    </h3>
                    {policies.length === 0 && (
                      <span className="text-xs text-muted">当前无策略，默认仅阻断未显式授权访问</span>
                    )}
                  </div>
                  {policies.length > 0 && (
                    <ul className="grid gap-2" aria-label="五级数据授权策略列表">
                      {policies.map((item, idx) => {
                        const fieldEntries = Object.entries(item.field_policies)
                        return (
                          <li
                            key={policyKey(item)}
                            className="flex flex-col gap-2 rounded-md border border-separator bg-surface px-3 py-2.5"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <div className="flex flex-wrap items-center gap-1.5">
                                <Chip size="sm" variant="soft" color={item.effect === 'deny' ? 'danger' : 'success'}>
                                  {item.effect === 'deny' ? '拒绝' : '允许'}
                                </Chip>
                                <span className="font-medium text-foreground">
                                  {item.grantee_type === 'employee' ? '员工' : '部门'} · {item.display_name}
                                </span>
                                {item.grantee_type === 'department' && item.include_descendants && (
                                  <Chip size="sm" variant="soft">
                                    含子部门
                                  </Chip>
                                )}
                                <Chip size="sm" variant="soft" color="accent">
                                  {item.project_id
                                    ? `项目：${projectNameMap.get(item.project_id) ?? item.project_id.slice(0, 8)}`
                                    : '全局 / 独立分析'}
                                </Chip>
                              </div>
                              <div className="flex items-center gap-1">
                                <Button
                                  size="sm"
                                  variant="ghost"
                                  aria-label={`编辑策略 ${item.display_name}`}
                                  onPress={() => {
                                    startEditPolicy(idx)
                                  }}
                                >
                                  <Pencil size={13} aria-hidden />
                                  编辑
                                </Button>
                                <Button
                                  size="sm"
                                  variant="ghost"
                                  className="text-danger"
                                  aria-label={`移除策略 ${item.display_name}`}
                                  onPress={() => {
                                    setPolicies((prev) => prev.filter((_, i) => i !== idx))
                                    if (editingIndex === idx) resetForm()
                                  }}
                                >
                                  <Trash2 size={13} aria-hidden />
                                  移除
                                </Button>
                              </div>
                            </div>

                            <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted">
                              <span className="rounded bg-surface-secondary px-1.5 py-0.5 text-foreground">
                                {describeRowScope(item.row_scope_mode, item.row_scope_config, deptLabelMap)}
                              </span>
                              <span className="rounded bg-surface-secondary px-1.5 py-0.5">
                                模型：{MODEL_LEVEL_LABEL[item.model_access_level ?? 'none']}
                              </span>
                              {(item.allowed_operations ?? []).length > 0 && (
                                <span className="rounded bg-surface-secondary px-1.5 py-0.5">
                                  操作：
                                  {(item.allowed_operations ?? []).map((op) => OPERATION_LABEL[op]).join('、')}
                                </span>
                              )}
                              {fieldEntries.length > 0 && (
                                <span className="rounded bg-surface-secondary px-1.5 py-0.5">
                                  字段：
                                  {fieldEntries.map(([col, lvl]) => `${col}=${FIELD_LEVEL_LABEL[lvl]}`).join('、')}
                                </span>
                              )}
                            </div>
                          </li>
                        )
                      })}
                    </ul>
                  )}
                </section>

                <section className="flex flex-col gap-3 rounded-lg border border-separator bg-surface-secondary/40 p-3">
                  <div className="flex items-center justify-between gap-2">
                    <h3 className="text-xs font-medium text-foreground">
                      {editingIndex !== null ? '编辑选中策略' : '新增授权策略'}
                    </h3>
                    {editingIndex !== null && (
                      <Button size="sm" variant="ghost" onPress={resetForm}>
                        取消编辑
                      </Button>
                    )}
                  </div>

                  <div className="grid gap-3 sm:grid-cols-2">
                    <ProSelect
                      label="生效范围"
                      value={projectScope}
                      options={projectOptions}
                      onChange={setProjectScope}
                    />
                    <ProSelect
                      label="策略效果"
                      value={effect}
                      options={[
                        { value: 'allow', label: '允许（allow）' },
                        { value: 'deny', label: '拒绝（deny · 拒绝优先）' },
                      ]}
                      onChange={(v) => {
                        handleEffectChange(v === 'deny' ? 'deny' : 'allow')
                      }}
                    />
                  </div>

                  <div className="grid gap-3 sm:grid-cols-2">
                    <ProSelect
                      label="授权主体类型"
                      value={granteeType}
                      options={[
                        { value: 'employee', label: '员工' },
                        { value: 'department', label: '部门' },
                      ]}
                      onChange={(v) => {
                        setGranteeType(v === 'department' ? 'department' : 'employee')
                        setGranteeId('')
                        setGranteeLabel('')
                        setIncludeDescendants(false)
                      }}
                    />
                    {granteeType === 'employee' ? (
                      <label className="grid gap-1 text-xs">
                        <span className="font-medium text-foreground">搜索员工</span>
                        <Input
                          aria-label="按姓名或工号搜索授权员工"
                          placeholder="输入姓名或工号筛选"
                          value={empKeyword}
                          onChange={(e) => {
                            setEmpKeyword(e.target.value)
                          }}
                        />
                      </label>
                    ) : (
                      <div className="flex items-end pb-1">
                        <ProCheckbox
                          checked={includeDescendants}
                          onChange={setIncludeDescendants}
                          label="包含下级子部门"
                        />
                      </div>
                    )}
                  </div>

                  <ProSelect
                    label={granteeType === 'employee' ? '选择员工' : '选择部门'}
                    placeholder={granteeType === 'employee' ? '请选择授权员工' : '请选择授权部门'}
                    value={granteeId}
                    options={granteeOptions}
                    onChange={(v) => {
                      setGranteeId(v)
                      setGranteeLabel(granteeOptions.find((o) => o.value === v)?.label ?? v)
                    }}
                  />

                  <div className="grid gap-3 sm:grid-cols-2">
                    <ProSelect
                      label="行级范围模式"
                      value={rowScopeMode}
                      options={rowScopeOptions}
                      onChange={(v) => {
                        setRowScopeMode(v as DatasetRowScopeMode)
                      }}
                    />
                    <ProSelect
                      label="模型访问档位"
                      description="仅在已授权行和字段内生效，默认禁止送入模型。"
                      value={modelAccessLevel}
                      options={MODEL_LEVEL_OPTIONS}
                      onChange={(v) => {
                        setModelAccessLevel(v as DatasetModelAccessLevel)
                      }}
                    />
                  </div>

                  {rowScopeMode === 'business_key' && (
                    <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface p-2.5">
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-xs font-medium text-foreground">
                          业务键行级过滤条件（多条件之间为 AND，单列多个取值以逗号分隔）
                        </span>
                        <Button
                          size="sm"
                          variant="ghost"
                          onPress={() => {
                            setFilterRows((prev) => [...prev, { column: defaultColumn, valuesText: '' }])
                          }}
                        >
                          <Plus size={13} aria-hidden />
                          添加过滤列
                        </Button>
                      </div>
                      {filterRows.map((row, rIdx) => (
                        <div
                          key={rIdx}
                          className="grid grid-cols-1 items-end gap-2 sm:grid-cols-[180px_minmax(0,1fr)_auto]"
                        >
                          <ProSelect
                            aria-label={`业务键列名 ${String(rIdx + 1)}`}
                            label={rIdx === 0 ? '业务键列' : undefined}
                            value={row.column}
                            options={columnOptions}
                            onChange={(col) => {
                              setFilterRows((prev) =>
                                prev.map((item, i) => (i === rIdx ? { ...item, column: col } : item)),
                              )
                            }}
                          />
                          <label className="grid gap-1 text-xs">
                            {rIdx === 0 && <span className="font-medium text-foreground">允许取值列表</span>}
                            <Input
                              aria-label={`业务键取值 ${String(rIdx + 1)}`}
                              placeholder="例如：华东一城, 华东二城"
                              value={row.valuesText}
                              onChange={(e) => {
                                const val = e.target.value
                                setFilterRows((prev) =>
                                  prev.map((item, i) => (i === rIdx ? { ...item, valuesText: val } : item)),
                                )
                              }}
                            />
                          </label>
                          {filterRows.length > 1 && (
                            <Button
                              size="sm"
                              variant="ghost"
                              className="text-danger"
                              aria-label={`删除过滤列 ${String(rIdx + 1)}`}
                              onPress={() => {
                                setFilterRows((prev) => prev.filter((_, i) => i !== rIdx))
                              }}
                            >
                              <Trash2 size={13} aria-hidden />
                            </Button>
                          )}
                        </div>
                      ))}
                    </div>
                  )}

                  {rowScopeMode === 'department_domain' && (
                    <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface p-2.5">
                      <span className="text-xs font-medium text-foreground">
                        限定部门域（可选；留空则自动跟随被授权主体的自身部门域）
                      </span>
                      <ProSelect
                        aria-label="添加限定部门"
                        placeholder="选择要追加的限定部门（可选）"
                        value=""
                        options={flattenedDepts.filter((d) => !deptScopeIds.includes(d.value))}
                        onChange={(id) => {
                          if (id) setDeptScopeIds((prev) => [...prev, id])
                        }}
                      />
                      {deptScopeIds.length > 0 && (
                        <div className="flex flex-wrap gap-1.5">
                          {deptScopeIds.map((id) => (
                            <Chip key={id} size="sm" variant="soft" color="accent">
                              <span>{deptLabelMap.get(id) ?? id}</span>
                              <Button
                                isIconOnly
                                size="sm"
                                variant="ghost"
                                className="ms-1 size-4 min-w-4 p-0 text-xs"
                                aria-label={`移除限定部门 ${deptLabelMap.get(id) ?? id}`}
                                onPress={() => {
                                  setDeptScopeIds((prev) => prev.filter((x) => x !== id))
                                }}
                              >
                                ×
                              </Button>
                            </Chip>
                          ))}
                        </div>
                      )}
                    </div>
                  )}

                  <div className="flex flex-col gap-1.5">
                    <span className="text-xs font-medium text-foreground">
                      操作许可{effect === 'deny' ? '（拒绝规则留空表示拒绝全部操作）' : ''}
                    </span>
                    <div className="flex flex-wrap gap-x-4 gap-y-2 rounded-md border border-separator bg-surface px-3 py-2">
                      {OPERATION_ITEMS.map((op) => {
                        const checked = selectedOps.includes(op.value)
                        return (
                          <ProCheckbox
                            key={op.value}
                            checked={checked}
                            label={op.label}
                            onChange={(next) => {
                              setSelectedOps((prev) =>
                                next ? [...prev, op.value] : prev.filter((item) => item !== op.value),
                              )
                            }}
                          />
                        )
                      })}
                    </div>
                  </div>

                  {datasetColumns.length > 0 && (
                    <div className="flex flex-col gap-1.5">
                      <span className="text-xs font-medium text-foreground">
                        字段可见性覆写（未设置列默认明文；脱敏/隐藏列将自动收紧模型上限）
                      </span>
                      <div className="grid gap-2 rounded-md border border-separator bg-surface p-2.5 sm:grid-cols-2">
                        {datasetColumns.map((col) => (
                          <ProSelect
                            key={col}
                            size="sm"
                            label={col}
                            value={fieldPolicies[col] ?? 'default'}
                            options={FIELD_LEVEL_OPTIONS}
                            onChange={(val) => {
                              setFieldPolicies((prev) => {
                                if (val === 'default') {
                                  return Object.fromEntries(Object.entries(prev).filter(([key]) => key !== col))
                                }
                                return { ...prev, [col]: val as FieldPolicyLevel }
                              })
                            }}
                          />
                        ))}
                      </div>
                    </div>
                  )}

                  {formError && (
                    <p role="alert" className="text-xs text-danger">
                      {formError}
                    </p>
                  )}

                  <div className="flex justify-end">
                    <Button size="sm" variant="secondary" onPress={handleCommitRule}>
                      <Plus size={14} aria-hidden />
                      {editingIndex !== null ? '更新该条策略' : '加入策略列表'}
                    </Button>
                  </div>
                </section>
              </>
            )}

            {saveMutation.isError && (
              <div
                role="alert"
                className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-danger-border bg-danger-soft px-3 py-2 text-xs text-danger-soft-foreground"
              >
                <span>
                  {conflictError
                    ? '数据集版本已被其他人更新，请刷新最新策略后再保存。'
                    : saveMutation.error instanceof ApiError
                      ? saveMutation.error.message
                      : '保存授权策略失败，请稍后重试。'}
                </span>
                {conflictError && (
                  <Button
                    size="sm"
                    variant="outline"
                    onPress={() => {
                      saveMutation.reset()
                      void policiesQuery.refetch()
                    }}
                  >
                    <RefreshCw size={13} aria-hidden />
                    刷新最新策略
                  </Button>
                )}
              </div>
            )}
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button variant="ghost" isDisabled={saveMutation.isPending} onPress={close}>
              取消
            </Button>
            <Button
              variant="primary"
              isDisabled={policiesQuery.isLoading || policiesQuery.isError || saveMutation.isPending}
              onPress={() => {
                saveMutation.mutate()
              }}
            >
              保存授权策略
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
