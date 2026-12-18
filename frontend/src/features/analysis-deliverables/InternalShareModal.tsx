/**
 * 分析资产（画布 / 多画布仪表盘 / 协作分析报告）细粒度内部分享弹窗（Q47 / BL-020）。
 *
 * 严格遵循 ADR 0024 与 BL-020 边界：
 * - 支持按员工、部门（可选含下级部门）、角色、分析项目四种主体精细授权；
 * - 独立控制 6 项资产操作开关：查看（必选）、交互、运行、编辑、导出、再次分享；
 * - 明确声明内部分享仅控制资产操作边界，绝不转授底层数据访问权限；
 * - 非所有者再分享者仅可勾选不超过自身能力上限（my_capabilities）的开关，且不可修改/删除他人授予条目；
 * - 每次打开均强制按租户 + 账号隔离拉取最新配置，403/404 时隐藏旧数据，409 时提示一键刷新。
 */

import { Alert, Button, Chip, Input, Modal, Spinner } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Building2, FolderKanban, Lock, Plus, RefreshCw, Shield, ShieldAlert, Trash2, User, Users } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  AnalysisShareAssetType,
  AnalysisShareGranteeType,
  ErrorCode,
  type InternalShareCapabilitiesView,
  type InternalShareEntryInput,
  type InternalShareEntryItem,
  type InternalShareListResponse,
} from '@/api/generated/model'
import {
  getListAnalysisCanvasesQueryKey,
  getListAnalysisDashboardsQueryKey,
  getListAnalysisInternalSharesQueryKey,
  getListAnalysisProjectsQueryKey,
  getListAnalysisReportsQueryKey,
  useListAnalysisInternalShares,
  useListAnalysisProjects,
  useReplaceAnalysisInternalShares,
} from '@/api/generated/react-query/analysis/analysis'
import { getListRolesQueryKey, useListRoles } from '@/api/generated/react-query/roles/roles'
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

export interface InternalShareModalProps {
  isOpen: boolean
  assetType: AnalysisShareAssetType
  assetId: string
  assetName: string
  onClose: () => void
  onSaved?: (response: InternalShareListResponse) => void
}

interface DraftShareRow {
  grantee_type: AnalysisShareGranteeType
  grantee_id: string
  display_name: string
  include_descendants: boolean
  can_view: boolean
  can_interact: boolean
  can_run: boolean
  can_edit: boolean
  can_export: boolean
  can_reshare: boolean
  granted_by_display_name: string
  can_modify: boolean
}

type ToggleKey = 'can_interact' | 'can_run' | 'can_edit' | 'can_export' | 'can_reshare'

const ASSET_TYPE_LABELS: Readonly<Record<AnalysisShareAssetType, string>> = {
  [AnalysisShareAssetType.canvas]: '分析画布',
  [AnalysisShareAssetType.dashboard]: '多画布仪表盘',
  [AnalysisShareAssetType.report]: '协作分析报告',
}

const GRANTEE_TYPE_LABELS: Readonly<Record<AnalysisShareGranteeType, string>> = {
  [AnalysisShareGranteeType.employee]: '员工',
  [AnalysisShareGranteeType.department]: '部门',
  [AnalysisShareGranteeType.role]: '角色',
  [AnalysisShareGranteeType.project]: '分析项目',
}

const GRANTEE_TYPE_OPTIONS: ProSelectOption[] = [
  { value: AnalysisShareGranteeType.employee, label: '指定员工' },
  { value: AnalysisShareGranteeType.department, label: '指定部门' },
  { value: AnalysisShareGranteeType.role, label: '指定角色' },
  { value: AnalysisShareGranteeType.project, label: '指定分析项目' },
]

const CAPABILITY_TOGGLES: ReadonlyArray<{ key: ToggleKey; label: string; hint: string }> = [
  { key: 'can_interact', label: '交互', hint: '允许筛选联动、参数填写与节点批注' },
  { key: 'can_run', label: '运行', hint: '允许按本人数据权限触发实时计算或刷新' },
  { key: 'can_edit', label: '编辑', hint: '允许修改资产配置与保存新版本' },
  { key: 'can_export', label: '导出', hint: '允许导出分析结果或静态报告快照' },
  { key: 'can_reshare', label: '再次分享', hint: '允许在不超出自身能力范围内继续向他人分享' },
]

