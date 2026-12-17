import { Button, Chip, Input, Label, Modal, ProgressBar, TextArea } from '@heroui/react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Archive, Building2, RefreshCw, RotateCcw, Shield, Trash2, UserPlus, Users, Wallet } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { useStore } from 'zustand'
import type {
  AnalysisProjectItem,
  AnalysisProjectMemberInput,
  AnalysisProjectMemberItem,
  AnalysisProjectRole,
  ObjectGrantGranteeType,
} from '@/api/generated/model'
import {
  createAnalysisProject,
  getGetAnalysisProjectQueryKey,
  getListAnalysisProjectsQueryKey,
  replaceAnalysisProjectMembers,
  updateAnalysisProject,
  useGetAnalysisProject,
} from '@/api/generated/react-query/analysis/analysis'
import { hasPermission } from '@/components/common/Can'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProStatusDot } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import { formatCnyAmount } from '@/features/ai/constants'
import { useDepartmentTreeQuery } from '@/features/org/hooks'
import { flattenDepartmentTree } from '@/features/org/utils/department-tree'
import { useEmployeesListQuery } from '@/features/users/hooks'
import { ApiError } from '@/lib/api-client'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

export const PROJECT_ROLE_LABELS: Record<AnalysisProjectRole, string> = {
  owner: '负责人',
  editor: '编辑者',
  analyst: '分析师',
  viewer: '查看者',
}

const ROLE_OPTIONS: Array<{ value: AnalysisProjectRole; label: string }> = [
  { value: 'owner', label: '负责人（管理成员与项目）' },
  { value: 'editor', label: '编辑者（新建与编辑资产）' },
  { value: 'analyst', label: '分析师（新建与运行分析）' },
  { value: 'viewer', label: '查看者（只读与评论）' },
]

function isVersionConflict(error: unknown): boolean {
  return error instanceof ApiError && (error.code === 'OBJECT_VERSION_CONFLICT' || error.status === 409)
}

function isRevokedError(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 403 || error.status === 404)
}

function formatError(error: unknown, fallback: string): string {
  if (isVersionConflict(error)) {
    return '项目配置或成员已被其他人更新，请点击「刷新最新状态」后再保存。'
  }
  if (error instanceof ApiError) return error.message
  if (error instanceof Error) return error.message
  return fallback
}

function parseProjectBudgetInput(raw: string): { valid: boolean; value: string | null; error?: string } {
  const trimmed = raw.trim()
  if (!trimmed) return { valid: true, value: null }
  if (!/^\d+(?:\.\d{1,2})?$/.test(trimmed)) {
    return { valid: false, value: null, error: '项目月度预算上限须为最多保留两位小数的正数（留空表示不限）' }
  }
  const num = Number(trimmed)
  if (!Number.isFinite(num) || num <= 0 || num > 10_000_000) {
    return { valid: false, value: null, error: '项目月度预算上限须大于 0 且不超过 10,000,000 元' }
  }
  return { valid: true, value: trimmed }
}

export interface ProjectSharingModalProps {
  project: AnalysisProjectItem
  tenant: string | null
  onClose: () => void
  onUpdated?: (message?: string) => void
  onRevoked?: () => void
}

