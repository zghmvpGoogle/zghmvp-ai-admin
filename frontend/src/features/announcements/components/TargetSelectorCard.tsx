import { Alert, Button, Card, Input, Spinner, Switch } from '@heroui/react'
import { Plus, Trash2, Users } from 'lucide-react'
import { useState } from 'react'

import {
  AnnouncementTargetOptionType,
  ObjectGrantAccessLevel,
  ObjectGrantGranteeType,
  type AnnouncementTargets,
  type CollaboratorGrantView,
  type DepartmentTargetItem,
  type PlatformAnnouncementTargets,
  type TargetOptionItem,
} from '@/api/generated/model'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProChip } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import type { AnnouncementsWorkspace } from '@/features/announcements/constants'
import {
  useAnnouncementTargetOptionsQuery,
  useUpdateAnnouncementCollaboratorsMutation,
} from '@/features/announcements/hooks'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface TargetSelectorCardProps {
  workspace: AnnouncementsWorkspace
  tenantTargets: AnnouncementTargets
  platformTargets: PlatformAnnouncementTargets
  onTenantTargetsChange: (next: AnnouncementTargets) => void
  onPlatformTargetsChange: (next: PlatformAnnouncementTargets) => void
  isReadOnly?: boolean
  sessionManager?: SessionManager
}

const TENANT_OPTION_TYPE_LABELS: ReadonlyArray<{
  readonly type: AnnouncementTargetOptionType
  readonly label: string
}> = [
  { type: AnnouncementTargetOptionType.department, label: '部门' },
  { type: AnnouncementTargetOptionType.role, label: '角色' },
  { type: AnnouncementTargetOptionType.group, label: '用户组' },
  { type: AnnouncementTargetOptionType.employee, label: '员工' },
]