function toDraftRow(item: InternalShareEntryItem): DraftShareRow {
  return {
    grantee_type: item.grantee_type,
    grantee_id: item.grantee_id,
    display_name: item.display_name,
    include_descendants: Boolean(item.include_descendants),
    can_view: item.can_view ?? true,
    can_interact: Boolean(item.can_interact),
    can_run: Boolean(item.can_run),
    can_edit: Boolean(item.can_edit),
    can_export: Boolean(item.can_export),
    can_reshare: Boolean(item.can_reshare),
    granted_by_display_name: item.granted_by_display_name,
    can_modify: item.can_modify ?? true,
  }
}

function toEntryInput(row: DraftShareRow): InternalShareEntryInput {
  return {
    grantee_type: row.grantee_type,
    grantee_id: row.grantee_id,
    include_descendants: row.grantee_type === AnalysisShareGranteeType.department ? row.include_descendants : false,
    can_view: true,
    can_interact: row.can_interact,
    can_run: row.can_run,
    can_edit: row.can_edit,
    can_export: row.can_export,
    can_reshare: row.can_reshare,
  }
}

function formatShareError(error: unknown, fallback: string): string {
  if (error instanceof ApiError) {
    if (error.code === ErrorCode.OBJECT_VERSION_CONFLICT) {
      return '该资产的分享配置或版本已被他人更新，请先点击「刷新最新配置」后再保存。'
    }
    if (error.message) return error.message
  }
  if (error instanceof Error && error.message) return error.message
  return fallback
}

function GranteeIcon({ type }: { type: AnalysisShareGranteeType }) {
  if (type === AnalysisShareGranteeType.employee) return <User className="size-3.5 shrink-0 text-muted" aria-hidden />
  if (type === AnalysisShareGranteeType.department) {
    return <Building2 className="size-3.5 shrink-0 text-muted" aria-hidden />
  }
  if (type === AnalysisShareGranteeType.role) return <Shield className="size-3.5 shrink-0 text-muted" aria-hidden />
  return <FolderKanban className="size-3.5 shrink-0 text-muted" aria-hidden />
}