export function ProjectSharingModal({
  project: initialProject,
  tenant,
  onClose,
  onUpdated,
  onRevoked,
}: ProjectSharingModalProps) {
  const session = useStore(sessionManager.store, (s) => s.session)
  const permissions = session?.permissions
  const queryClient = useQueryClient()

  const detailQueryKey = withTenantQueryKey(getGetAnalysisProjectQueryKey(initialProject.id), tenant)
  const detailQuery = useGetAnalysisProject(initialProject.id, {
    query: {
      queryKey: detailQueryKey,
      enabled: Boolean(tenant),
      refetchOnMount: 'always',
      retry: false,
    },
  })

  const project = detailQuery.data?.status === 200 ? detailQuery.data.data : initialProject
  const canManageMembers = project.can_manage_members
  const isOwner = project.my_role === 'owner'

  const [lastDetailData, setLastDetailData] = useState(detailQuery.data)
  const [syncedVersion, setSyncedVersion] = useState<number>(project.version)
  const [syncedBudget, setSyncedBudget] = useState<string>(project.monthly_budget_cny ?? '')
  const [members, setMembers] = useState<AnalysisProjectMemberItem[]>(() => project.members ?? [])
  const [budgetInput, setBudgetInput] = useState<string>(() => project.monthly_budget_cny ?? '')
  const [budgetLocalError, setBudgetLocalError] = useState('')
  const [granteeType, setGranteeType] = useState<ObjectGrantGranteeType>('employee')
  const [keyword, setKeyword] = useState('')
  const [selectedGranteeId, setSelectedGranteeId] = useState('')
  const [selectedRole, setSelectedRole] = useState<AnalysisProjectRole>('analyst')
  const [includeDescendants, setIncludeDescendants] = useState(false)
  const [localHint, setLocalHint] = useState('')

  // 当服务端返回最新成员或版本号更新时同步本地编辑状态
  if (detailQuery.data !== lastDetailData) {
    setLastDetailData(detailQuery.data)
    if (detailQuery.data?.status === 200) {
      const latest = detailQuery.data.data
      setMembers(latest.members ?? [])
      const nextBudget = latest.monthly_budget_cny ?? ''
      if (latest.version !== syncedVersion || nextBudget !== syncedBudget) {
        setBudgetInput(nextBudget)
        setSyncedBudget(nextBudget)
        setBudgetLocalError('')
      }
      setSyncedVersion(latest.version)
    }
  }

  useEffect(() => {
    if (detailQuery.isError && isRevokedError(detailQuery.error)) {
      onRevoked?.()
    }
  }, [detailQuery.isError, detailQuery.error, onRevoked])

  const canReadEmployees = hasPermission(permissions, 'user:employee:read')
  const canReadDepartments = hasPermission(permissions, 'org:department:read')

  const employeesQuery = useEmployeesListQuery(
    { page: 1, page_size: 20, ...(keyword.trim() ? { keyword: keyword.trim() } : {}) },
    sessionManager,
    { enabled: canManageMembers && granteeType === 'employee' && canReadEmployees, retry: false },
  )
  const deptTreeQuery = useDepartmentTreeQuery(sessionManager, {
    enabled: canManageMembers && granteeType === 'department' && canReadDepartments,
  })

  const candidateOptions = useMemo(() => {
    const existingKeys = new Set(members.map((m) => `${m.grantee_type}:${m.grantee_id}`))
    if (granteeType === 'employee') {
      const list = employeesQuery.data?.status === 200 ? employeesQuery.data.data.items : []
      return list
        .filter((e) => !existingKeys.has(`employee:${e.employee_id}`))
        .map((e) => ({
          value: e.employee_id,
          label: e.employee_no ? `${e.display_name} · ${e.employee_no}` : e.display_name,
        }))
    }
    const flat = deptTreeQuery.data?.status === 200 ? flattenDepartmentTree(deptTreeQuery.data.data.root) : []
    return flat
      .filter((d) => !existingKeys.has(`department:${d.node.department_id}`))
      .map((d) => ({
        value: d.node.department_id,
        label: d.pathNames.join(' / '),
      }))
  }, [granteeType, employeesQuery.data, deptTreeQuery.data, members])

  const invalidateProjectQueries = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: withTenantQueryKey(getListAnalysisProjectsQueryKey(), tenant) }),
      queryClient.invalidateQueries({ queryKey: detailQueryKey }),
      queryClient.invalidateQueries({
        predicate: (q) => q.queryKey[0] === '/api/v1/tenant/analysis/canvases',
      }),
    ])
  }

  const saveMembersMutation = useMutation({
    mutationFn: async () => {
      const payloadMembers: AnalysisProjectMemberInput[] = members.map((m) => ({
        grantee_type: m.grantee_type,
        grantee_id: m.grantee_id,
        include_descendants: m.grantee_type === 'department' ? Boolean(m.include_descendants) : false,
        role: m.role,
      }))
      const res = await replaceAnalysisProjectMembers(project.id, {
        version: syncedVersion,
        members: payloadMembers,
      })
      if (res.status !== 200) throw new Error('保存项目成员失败')
      return res.data
    },
    onSuccess: async () => {
      await invalidateProjectQueries()
      onUpdated?.(`已更新项目「${project.name}」的成员与角色配置`)
      onClose()
    },
    onError: (err) => {
      if (isRevokedError(err)) onRevoked?.()
    },
  })

  const toggleArchiveMutation = useMutation({
    mutationFn: async () => {
      const nextStatus = project.status === 'archived' ? 'active' : 'archived'
      const res = await updateAnalysisProject(project.id, {
        status: nextStatus,
        version: syncedVersion,
      })
      if (res.status !== 200) throw new Error('更新项目状态失败')
      return nextStatus
    },
    onSuccess: async (nextStatus) => {
      await invalidateProjectQueries()
      onUpdated?.(
        nextStatus === 'archived' ? `已归档项目「${project.name}」` : `已恢复项目「${project.name}」为活跃状态`,
      )
    },
    onError: (err) => {
      if (isRevokedError(err)) onRevoked?.()
    },
  })

  const saveBudgetMutation = useMutation({
    mutationFn: async (nextCap: string | null) => {
      const res = await updateAnalysisProject(project.id, {
        monthly_budget_cny: nextCap,
        version: syncedVersion,
      })
      if (res.status !== 200) throw new Error('更新项目月度预算失败')
      return res.data
    },
    onSuccess: async () => {
      await invalidateProjectQueries()
      onUpdated?.(`已更新项目「${project.name}」的月度 AI 预算上限`)
    },
    onError: (err) => {
      if (isRevokedError(err)) onRevoked?.()
    },
  })

  const busy = saveMembersMutation.isPending || toggleArchiveMutation.isPending || saveBudgetMutation.isPending
  const activeError =
    saveMembersMutation.error ??
    toggleArchiveMutation.error ??
    saveBudgetMutation.error ??
    (detailQuery.isError ? detailQuery.error : null)
  const conflictError = isVersionConflict(activeError)

  const handleAddMember = () => {
    if (!selectedGranteeId) return
    const option = candidateOptions.find((o) => o.value === selectedGranteeId)
    if (!option) return
    setLocalHint('')
    setMembers((prev) => [
      ...prev,
      {
        grantee_type: granteeType,
        grantee_id: selectedGranteeId,
        include_descendants: granteeType === 'department' ? includeDescendants : false,
        role: selectedRole,
        display_name: option.label,
      },
    ])
    setSelectedGranteeId('')
    setIncludeDescendants(false)
  }

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !busy) onClose()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog
          aria-label={`项目共享与成员：${project.name}`}
          className="flex max-h-[min(85dvh,840px)] w-full max-w-[600px] flex-col overflow-hidden rounded-lg"
        >
          <Modal.Header className="shrink-0">
            <div className="flex flex-wrap items-center justify-between gap-2 pe-6">
              <div className="flex min-w-0 items-center gap-2">
                <Users size={16} className="shrink-0 text-link" aria-hidden />
                <Modal.Heading className="truncate">{project.name}</Modal.Heading>
              </div>
              <div className="flex items-center gap-1.5">
                <ProStatusDot
                  tone={project.status === 'active' ? 'success' : 'warning'}
                  label={project.status === 'active' ? '活跃' : '已归档'}
                />
                <Chip size="sm" variant="soft" color="accent">
                  我的角色：{PROJECT_ROLE_LABELS[project.my_role]}
                </Chip>
              </div>
            </div>
          </Modal.Header>

          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-sm">
            <div className="grid min-w-0 grid-cols-1 gap-4">
              {/* 项目元信息与安全边界说明 */}
              <div className="grid gap-1.5 rounded-md border border-separator bg-surface-secondary/50 p-3 text-xs">
                {project.description && <p className="text-foreground">{project.description}</p>}
                <div className="flex flex-wrap items-center justify-between gap-2 text-muted tabular-nums">
                  <span>
                    版本 v{formatNumber(syncedVersion)} · 更新于 {formatDateTimeMinute(project.updated_at)}
                  </span>
                  {isOwner && (
                    <Button
                      size="sm"
                      variant="ghost"
                      isDisabled={busy}
                      onPress={() => {
                        saveMembersMutation.reset()
                        toggleArchiveMutation.mutate()
                      }}
                    >
                      {project.status === 'archived' ? (
                        <>
                          <RotateCcw size={13} aria-hidden />
                          恢复活跃
                        </>
                      ) : (
                        <>
                          <Archive size={13} aria-hidden />
                          归档项目
                        </>
                      )}
                    </Button>
                  )}
                </div>
                <p className="flex items-start gap-1.5 text-[11px] text-muted">
                  <Shield size={12} className="mt-0.5 shrink-0 text-link" aria-hidden />
                  <span>
                    共享项目仅控制项目内画布、配方与评论的协作角色，不自动转授底层数据集读取权限；成员运行画布时按各自实时数据授权重算，移除成员后立即失效。
                  </span>
                </p>
              </div>

              {/* 项目月度 AI 金额预算与当月已用（BL-032D / Q54） */}
              {(() => {
                const usedStr = project.current_month_used_cost_cny ?? '0'
                const usedNum = Number(usedStr)
                const capNum = project.monthly_budget_cny ? Number(project.monthly_budget_cny) : null
                const pct = capNum && capNum > 0 ? Math.min(100, Math.round((Math.max(0, usedNum) / capNum) * 100)) : 0
                const barColor: 'accent' | 'warning' | 'danger' =
                  pct >= 95 ? 'danger' : pct >= 80 ? 'warning' : 'accent'
                return (
                  <section
                    aria-label="项目月度 AI 预算"
                    data-testid="project-budget-section"
                    className="grid gap-2.5 rounded-md border border-separator bg-surface p-3 text-xs"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <h3 className="flex items-center gap-1.5 font-semibold text-foreground">
                        <Wallet size={14} className="text-link" aria-hidden />
                        项目月度 AI 金额预算
                      </h3>
                      <Chip size="sm" variant="soft" color={capNum ? 'accent' : 'default'}>
                        {capNum ? `上限 ${formatCnyAmount(project.monthly_budget_cny ?? '0')}` : '未设上限'}
                      </Chip>
                    </div>
                    {capNum && capNum > 0 ? (
                      <ProgressBar value={pct} color={barColor} aria-label="项目本月 AI 金额预算使用进度">
                        <div className="mb-1 flex flex-wrap items-center justify-between gap-2 text-[11px]">
                          <Label className="text-muted">本月累计消费（自然月）</Label>
                          <span className="font-medium text-foreground tabular-nums">
                            已用 {formatCnyAmount(usedStr)} / 上限 {formatCnyAmount(project.monthly_budget_cny ?? '0')}
                            （{formatNumber(pct)}%）
                          </span>
                        </div>
                        <ProgressBar.Track>
                          <ProgressBar.Fill />
                        </ProgressBar.Track>
                      </ProgressBar>
                    ) : (
                      <p className="text-[11px] text-muted tabular-nums">
                        本月累计消费：{formatCnyAmount(usedStr)}（当前不限额，但仍持续累计台账）。
                      </p>
                    )}
                    {isOwner && project.status === 'active' ? (
                      <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
                        <label className="grid min-w-0 flex-1 gap-1 text-xs">
                          <span className="text-[11px] text-muted">调整项目月度上限（元，留空不限）</span>
                          <Input
                            type="text"
                            inputMode="decimal"
                            aria-label="项目月度 AI 预算上限（元）"
                            data-testid="project-monthly-budget-input"
                            placeholder="留空不限，例如 500.00"
                            disabled={busy}
                            value={budgetInput}
                            onChange={(e) => {
                              setBudgetInput(e.target.value)
                              setBudgetLocalError('')
                            }}
                          />
                        </label>
                        <Button
                          size="sm"
                          variant="secondary"
                          data-testid="project-monthly-budget-save-btn"
                          isDisabled={busy || conflictError}
                          isPending={saveBudgetMutation.isPending}
                          onPress={() => {
                            const parsed = parseProjectBudgetInput(budgetInput)
                            if (!parsed.valid) {
                              setBudgetLocalError(parsed.error ?? '预算格式无效')
                              return
                            }
                            setBudgetLocalError('')
                            saveMembersMutation.reset()
                            toggleArchiveMutation.reset()
                            saveBudgetMutation.mutate(parsed.value)
                          }}
                        >
                          保存预算
                        </Button>
                      </div>
                    ) : null}
                    {budgetLocalError ? (
                      <p role="alert" className="text-[11px] text-danger">
                        {budgetLocalError}
                      </p>
                    ) : null}
                  </section>
                )
              })()}

              {activeError && (
                <div
                  role="alert"
                  className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-danger-border bg-danger-soft px-3 py-2 text-xs text-danger-soft-foreground"
                >
                  <span>{formatError(activeError, '操作失败，请稍后重试')}</span>
                  {conflictError && (
                    <Button
                      size="sm"
                      variant="outline"
                      onPress={() => {
                        saveMembersMutation.reset()
                        toggleArchiveMutation.reset()
                        saveBudgetMutation.reset()
                        void detailQuery.refetch()
                      }}
                    >
                      <RefreshCw size={12} aria-hidden />
                      刷新最新状态
                    </Button>
                  )}
                </div>
              )}

              {/* 添加项目成员表单（仅活跃项目负责人可用） */}
              {canManageMembers ? (
                <section aria-label="添加项目成员" className="grid gap-2.5 rounded-md border border-separator p-3">
                  <h3 className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
                    <UserPlus size={14} className="text-link" aria-hidden />
                    添加协作成员
                  </h3>
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                    <ProSelect
                      label="成员类型"
                      searchable={false}
                      value={granteeType}
                      options={[
                        { value: 'employee', label: '员工' },
                        { value: 'department', label: '部门' },
                      ]}
                      onChange={(v) => {
                        setGranteeType(v === 'department' ? 'department' : 'employee')
                        setSelectedGranteeId('')
                        setIncludeDescendants(false)
                      }}
                    />
                    <ProSelect
                      label="项目角色"
                      searchable={false}
                      value={selectedRole}
                      options={ROLE_OPTIONS}
                      onChange={(v) => {
                        if (v === 'owner' || v === 'editor' || v === 'analyst' || v === 'viewer') {
                          setSelectedRole(v)
                        }
                      }}
                    />
                  </div>

                  {granteeType === 'employee' && !canReadEmployees && (
                    <p className="text-xs text-muted">当前账号无员工目录读取权限，无法搜索添加员工成员。</p>
                  )}
                  {granteeType === 'department' && !canReadDepartments && (
                    <p className="text-xs text-muted">当前账号无部门目录读取权限，无法选择部门成员。</p>
                  )}

                  {granteeType === 'employee' && canReadEmployees && (
                    <Input
                      aria-label="搜索员工成员"
                      placeholder="按姓名或工号搜索员工…"
                      value={keyword}
                      onChange={(e) => {
                        setKeyword(e.target.value)
                      }}
                    />
                  )}

                  {((granteeType === 'employee' && canReadEmployees) ||
                    (granteeType === 'department' && canReadDepartments)) && (
                    <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
                      <div className="min-w-0 flex-1">
                        <ProSelect
                          aria-label={granteeType === 'employee' ? '选择员工' : '选择部门'}
                          placeholder={granteeType === 'employee' ? '选择要添加的员工…' : '选择要添加的部门…'}
                          value={selectedGranteeId}
                          options={candidateOptions}
                          onChange={(val) => {
                            setSelectedGranteeId(val)
                          }}
                        />
                      </div>
                      <Button
                        size="sm"
                        variant="secondary"
                        isDisabled={!selectedGranteeId || busy}
                        onPress={handleAddMember}
                      >
                        添加
                      </Button>
                    </div>
                  )}

                  {granteeType === 'department' && canReadDepartments && (
                    <ProCheckbox
                      label="包含该部门的全部下级部门"
                      checked={includeDescendants}
                      onChange={setIncludeDescendants}
                    />
                  )}
                </section>
              ) : (
                <p className="rounded-md bg-surface-secondary/70 px-3 py-2 text-xs text-muted">
                  {project.status === 'archived'
                    ? '项目已归档，成员列表当前只读；负责人恢复项目为活跃状态后可调整成员。'
                    : '仅项目负责人可增删项目成员与调整协作角色。'}
                </p>
              )}

              {/* 现有成员列表 */}
              <section aria-label="项目成员列表" className="grid gap-2">
                <div className="flex items-center justify-between gap-2">
                  <h3 className="text-xs font-semibold text-foreground tabular-nums">
                    当前成员（{formatNumber(members.length)}）
                  </h3>
                  {localHint && <span className="text-xs text-warning-soft-foreground">{localHint}</span>}
                </div>
                {detailQuery.isLoading && members.length === 0 ? (
                  <p className="py-4 text-center text-xs text-muted">正在加载项目成员…</p>
                ) : members.length === 0 ? (
                  <p className="py-4 text-center text-xs text-muted">暂无成员记录</p>
                ) : (
                  <ul className="grid gap-1.5">
                    {members.map((member, index) => {
                      const label = member.display_name || (member.grantee_type === 'department' ? '部门' : '成员')
                      const ownerCount = members.filter((m) => m.role === 'owner').length
                      const isSoleOwner = member.role === 'owner' && ownerCount <= 1
                      return (
                        <li
                          key={`${member.grantee_type}:${member.grantee_id}`}
                          className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface px-3 py-2 text-xs"
                        >
                          <div className="flex min-w-0 flex-1 items-center gap-1.5">
                            {member.grantee_type === 'department' ? (
                              <Building2 size={13} className="shrink-0 text-muted" aria-hidden />
                            ) : (
                              <Users size={13} className="shrink-0 text-muted" aria-hidden />
                            )}
                            <span className="truncate font-medium text-foreground" title={label}>
                              {label}
                            </span>
                            <Chip size="sm" variant="soft" color="default" className="shrink-0">
                              {member.grantee_type === 'department' ? '部门' : '员工'}
                            </Chip>
                            {member.grantee_type === 'department' && member.include_descendants && (
                              <Chip size="sm" variant="soft" color="accent" className="shrink-0">
                                含下级
                              </Chip>
                            )}
                          </div>

                          {canManageMembers ? (
                            <div className="flex shrink-0 items-center gap-1.5">
                              <div className="w-40">
                                <ProSelect
                                  aria-label={`成员角色：${label}`}
                                  searchable={false}
                                  disabled={busy}
                                  value={member.role}
                                  options={ROLE_OPTIONS}
                                  onChange={(nextRole) => {
                                    if (
                                      nextRole !== 'owner' &&
                                      nextRole !== 'editor' &&
                                      nextRole !== 'analyst' &&
                                      nextRole !== 'viewer'
                                    )
                                      return
                                    if (isSoleOwner && nextRole !== 'owner') {
                                      setLocalHint('项目至少需保留一位负责人')
                                      return
                                    }
                                    setLocalHint('')
                                    setMembers((prev) =>
                                      prev.map((item, i) => (i === index ? { ...item, role: nextRole } : item)),
                                    )
                                  }}
                                />
                              </div>
                              <Button
                                size="sm"
                                variant="ghost"
                                isIconOnly
                                className="size-7 min-w-7 text-danger"
                                aria-label={`移除成员：${label}`}
                                isDisabled={busy || isSoleOwner}
                                onPress={() => {
                                  if (isSoleOwner) {
                                    setLocalHint('不能移除最后一位项目负责人')
                                    return
                                  }
                                  setLocalHint('')
                                  setMembers((prev) => prev.filter((_, i) => i !== index))
                                }}
                              >
                                <Trash2 size={13} aria-hidden />
                              </Button>
                            </div>
                          ) : (
                            <Chip size="sm" variant="soft" color={member.role === 'owner' ? 'accent' : 'default'}>
                              {PROJECT_ROLE_LABELS[member.role]}
                            </Chip>
                          )}
                        </li>
                      )
                    })}
                  </ul>
                )}
              </section>
            </div>
          </Modal.Body>

          <Modal.Footer className="shrink-0 flex-wrap items-center gap-2">
            <Button variant="ghost" isDisabled={busy} onPress={onClose}>
              {canManageMembers ? '取消' : '关闭'}
            </Button>
            {canManageMembers && (
              <Button
                variant="primary"
                isDisabled={busy || conflictError}
                isPending={saveMembersMutation.isPending}
                onPress={() => {
                  saveMembersMutation.mutate()
                }}
              >
                保存成员与角色
              </Button>
            )}
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