export function TargetSelectorCard({
  workspace,
  tenantTargets,
  platformTargets,
  onTenantTargetsChange,
  onPlatformTargetsChange,
  isReadOnly = false,
  sessionManager = defaultSessionManager,
}: TargetSelectorCardProps) {
  const [activeOptionType, setActiveOptionType] = useState<AnnouncementTargetOptionType>(
    AnnouncementTargetOptionType.department,
  )
  const [keyword, setKeyword] = useState('')
  const [labelMap, setLabelMap] = useState<Record<string, string>>({})

  const isAllSelected = workspace === 'platform' ? Boolean(platformTargets.all_tenants) : Boolean(tenantTargets.all)

  const optionsQuery = useAnnouncementTargetOptionsQuery(workspace, activeOptionType, keyword, sessionManager, {
    enabled: !isReadOnly && !isAllSelected,
  })

  const optionItems: readonly TargetOptionItem[] = optionsQuery.data?.status === 200 ? optionsQuery.data.data.items : []

  const rememberLabel = (item: TargetOptionItem) => {
    setLabelMap((prev) => (prev[item.id] === item.name ? prev : { ...prev, [item.id]: item.name }))
  }

  const formatTargetDisplay = (id: string) => labelMap[id] ?? id.slice(0, 8)

  const handleToggleTenantOption = (item: TargetOptionItem) => {
    rememberLabel(item)
    const departments = tenantTargets.departments ?? []
    const roles = tenantTargets.roles ?? []
    const groups = tenantTargets.groups ?? []
    const employees = tenantTargets.employees ?? []

    if (activeOptionType === AnnouncementTargetOptionType.department) {
      const exists = departments.some((d) => d.department_id === item.id)
      const nextDepts: DepartmentTargetItem[] = exists
        ? departments.filter((d) => d.department_id !== item.id)
        : [...departments, { department_id: item.id, include_descendants: true }]
      onTenantTargetsChange({ ...tenantTargets, all: false, departments: nextDepts })
      return
    }
    if (activeOptionType === AnnouncementTargetOptionType.role) {
      const exists = roles.includes(item.id)
      onTenantTargetsChange({
        ...tenantTargets,
        all: false,
        roles: exists ? roles.filter((id) => id !== item.id) : [...roles, item.id],
      })
      return
    }
    if (activeOptionType === AnnouncementTargetOptionType.group) {
      const exists = groups.includes(item.id)
      onTenantTargetsChange({
        ...tenantTargets,
        all: false,
        groups: exists ? groups.filter((id) => id !== item.id) : [...groups, item.id],
      })
      return
    }
    const exists = employees.includes(item.id)
    onTenantTargetsChange({
      ...tenantTargets,
      all: false,
      employees: exists ? employees.filter((id) => id !== item.id) : [...employees, item.id],
    })
  }

  const handleTogglePlatformOption = (item: TargetOptionItem) => {
    rememberLabel(item)
    const tenantIds = platformTargets.tenant_ids ?? []
    const exists = tenantIds.includes(item.id)
    onPlatformTargetsChange({
      all_tenants: false,
      tenant_ids: exists ? tenantIds.filter((id) => id !== item.id) : [...tenantIds, item.id],
    })
  }

  const isOptionSelected = (id: string): boolean => {
    if (workspace === 'platform') {
      return (platformTargets.tenant_ids ?? []).includes(id)
    }
    switch (activeOptionType) {
      case AnnouncementTargetOptionType.department:
        return (tenantTargets.departments ?? []).some((d) => d.department_id === id)
      case AnnouncementTargetOptionType.role:
        return (tenantTargets.roles ?? []).includes(id)
      case AnnouncementTargetOptionType.group:
        return (tenantTargets.groups ?? []).includes(id)
      case AnnouncementTargetOptionType.employee:
        return (tenantTargets.employees ?? []).includes(id)
    }
  }

  const selectedTenantDepts = tenantTargets.departments ?? []
  const selectedTenantRoles = tenantTargets.roles ?? []
  const selectedTenantGroups = tenantTargets.groups ?? []
  const selectedTenantEmployees = tenantTargets.employees ?? []
  const selectedPlatformTenants = platformTargets.tenant_ids ?? []

  return (
    <Card className="rounded-lg border border-separator bg-surface p-0">
      <Card.Header className="flex flex-row items-center justify-between border-b border-separator px-4 py-3">
        <div className="flex items-center gap-2">
          <Users className="size-4 text-accent" aria-hidden="true" />
          <Card.Title className="text-sm font-semibold text-foreground">发送目标</Card.Title>
        </div>
      </Card.Header>

      <Card.Content className="flex flex-col gap-3 p-4">
        <Switch
          size="sm"
          aria-label={workspace === 'platform' ? '发送给全部就绪租户' : '发送给全租户有效成员'}
          isSelected={isAllSelected}
          isDisabled={isReadOnly}
          onChange={(selected) => {
            if (workspace === 'platform') {
              onPlatformTargetsChange({
                all_tenants: selected,
                tenant_ids: selected ? [] : (platformTargets.tenant_ids ?? []),
              })
            } else {
              onTenantTargetsChange({
                all: selected,
                departments: selected ? [] : (tenantTargets.departments ?? []),
                roles: selected ? [] : (tenantTargets.roles ?? []),
                groups: selected ? [] : (tenantTargets.groups ?? []),
                employees: selected ? [] : (tenantTargets.employees ?? []),
              })
            }
          }}
        >
          <Switch.Content className="inline-flex items-center gap-2">
            <Switch.Control>
              <Switch.Thumb />
            </Switch.Control>
            <span className="text-xs font-medium text-foreground">
              {workspace === 'platform' ? '全部就绪租户有效成员' : '全租户有效成员'}
            </span>
          </Switch.Content>
        </Switch>

        {!isAllSelected ? (
          <div className="flex flex-col gap-2.5">
            {!isReadOnly ? (
              <>
                {workspace === 'tenant' ? (
                  <div className="flex flex-wrap gap-1 rounded-md border border-separator bg-surface-secondary p-1">
                    {TENANT_OPTION_TYPE_LABELS.map((tab) => (
                      <button
                        key={tab.type}
                        type="button"
                        aria-pressed={activeOptionType === tab.type}
                        onClick={() => {
                          setActiveOptionType(tab.type)
                          setKeyword('')
                        }}
                        className={`rounded-sm px-2 py-1 text-xs font-medium transition-colors focus-visible:outline-2 focus-visible:outline-accent motion-reduce:transition-none ${
                          activeOptionType === tab.type
                            ? 'bg-surface text-foreground shadow-xs'
                            : 'text-muted hover:text-foreground'
                        }`}
                      >
                        {tab.label}
                      </button>
                    ))}
                  </div>
                ) : null}

                <Input
                  aria-label={workspace === 'platform' ? '搜索目标租户' : '搜索发送目标'}
                  placeholder={workspace === 'platform' ? '按租户名称或编码搜索…' : '按名称或编码搜索…'}
                  value={keyword}
                  onChange={(event) => {
                    setKeyword(event.target.value)
                  }}
                />

                <div className="max-h-40 overflow-y-auto overscroll-contain rounded-md border border-separator bg-surface">
                  {optionsQuery.isPending ? (
                    <div className="flex items-center gap-2 px-3 py-3 text-xs text-muted">
                      <Spinner size="sm" />
                      <span>正在加载候选项…</span>
                    </div>
                  ) : optionItems.length === 0 ? (
                    <p className="px-3 py-3 text-xs text-muted">未找到匹配的目标候选项</p>
                  ) : (
                    <ul className="divide-y divide-separator">
                      {optionItems.map((item) => {
                        const selected = isOptionSelected(item.id)
                        return (
                          <li key={item.id} className="flex items-center justify-between gap-2 px-3 py-1.5 text-xs">
                            <div className="min-w-0 flex-1">
                              <p className="truncate font-medium text-foreground">{item.name}</p>
                              {item.subtitle ? (
                                <p className="truncate text-[11px] text-muted">{item.subtitle}</p>
                              ) : null}
                            </div>
                            <Button
                              size="sm"
                              variant={selected ? 'secondary' : 'outline'}
                              onPress={() => {
                                if (workspace === 'platform') {
                                  handleTogglePlatformOption(item)
                                } else {
                                  handleToggleTenantOption(item)
                                }
                              }}
                            >
                              {selected ? '已选' : '选择'}
                            </Button>
                          </li>
                        )
                      })}
                    </ul>
                  )}
                </div>
              </>
            ) : null}

            {/* 已选目标摘要 */}
            <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface-secondary p-2.5 text-xs">
              {workspace === 'platform' ? (
                selectedPlatformTenants.length === 0 ? (
                  <p className="text-muted">尚未选择目标租户（请开启“全部就绪租户”或至少指定一个租户）。</p>
                ) : (
                  <div className="flex flex-wrap gap-1.5">
                    {selectedPlatformTenants.map((tenantId) => (
                      <span
                        key={tenantId}
                        className="inline-flex items-center gap-1 rounded-sm border border-separator bg-surface px-2 py-0.5 text-xs text-foreground"
                      >
                        <span>租户：{formatTargetDisplay(tenantId)}</span>
                        {!isReadOnly ? (
                          <button
                            type="button"
                            aria-label={`移除目标租户 ${formatTargetDisplay(tenantId)}`}
                            onClick={() => {
                              onPlatformTargetsChange({
                                all_tenants: false,
                                tenant_ids: selectedPlatformTenants.filter((id) => id !== tenantId),
                              })
                            }}
                            className="text-muted hover:text-danger"
                          >
                            ×
                          </button>
                        ) : null}
                      </span>
                    ))}
                  </div>
                )
              ) : selectedTenantDepts.length === 0 &&
                selectedTenantRoles.length === 0 &&
                selectedTenantGroups.length === 0 &&
                selectedTenantEmployees.length === 0 ? (
                <p className="text-muted">
                  尚未选择发送目标（请开启“全租户有效成员”或至少选择一个部门/角色/用户组/员工）。
                </p>
              ) : (
                <div className="flex flex-col gap-2">
                  {selectedTenantDepts.length > 0 ? (
                    <div className="flex flex-col gap-1">
                      <span className="font-medium text-muted">已选部门</span>
                      {selectedTenantDepts.map((dept) => (
                        <div
                          key={dept.department_id}
                          className="flex flex-wrap items-center justify-between gap-2 rounded-sm border border-separator bg-surface px-2 py-1"
                        >
                          <span className="truncate font-medium text-foreground">
                            {formatTargetDisplay(dept.department_id)}
                          </span>
                          <div className="flex items-center gap-2">
                            <ProCheckbox
                              disabled={isReadOnly}
                              checked={dept.include_descendants ?? true}
                              onChange={(checked) => {
                                onTenantTargetsChange({
                                  ...tenantTargets,
                                  departments: selectedTenantDepts.map((item) =>
                                    item.department_id === dept.department_id
                                      ? { ...item, include_descendants: checked }
                                      : item,
                                  ),
                                })
                              }}
                              label={<span className="text-[11px] text-muted">含下级部门</span>}
                            />
                            {!isReadOnly ? (
                              <button
                                type="button"
                                aria-label={`移除部门 ${formatTargetDisplay(dept.department_id)}`}
                                onClick={() => {
                                  onTenantTargetsChange({
                                    ...tenantTargets,
                                    departments: selectedTenantDepts.filter(
                                      (item) => item.department_id !== dept.department_id,
                                    ),
                                  })
                                }}
                                className="text-muted hover:text-danger"
                              >
                                移除
                              </button>
                            ) : null}
                          </div>
                        </div>
                      ))}
                    </div>
                  ) : null}

                  {selectedTenantRoles.length > 0 ? (
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-medium text-muted">角色：</span>
                      {selectedTenantRoles.map((roleId) => (
                        <span
                          key={roleId}
                          className="inline-flex items-center gap-1 rounded-sm border border-separator bg-surface px-2 py-0.5 text-foreground"
                        >
                          {formatTargetDisplay(roleId)}
                          {!isReadOnly ? (
                            <button
                              type="button"
                              aria-label={`移除角色 ${formatTargetDisplay(roleId)}`}
                              onClick={() => {
                                onTenantTargetsChange({
                                  ...tenantTargets,
                                  roles: selectedTenantRoles.filter((id) => id !== roleId),
                                })
                              }}
                              className="text-muted hover:text-danger"
                            >
                              ×
                            </button>
                          ) : null}
                        </span>
                      ))}
                    </div>
                  ) : null}

                  {selectedTenantGroups.length > 0 ? (
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-medium text-muted">用户组：</span>
                      {selectedTenantGroups.map((groupId) => (
                        <span
                          key={groupId}
                          className="inline-flex items-center gap-1 rounded-sm border border-separator bg-surface px-2 py-0.5 text-foreground"
                        >
                          {formatTargetDisplay(groupId)}
                          {!isReadOnly ? (
                            <button
                              type="button"
                              aria-label={`移除用户组 ${formatTargetDisplay(groupId)}`}
                              onClick={() => {
                                onTenantTargetsChange({
                                  ...tenantTargets,
                                  groups: selectedTenantGroups.filter((id) => id !== groupId),
                                })
                              }}
                              className="text-muted hover:text-danger"
                            >
                              ×
                            </button>
                          ) : null}
                        </span>
                      ))}
                    </div>
                  ) : null}

                  {selectedTenantEmployees.length > 0 ? (
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-medium text-muted">员工：</span>
                      {selectedTenantEmployees.map((empId) => (
                        <span
                          key={empId}
                          className="inline-flex items-center gap-1 rounded-sm border border-separator bg-surface px-2 py-0.5 text-foreground"
                        >
                          {formatTargetDisplay(empId)}
                          {!isReadOnly ? (
                            <button
                              type="button"
                              aria-label={`移除员工 ${formatTargetDisplay(empId)}`}
                              onClick={() => {
                                onTenantTargetsChange({
                                  ...tenantTargets,
                                  employees: selectedTenantEmployees.filter((id) => id !== empId),
                                })
                              }}
                              className="text-muted hover:text-danger"
                            >
                              ×
                            </button>
                          ) : null}
                        </span>
                      ))}
                    </div>
                  ) : null}
                </div>
              )}
            </div>
          </div>
        ) : null}
      </Card.Content>
    </Card>
  )
}