function InternalShareModalContent({
  assetType,
  assetId,
  assetName,
  tenantId,
  accountId,
  onClose,
  onSaved,
}: Omit<InternalShareModalProps, 'isOpen'> & {
  tenantId: string | null
  accountId: string | null
}) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)

  const canReadEmployees = hasPermission(permissions, 'user:employee:read')
  const canReadDepartments = hasPermission(permissions, 'org:department:read')
  const canReadRoles = hasPermission(permissions, 'role:role:read')

  const sharesQueryKey = useMemo(
    () => [...withTenantQueryKey(getListAnalysisInternalSharesQueryKey(assetType, assetId), tenantId), accountId ?? ''],
    [assetType, assetId, tenantId, accountId],
  )

  const sharesQuery = useListAnalysisInternalShares(assetType, assetId, {
    query: {
      enabled: Boolean(assetId),
      queryKey: sharesQueryKey,
      refetchOnMount: 'always',
      gcTime: 0,
      retry: false,
    },
  })

  const replaceMutation = useReplaceAnalysisInternalShares()

  const [syncedData, setSyncedData] = useState(sharesQuery.data)
  const [assetVersion, setAssetVersion] = useState<number>(1)
  const [myCaps, setMyCaps] = useState<InternalShareCapabilitiesView | null>(null)
  const [rows, setRows] = useState<DraftShareRow[]>([])
  const [dirty, setDirty] = useState(false)

  // 新增分享对象表单状态
  const [granteeType, setGranteeType] = useState<AnalysisShareGranteeType>(AnalysisShareGranteeType.employee)
  const [empKeyword, setEmpKeyword] = useState('')
  const [selectedGranteeId, setSelectedGranteeId] = useState('')
  const [includeDescendants, setIncludeDescendants] = useState(false)
  const [draftCaps, setDraftCaps] = useState<Record<ToggleKey, boolean>>({
    can_interact: true,
    can_run: false,
    can_edit: false,
    can_export: false,
    can_reshare: false,
  })
  const [formError, setFormError] = useState('')
  const [saveError, setSaveError] = useState('')
  const [isVersionConflict, setIsVersionConflict] = useState(false)

  if (sharesQuery.data !== syncedData) {
    setSyncedData(sharesQuery.data)
    if (sharesQuery.data?.status === 200) {
      const payload = sharesQuery.data.data
      setAssetVersion(payload.asset_version)
      setMyCaps(payload.my_capabilities)
      setRows((payload.items ?? []).map(toDraftRow))
      setDirty(false)
      setSaveError('')
      setIsVersionConflict(false)
      // 按当前操作者上限裁剪默认新增开关
      setDraftCaps((prev) => ({
        can_interact: prev.can_interact && payload.my_capabilities.can_interact,
        can_run: prev.can_run && payload.my_capabilities.can_run,
        can_edit: prev.can_edit && payload.my_capabilities.can_edit,
        can_export: prev.can_export && payload.my_capabilities.can_export,
        can_reshare: prev.can_reshare && payload.my_capabilities.can_reshare,
      }))
    }
  }

  const employeesQuery = useEmployeesListQuery(
    { page: 1, page_size: 50, ...(empKeyword.trim() ? { keyword: empKeyword.trim() } : {}) },
    sessionManager,
    { enabled: granteeType === AnalysisShareGranteeType.employee && canReadEmployees, retry: false },
  )
  const deptTreeQuery = useDepartmentTreeQuery(sessionManager, {
    enabled: granteeType === AnalysisShareGranteeType.department && canReadDepartments,
  })
  const rolesQuery = useListRoles(
    { page: 1, page_size: 100 },
    {
      query: {
        enabled: granteeType === AnalysisShareGranteeType.role && canReadRoles,
        queryKey: withTenantQueryKey(getListRolesQueryKey({ page: 1, page_size: 100 }), tenantId),
        retry: false,
      },
    },
  )
  const projectsQuery = useListAnalysisProjects({
    query: {
      enabled: granteeType === AnalysisShareGranteeType.project,
      queryKey: withTenantQueryKey(getListAnalysisProjectsQueryKey(), tenantId),
      retry: false,
    },
  })

  const employeeOptions = useMemo<ProSelectOption[]>(() => {
    if (employeesQuery.data?.status !== 200) return []
    return employeesQuery.data.data.items.map((e) => ({
      value: e.employee_id,
      label: e.employee_no ? `${e.display_name} · ${e.employee_no}` : e.display_name,
    }))
  }, [employeesQuery.data])

  const departmentOptions = useMemo<ProSelectOption[]>(() => {
    if (deptTreeQuery.data?.status !== 200) return []
    return flattenDepartmentTree(deptTreeQuery.data.data.root).map((d) => ({
      value: d.node.department_id,
      label: d.pathNames.join(' / '),
    }))
  }, [deptTreeQuery.data])

  const roleOptions = useMemo<ProSelectOption[]>(() => {
    if (rolesQuery.data?.status !== 200) return []
    return rolesQuery.data.data.items.map((r) => ({
      value: r.role_id,
      label: `${r.name}（${r.code}）`,
    }))
  }, [rolesQuery.data])

  const projectOptions = useMemo<ProSelectOption[]>(() => {
    if (projectsQuery.data?.status !== 200) return []
    return projectsQuery.data.data.items.map((p) => ({
      value: p.id,
      label: p.status === 'archived' ? `${p.name}（已归档）` : p.name,
    }))
  }, [projectsQuery.data])

  const subjectOptions = useMemo<ProSelectOption[]>(() => {
    if (granteeType === AnalysisShareGranteeType.employee) return employeeOptions
    if (granteeType === AnalysisShareGranteeType.department) return departmentOptions
    if (granteeType === AnalysisShareGranteeType.role) return roleOptions
    return projectOptions
  }, [granteeType, employeeOptions, departmentOptions, roleOptions, projectOptions])

  const subjectPickerDeniedHint = useMemo(() => {
    if (granteeType === AnalysisShareGranteeType.employee && !canReadEmployees) {
      return '当前账号缺少员工名录查看权限（user:employee:read），请切换其他主体类型或联系管理员授权。'
    }
    if (granteeType === AnalysisShareGranteeType.department && !canReadDepartments) {
      return '当前账号缺少部门树查看权限（org:department:read），请切换其他主体类型或联系管理员授权。'
    }
    if (granteeType === AnalysisShareGranteeType.role && !canReadRoles) {
      return '当前账号缺少角色列表查看权限（role:role:read），请切换其他主体类型或联系管理员授权。'
    }
    return ''
  }, [granteeType, canReadEmployees, canReadDepartments, canReadRoles])

  const applyPreset = (preset: 'view' | 'interact' | 'run_export' | 'edit') => {
    if (!myCaps) return
    if (preset === 'view') {
      setDraftCaps({
        can_interact: false,
        can_run: false,
        can_edit: false,
        can_export: false,
        can_reshare: false,
      })
    } else if (preset === 'interact') {
      setDraftCaps({
        can_interact: myCaps.can_interact,
        can_run: myCaps.can_run,
        can_edit: false,
        can_export: false,
        can_reshare: false,
      })
    } else if (preset === 'run_export') {
      setDraftCaps({
        can_interact: myCaps.can_interact,
        can_run: myCaps.can_run,
        can_edit: false,
        can_export: myCaps.can_export,
        can_reshare: false,
      })
    } else {
      setDraftCaps({
        can_interact: myCaps.can_interact,
        can_run: myCaps.can_run,
        can_edit: myCaps.can_edit,
        can_export: myCaps.can_export,
        can_reshare: false,
      })
    }
  }

  const handleAddRow = () => {
    setFormError('')
    setSaveError('')
    if (!selectedGranteeId) {
      setFormError(`请先选择要分享的${GRANTEE_TYPE_LABELS[granteeType]}`)
      return
    }
    const duplicated = rows.some((r) => r.grantee_type === granteeType && r.grantee_id === selectedGranteeId)
    if (duplicated) {
      setFormError('该主体已在下方分享清单中，请直接在列表中调整能力开关。')
      return
    }
    const label = subjectOptions.find((o) => o.value === selectedGranteeId)?.label ?? selectedGranteeId
    const nextRow: DraftShareRow = {
      grantee_type: granteeType,
      grantee_id: selectedGranteeId,
      display_name: label,
      include_descendants: granteeType === AnalysisShareGranteeType.department ? includeDescendants : false,
      can_view: true,
      can_interact: Boolean(myCaps?.can_interact && draftCaps.can_interact),
      can_run: Boolean(myCaps?.can_run && draftCaps.can_run),
      can_edit: Boolean(myCaps?.can_edit && draftCaps.can_edit),
      can_export: Boolean(myCaps?.can_export && draftCaps.can_export),
      can_reshare: Boolean(myCaps?.can_reshare && draftCaps.can_reshare),
      granted_by_display_name: '本次新增',
      can_modify: true,
    }
    setRows((prev) => [...prev, nextRow])
    setSelectedGranteeId('')
    setIncludeDescendants(false)
    setDirty(true)
  }

  const handleToggleRowCap = (index: number, key: ToggleKey, next: boolean) => {
    if (!myCaps || !myCaps[key]) return
    setRows((prev) => prev.map((row, idx) => (idx === index && row.can_modify ? { ...row, [key]: next } : row)))
    setDirty(true)
  }

  const handleToggleRowDescendants = (index: number, next: boolean) => {
    setRows((prev) =>
      prev.map((row, idx) =>
        idx === index && row.can_modify && row.grantee_type === AnalysisShareGranteeType.department
          ? { ...row, include_descendants: next }
          : row,
      ),
    )
    setDirty(true)
  }

  const handleRemoveRow = (index: number) => {
    setRows((prev) => prev.filter((row, idx) => idx !== index || !row.can_modify))
    setDirty(true)
  }

  const handleSave = () => {
    setSaveError('')
    setIsVersionConflict(false)
    replaceMutation.mutate(
      {
        assetType,
        assetId,
        data: {
          expected_version: assetVersion,
          items: rows.map(toEntryInput),
        },
      },
      {
        onSuccess: (res) => {
          if (res.status === 200) {
            setAssetVersion(res.data.asset_version)
            setMyCaps(res.data.my_capabilities)
            setRows((res.data.items ?? []).map(toDraftRow))
            setDirty(false)
            void queryClient.invalidateQueries({ queryKey: sharesQueryKey })
            if (assetType === AnalysisShareAssetType.canvas) {
              void queryClient.invalidateQueries({
                queryKey: withTenantQueryKey(getListAnalysisCanvasesQueryKey(), tenantId),
              })
            } else if (assetType === AnalysisShareAssetType.dashboard) {
              void queryClient.invalidateQueries({
                queryKey: withTenantQueryKey(getListAnalysisDashboardsQueryKey(), tenantId),
              })
            } else {
              void queryClient.invalidateQueries({
                queryKey: withTenantQueryKey(getListAnalysisReportsQueryKey(), tenantId),
              })
            }
            onSaved?.(res.data)
            onClose()
          }
        },
        onError: (err) => {
          if (err instanceof ApiError && err.code === ErrorCode.OBJECT_VERSION_CONFLICT) {
            setIsVersionConflict(true)
          }
          setSaveError(formatShareError(err, '保存内部分享配置失败'))
        },
      },
    )
  }

  const resolvedTitle = sharesQuery.data?.status === 200 ? sharesQuery.data.data.asset_name : assetName
  const accessDeniedOrFailed = sharesQuery.isError

  return (
    <>
      <Modal.Header className="flex flex-col gap-1 border-b border-separator pb-3">
        <div className="flex items-center gap-2">
          <Users className="size-4 text-accent" aria-hidden />
          <Modal.Heading className="text-base font-semibold text-foreground">
            细粒度内部分享 · {ASSET_TYPE_LABELS[assetType]}
          </Modal.Heading>
        </div>
        <p className="truncate text-xs text-muted">
          目标资产：{resolvedTitle}
          {!accessDeniedOrFailed && sharesQuery.data?.status === 200
            ? ` · 当前版本 v${formatNumber(assetVersion)}`
            : ''}
        </p>
      </Modal.Header>

      <Modal.Body className="flex max-h-[70vh] flex-col gap-3.5 overflow-y-auto py-3.5">
        <Alert status="accent" data-testid="internal-share-boundary-notice">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title className="text-xs font-semibold">资产权限与底层数据权限严格分离</Alert.Title>
            <Alert.Description className="text-xs">
              内部分享仅控制受权主体对该{ASSET_TYPE_LABELS[assetType]}
              的操作边界（查看、交互、运行、编辑、导出、再次分享），
              <strong>不会转授任何底层数据源或数据集的访问权限</strong>；运行与导出仍按操作人本人实时数据策略逐源核验。
            </Alert.Description>
          </Alert.Content>
        </Alert>

        {sharesQuery.isPending ? (
          <div className="flex items-center justify-center gap-2 py-10 text-sm text-muted">
            <Spinner size="sm" />
            <span>正在加载最新分享配置…</span>
          </div>
        ) : accessDeniedOrFailed ? (
          <div
            role="alert"
            data-testid="internal-share-load-error"
            className="flex flex-col items-center gap-2 rounded-lg border border-danger-border bg-danger-soft p-6 text-center"
          >
            <ShieldAlert className="size-6 text-danger-soft-foreground" aria-hidden />
            <p className="text-sm font-semibold text-danger-soft-foreground">
              {formatShareError(sharesQuery.error, '当前无权查看或管理该资产的内部分享')}
            </p>
            <p className="max-w-md text-xs text-danger-soft-foreground">
              如需调整分享配置，请确认具备该资产的所有权（含画布管理权限）或已被授予「再次分享」能力。
            </p>
          </div>
        ) : (
          <>
            {myCaps && !myCaps.can_manage_all_entries ? (
              <Alert status="warning" data-testid="internal-share-resharer-ceiling-notice">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title className="text-xs font-semibold">当前以「再次分享者」身份管理</Alert.Title>
                  <Alert.Description className="text-xs">
                    您仅可新增或修改由本人授予的条目，且授予的能力不得超出您自身有效上限；不可向本人或本人所属部门/角色/项目重复授权，也不可改动他人授予的条目。
                  </Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}

            {/* 新增分享主体卡片 */}
            <div className="flex flex-col gap-3 rounded-lg border border-separator bg-surface-secondary/50 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-xs font-semibold text-foreground">添加分享对象</span>
                <div className="flex flex-wrap items-center gap-1">
                  <span className="text-[11px] text-muted">快捷组合：</span>
                  <Button
                    size="sm"
                    variant="ghost"
                    className="h-6 px-2 text-xs"
                    onPress={() => {
                      applyPreset('view')
                    }}
                  >
                    仅查看
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    className="h-6 px-2 text-xs"
                    isDisabled={!myCaps?.can_interact && !myCaps?.can_run}
                    onPress={() => {
                      applyPreset('interact')
                    }}
                  >
                    交互运行
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    className="h-6 px-2 text-xs"
                    isDisabled={!myCaps?.can_export}
                    onPress={() => {
                      applyPreset('run_export')
                    }}
                  >
                    运行导出
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    className="h-6 px-2 text-xs"
                    isDisabled={!myCaps?.can_edit}
                    onPress={() => {
                      applyPreset('edit')
                    }}
                  >
                    协作编辑
                  </Button>
                </div>
              </div>

              <div className="grid grid-cols-1 gap-2 sm:grid-cols-[150px_minmax(0,1fr)]">
                <ProSelect
                  label="主体类型"
                  size="sm"
                  aria-label="分享主体类型"
                  options={GRANTEE_TYPE_OPTIONS}
                  value={granteeType}
                  onChange={(val) => {
                    const nextType = (val || AnalysisShareGranteeType.employee) as AnalysisShareGranteeType
                    setGranteeType(nextType)
                    setSelectedGranteeId('')
                    setIncludeDescendants(false)
                    setFormError('')
                  }}
                />
                <div className="flex flex-col gap-1.5">
                  {granteeType === AnalysisShareGranteeType.employee && canReadEmployees ? (
                    <Input
                      aria-label="搜索员工姓名或工号"
                      placeholder="按姓名或工号筛选员工…"
                      value={empKeyword}
                      onChange={(e) => {
                        setEmpKeyword(e.target.value)
                      }}
                    />
                  ) : null}
                  <ProSelect
                    label={`选择${GRANTEE_TYPE_LABELS[granteeType]}`}
                    size="sm"
                    aria-label={`选择${GRANTEE_TYPE_LABELS[granteeType]}`}
                    placeholder={
                      subjectPickerDeniedHint ? '缺少对应目录读权' : `请选择${GRANTEE_TYPE_LABELS[granteeType]}`
                    }
                    options={subjectOptions}
                    value={selectedGranteeId}
                    disabled={Boolean(subjectPickerDeniedHint)}
                    onChange={(val) => {
                      setSelectedGranteeId(val)
                      setFormError('')
                    }}
                  />
                </div>
              </div>

              {subjectPickerDeniedHint ? <p className="text-xs text-warning">{subjectPickerDeniedHint}</p> : null}

              {granteeType === AnalysisShareGranteeType.department ? (
                <div>
                  <ProCheckbox
                    checked={includeDescendants}
                    onChange={setIncludeDescendants}
                    label="同时覆盖该部门下属所有子部门成员"
                  />
                </div>
              ) : null}

              <div className="flex flex-wrap items-center gap-x-4 gap-y-2 border-t border-separator/70 pt-2.5">
                <ProCheckbox checked disabled onChange={() => {}} label="查看（必选）" />
                {CAPABILITY_TOGGLES.map((cap) => {
                  const allowedByCeiling = Boolean(myCaps?.[cap.key])
                  return (
                    <ProCheckbox
                      key={cap.key}
                      checked={allowedByCeiling && draftCaps[cap.key]}
                      disabled={!allowedByCeiling}
                      onChange={(checked) => {
                        setDraftCaps((prev) => ({ ...prev, [cap.key]: checked }))
                      }}
                      label={allowedByCeiling ? cap.label : `${cap.label}（超出上限）`}
                    />
                  )
                })}
              </div>

              {formError ? (
                <p role="alert" className="text-xs text-danger">
                  {formError}
                </p>
              ) : null}

              <div className="flex justify-end">
                <Button
                  type="button"
                  size="sm"
                  variant="secondary"
                  data-testid="internal-share-add-btn"
                  isDisabled={!selectedGranteeId || Boolean(subjectPickerDeniedHint)}
                  onPress={handleAddRow}
                >
                  <Plus className="size-3.5" aria-hidden />
                  <span>加入分享列表</span>
                </Button>
              </div>
            </div>

            {/* 已配置分享清单 */}
            <div className="flex flex-col gap-2">
              <div className="flex items-center justify-between">
                <span className="text-xs font-semibold text-foreground">
                  已生效分享对象（{formatNumber(rows.length)}）
                </span>
                {dirty ? (
                  <Chip size="sm" variant="soft" color="warning">
                    有未保存变更
                  </Chip>
                ) : null}
              </div>

              {rows.length === 0 ? (
                <div className="rounded-lg border border-dashed border-separator p-5 text-center text-xs text-muted">
                  暂未配置内部分享对象。当前仅资产所有者（及所属项目授权成员）可访问。
                </div>
              ) : (
                <div className="flex flex-col gap-2" data-testid="internal-share-list">
                  {rows.map((row, idx) => (
                    <div
                      key={`${row.grantee_type}:${row.grantee_id}`}
                      data-testid={`internal-share-row-${row.grantee_type}-${row.grantee_id}`}
                      className="flex flex-col gap-2 rounded-lg border border-separator bg-surface p-3"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                          <GranteeIcon type={row.grantee_type} />
                          <Chip size="sm" variant="soft" color="default">
                            {GRANTEE_TYPE_LABELS[row.grantee_type]}
                          </Chip>
                          <span className="truncate text-sm font-medium text-foreground">{row.display_name}</span>
                          {row.grantee_type === AnalysisShareGranteeType.department && row.include_descendants ? (
                            <Chip size="sm" variant="soft" color="accent">
                              含下级部门
                            </Chip>
                          ) : null}
                          {!row.can_modify ? (
                            <Chip size="sm" variant="soft" color="warning">
                              <Lock className="me-1 inline size-3" aria-hidden />
                              他人授予（不可修改）
                            </Chip>
                          ) : null}
                        </div>
                        <div className="flex items-center gap-2">
                          <span className="text-[11px] text-muted">授予人：{row.granted_by_display_name}</span>
                          {row.can_modify ? (
                            <Button
                              type="button"
                              size="sm"
                              variant="ghost"
                              className="h-7 px-2 text-xs text-danger"
                              aria-label={`移除分享对象 ${row.display_name}`}
                              onPress={() => {
                                handleRemoveRow(idx)
                              }}
                            >
                              <Trash2 className="size-3.5" aria-hidden />
                              <span>移除</span>
                            </Button>
                          ) : null}
                        </div>
                      </div>

                      <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 border-t border-separator/60 pt-2">
                        <ProCheckbox checked disabled onChange={() => {}} label="查看" />
                        {CAPABILITY_TOGGLES.map((cap) => {
                          const canToggle = row.can_modify && Boolean(myCaps?.[cap.key])
                          return (
                            <ProCheckbox
                              key={cap.key}
                              checked={row[cap.key]}
                              disabled={!canToggle}
                              onChange={(checked) => {
                                handleToggleRowCap(idx, cap.key, checked)
                              }}
                              label={cap.label}
                            />
                          )
                        })}
                        {row.grantee_type === AnalysisShareGranteeType.department && row.can_modify ? (
                          <ProCheckbox
                            checked={row.include_descendants}
                            onChange={(checked) => {
                              handleToggleRowDescendants(idx, checked)
                            }}
                            label="含下级"
                          />
                        ) : null}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>

            {saveError ? (
              <Alert status="danger" data-testid="internal-share-save-error">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title className="text-xs font-semibold">{saveError}</Alert.Title>
                  {isVersionConflict ? (
                    <div className="mt-2">
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        onPress={() => {
                          void sharesQuery.refetch()
                        }}
                      >
                        <RefreshCw className="size-3.5" aria-hidden />
                        <span>刷新最新配置</span>
                      </Button>
                    </div>
                  ) : null}
                </Alert.Content>
              </Alert>
            ) : null}
          </>
        )}
      </Modal.Body>

      <Modal.Footer className="flex items-center justify-end gap-2 border-t border-separator pt-3">
        <Button type="button" variant="outline" isDisabled={replaceMutation.isPending} onPress={onClose}>
          关闭
        </Button>
        {!accessDeniedOrFailed && sharesQuery.data?.status === 200 ? (
          <Button
            type="button"
            variant="primary"
            data-testid="internal-share-save-btn"
            isPending={replaceMutation.isPending}
            isDisabled={!dirty || replaceMutation.isPending}
            onPress={handleSave}
          >
            保存内部分享
          </Button>
        ) : null}
      </Modal.Footer>
    </>
  )
}

export function InternalShareModal({
  isOpen,
  assetType,
  assetId,
  assetName,
  onClose,
  onSaved,
}: InternalShareModalProps) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const accountId = useStore(sessionManager.store, (state) => state.session?.account.account_id ?? null)

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="w-full max-w-[760px] rounded-lg">
          <Modal.CloseTrigger />
          {isOpen ? (
            <InternalShareModalContent
              key={`${assetType}:${assetId}:${tenantId ?? ''}:${accountId ?? ''}`}
              assetType={assetType}
              assetId={assetId}
              assetName={assetName}
              tenantId={tenantId}
              accountId={accountId}
              onClose={onClose}
              onSaved={onSaved}
            />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

export default InternalShareModal