export interface CreateProjectModalProps {
  tenant: string | null
  onClose: () => void
  onCreated: (projectId: string, name: string) => void
}

export function CreateProjectModal({ tenant, onClose, onCreated }: CreateProjectModalProps) {
  const queryClient = useQueryClient()
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [monthlyBudgetInput, setMonthlyBudgetInput] = useState('')
  const [budgetValidationError, setBudgetValidationError] = useState('')

  const createMutation = useMutation({
    mutationFn: async (monthlyBudgetCny: string | null) => {
      const cleanName = name.trim()
      const cleanDesc = description.trim()
      const res = await createAnalysisProject({
        name: cleanName,
        description: cleanDesc ? cleanDesc : null,
        ...(monthlyBudgetCny !== null ? { monthly_budget_cny: monthlyBudgetCny } : {}),
        members: [],
      })
      if (res.status !== 200) throw new Error('创建分析项目失败')
      return { id: res.data.id, name: cleanName }
    },
    onSuccess: async ({ id, name: createdName }) => {
      await queryClient.invalidateQueries({
        queryKey: withTenantQueryKey(getListAnalysisProjectsQueryKey(), tenant),
      })
      onCreated(id, createdName)
      onClose()
    },
  })

  const busy = createMutation.isPending
  const errorText = createMutation.error ? formatError(createMutation.error, '创建分析项目失败') : ''

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !busy) onClose()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog
          aria-label="新建分析项目"
          className="flex max-h-[min(85dvh,840px)] w-full max-w-[480px] flex-col overflow-hidden rounded-lg"
        >
          <Modal.Header className="shrink-0">
            <Modal.Heading>新建分析项目</Modal.Heading>
          </Modal.Header>
          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-sm">
            <div className="grid gap-3">
              <p className="text-xs text-muted">
                分析项目用于集中管理协作画布、配方与项目成员角色；如需个人临时探索，也可直接使用「独立分析」。
              </p>
              <label className="grid gap-1 text-xs">
                <span className="font-medium text-foreground">项目名称</span>
                <Input
                  aria-label="项目名称"
                  placeholder="例如：华东季度市场价格监测"
                  maxLength={80}
                  disabled={busy}
                  value={name}
                  onChange={(e) => {
                    setName(e.target.value)
                  }}
                />
              </label>
              <label className="grid gap-1 text-xs">
                <span className="font-medium text-foreground">项目说明（选填）</span>
                <TextArea
                  aria-label="项目说明"
                  placeholder="简述项目分析目标、数据口径或协作范围…"
                  rows={3}
                  maxLength={255}
                  disabled={busy}
                  value={description}
                  onChange={(e) => {
                    setDescription(e.target.value)
                  }}
                />
              </label>
              <label className="grid gap-1 text-xs">
                <span className="font-medium text-foreground">项目月度 AI 预算上限（元，选填，留空不限）</span>
                <Input
                  type="text"
                  inputMode="decimal"
                  aria-label="项目月度 AI 预算上限（元）"
                  data-testid="create-project-monthly-budget-input"
                  placeholder="留空不限，例如 500.00"
                  disabled={busy}
                  value={monthlyBudgetInput}
                  onChange={(e) => {
                    setMonthlyBudgetInput(e.target.value)
                    setBudgetValidationError('')
                  }}
                />
              </label>
              {(budgetValidationError || errorText) && (
                <p role="alert" className="rounded-md bg-danger-soft px-3 py-2 text-xs text-danger-soft-foreground">
                  {budgetValidationError || errorText}
                </p>
              )}
            </div>
          </Modal.Body>
          <Modal.Footer className="shrink-0 flex-wrap items-center gap-2">
            <Button variant="ghost" isDisabled={busy} onPress={onClose}>
              取消
            </Button>
            <Button
              variant="primary"
              isDisabled={busy || !name.trim()}
              isPending={busy}
              onPress={() => {
                const parsed = parseProjectBudgetInput(monthlyBudgetInput)
                if (!parsed.valid) {
                  setBudgetValidationError(parsed.error ?? '预算格式无效')
                  return
                }
                setBudgetValidationError('')
                createMutation.mutate(parsed.value)
              }}
            >
              创建项目
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