export interface CollaboratorsCardProps {
  announcementId: string
  initialCollaborators: readonly CollaboratorGrantView[]
  sessionManager?: SessionManager
}

export function CollaboratorsCard({
  announcementId,
  initialCollaborators,
  sessionManager = defaultSessionManager,
}: CollaboratorsCardProps) {
  const [grants, setGrants] = useState<CollaboratorGrantView[]>(() => [...initialCollaborators])
  const [searchType, setSearchType] = useState<ObjectGrantGranteeType>(ObjectGrantGranteeType.employee)
  const [keyword, setKeyword] = useState('')
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const updateMutation = useUpdateAnnouncementCollaboratorsMutation()

  const optionType =
    searchType === ObjectGrantGranteeType.department
      ? AnnouncementTargetOptionType.department
      : AnnouncementTargetOptionType.employee

  const optionsQuery = useAnnouncementTargetOptionsQuery('tenant', optionType, keyword, sessionManager)
  const candidates: readonly TargetOptionItem[] = optionsQuery.data?.status === 200 ? optionsQuery.data.data.items : []

  const handleAdd = (item: TargetOptionItem) => {
    if (grants.some((g) => g.grantee_type === searchType && g.grantee_id === item.id)) {
      return
    }
    setGrants((prev) => [
      ...prev,
      {
        grantee_type: searchType,
        grantee_id: item.id,
        grantee_name: item.name,
        access_level: ObjectGrantAccessLevel.edit,
        include_descendants: searchType === ObjectGrantGranteeType.department,
      },
    ])
  }

  const handleSave = async () => {
    setFeedback(null)
    try {
      const response = await updateMutation.mutateAsync({
        announcementId,
        payload: {
          grants: grants.map((g) => ({
            grantee_type: g.grantee_type,
            grantee_id: g.grantee_id,
            access_level: g.access_level,
            include_descendants: g.include_descendants,
          })),
        },
      })
      if (response.status === 200) {
        setGrants(response.data.collaborators)
      }
      setFeedback({ status: 'success', message: '协作者授权已保存' })
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }
      if (error instanceof ApiError) {
        setFeedback({ status: 'danger', message: error.response.message || '保存协作者失败，请稍后重试' })
      } else {
        setFeedback({ status: 'danger', message: '网络异常，保存协作者失败' })
      }
    }
  }

  return (
    <Card className="rounded-lg border border-separator bg-surface p-0">
      <Card.Header className="flex flex-row items-center justify-between border-b border-separator px-4 py-3">
        <Card.Title className="text-sm font-semibold text-foreground">协作者授权</Card.Title>
        <Button
          size="sm"
          variant="outline"
          isPending={updateMutation.isPending}
          onPress={() => {
            void handleSave()
          }}
        >
          保存协作者
        </Button>
      </Card.Header>

      <Card.Content className="flex flex-col gap-3 p-4 text-xs">
        {feedback !== null ? (
          <Alert status={feedback.status} role={feedback.status === 'danger' ? 'alert' : 'status'}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
          </Alert>
        ) : null}

        <div className="flex flex-wrap items-center gap-2">
          <ProSelect
            aria-label="协作者类型"
            fullWidth={false}
            className="w-28 shrink-0"
            value={searchType}
            onChange={(nextValue) => {
              setSearchType(nextValue as ObjectGrantGranteeType)
              setKeyword('')
            }}
            options={[
              { value: ObjectGrantGranteeType.employee, label: '按员工' },
              { value: ObjectGrantGranteeType.department, label: '按部门' },
            ]}
          />
          <Input
            aria-label="搜索协作者"
            className="min-w-0 grow basis-44"
            placeholder="输入姓名或部门搜索…"
            value={keyword}
            onChange={(event) => {
              setKeyword(event.target.value)
            }}
          />
        </div>

        {candidates.length > 0 ? (
          <div className="max-h-32 overflow-y-auto overscroll-contain rounded-md border border-separator">
            <ul className="divide-y divide-separator">
              {candidates.slice(0, 8).map((item) => {
                const alreadyAdded = grants.some((g) => g.grantee_type === searchType && g.grantee_id === item.id)
                return (
                  <li key={item.id} className="flex items-center justify-between gap-2 px-2.5 py-1.5">
                    <span className="truncate text-foreground">{item.name}</span>
                    <Button
                      size="sm"
                      variant="ghost"
                      isDisabled={alreadyAdded}
                      onPress={() => {
                        handleAdd(item)
                      }}
                    >
                      <Plus className="size-3" aria-hidden="true" />
                      {alreadyAdded ? '已添加' : '添加'}
                    </Button>
                  </li>
                )
              })}
            </ul>
          </div>
        ) : null}

        {grants.length === 0 ? (
          <p className="text-muted">当前未指定协作者，仅公告所有者与拥有管理权限的管理员可操作。</p>
        ) : (
          <ul className="flex flex-col gap-1.5">
            {grants.map((grant) => (
              <li
                key={`${grant.grantee_type}:${grant.grantee_id}`}
                className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary px-2.5 py-1.5"
              >
                <div className="flex items-center gap-1.5">
                  <ProChip tone="default">
                    {grant.grantee_type === ObjectGrantGranteeType.department ? '部门' : '员工'}
                  </ProChip>
                  <span className="font-medium text-foreground">{grant.grantee_name}</span>
                </div>
                <div className="flex items-center gap-1.5">
                  <ProSelect
                    aria-label={`设置 ${grant.grantee_name} 的协作权限`}
                    size="sm"
                    fullWidth={false}
                    className="w-24"
                    value={grant.access_level}
                    onChange={(nextValue) => {
                      const nextLevel = nextValue as ObjectGrantAccessLevel
                      setGrants((prev) =>
                        prev.map((item) =>
                          item.grantee_type === grant.grantee_type && item.grantee_id === grant.grantee_id
                            ? { ...item, access_level: nextLevel }
                            : item,
                        ),
                      )
                    }}
                    options={[
                      { value: ObjectGrantAccessLevel.read, label: '只读' },
                      { value: ObjectGrantAccessLevel.edit, label: '可编辑' },
                    ]}
                  />
                  <Button
                    isIconOnly
                    size="sm"
                    variant="ghost"
                    aria-label={`移除协作者 ${grant.grantee_name}`}
                    onPress={() => {
                      setGrants((prev) =>
                        prev.filter(
                          (item) => !(item.grantee_type === grant.grantee_type && item.grantee_id === grant.grantee_id),
                        ),
                      )
                    }}
                  >
                    <Trash2 className="size-3.5 text-danger" aria-hidden="true" />
                  </Button>
                </div>
              </li>
            ))}
          </ul>
        )}
      </Card.Content>
    </Card>
  )
}
