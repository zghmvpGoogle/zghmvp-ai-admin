import { Alert, Button, CloseButton, Dropdown, Input, Switch } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Download, Plus, Users } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useStore } from 'zustand'

import {
  AiContextRouteName,
  EmployeeAllowedAction,
  EmployeeSortField,
  TenantApprovalActionInput,
  TenantMembershipStatus,
  type EmployeeListItem,
} from '@/api/generated/model'
import { useMediaQuery } from '@/hooks/useMediaQuery'
import { Can, hasPermission } from '@/components/common/Can'
import { ExportDialog } from '@/components/common/ExportDialog'
import { ProChip, ProRowActions, ProStatusDot, type ProRowActionItem } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { QueryFilter, type QueryFilterItem } from '@/components/common/QueryFilter'
import { AiFilter } from '@/features/ai/components/AiFilter'
import { AiSummary } from '@/features/ai/components/AiSummary'
import { useAiPageContext } from '@/features/ai/context-store'
import { CreateApprovalModal, type CreateApprovalTarget } from '@/features/approvals/components/CreateApprovalModal'
import { APPROVAL_PERMISSIONS } from '@/features/approvals/constants'
import { EffectivePermissionsModal } from '@/features/grants/components/EffectivePermissionsModal'
import { GRANT_PERMISSIONS } from '@/features/grants/constants'
import {
  EmployeeInitialPasswordModal,
  EmployeeStatusDialog,
  TransferEmployeeModal,
  type EmployeeStatusAction,
  type OneTimeEmployeePasswordInfo,
} from '@/features/users/components/EmployeeActionModals'
import { EmployeeDetailModal } from '@/features/users/components/EmployeeDetailModal'
import { EmployeeFormModal, type EmployeeFormTarget } from '@/features/users/components/EmployeeFormModal'
import { EmployeePhoneValue } from '@/features/users/components/EmployeePhoneValue'
import { USER_PERMISSIONS, USERS_DEFAULT_PAGE, USERS_PAGE_SIZE_OPTIONS } from '@/features/users/constants'
import {
  getGetEmployeeQueryKey,
  getListEmployeesQueryKey,
  useCreateEmployeeExport,
  useDownloadEmployeeExportFileMutation,
  useEmployeeFilterOptionsQuery,
  useEmployeesListQuery,
  usePollEmployeeExportMutation,
} from '@/features/users/hooks'
import { toListEmployeesApiParams, type UsersSearchParams } from '@/features/users/utils/search-params'
import { flattenFilterDepartments } from '@/features/users/utils/user-helpers'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface UsersPageProps {
  search: UsersSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: UsersSearchParams) => void
}

interface UsersFilterBarProps {
  search: UsersSearchParams
  sessionManager: SessionManager
  filterDepartments: readonly { department_id: string; name: string; selectable: boolean; depth: number }[]
  filterRoles: readonly { role_id: string; name: string }[]
  isSubmitting: boolean
  onValidationError: (message: string) => void
  onApply: (next: UsersSearchParams) => void
  onReset: () => void
}

function UsersFilterBar({
  search,
  sessionManager,
  filterDepartments,
  filterRoles,
  isSubmitting,
  onValidationError,
  onApply,
  onReset,
}: UsersFilterBarProps) {
  const [draftKeyword, setDraftKeyword] = useState(search.keyword ?? '')
  const [draftDeptId, setDraftDeptId] = useState(search.department_id ?? '')
  const [draftIncludeDescendants, setDraftIncludeDescendants] = useState(search.include_descendants ?? true)
  const [draftStatus, setDraftStatus] = useState<string>(search.member_status ?? '')
  const [draftRoleId, setDraftRoleId] = useState(search.role_id ?? '')

  const handleApplyFilters = () => {
    const trimmedKw = draftKeyword.trim()
    if (trimmedKw.length === 1) {
      onValidationError('搜索关键字至少需要输入 2 个字符')
      return
    }

    const validStatus =
      draftStatus === TenantMembershipStatus.active || draftStatus === TenantMembershipStatus.disabled
        ? draftStatus
        : undefined

    onApply({
      page: USERS_DEFAULT_PAGE,
      page_size: search.page_size,
      ...(search.sort ? { sort: search.sort } : {}),
      ...(trimmedKw.length >= 2 ? { keyword: trimmedKw } : {}),
      ...(draftDeptId ? { department_id: draftDeptId, include_descendants: draftIncludeDescendants } : {}),
      ...(validStatus ? { member_status: validStatus } : {}),
      ...(draftRoleId ? { role_id: draftRoleId } : {}),
    })
  }

  const handleResetFilters = () => {
    setDraftKeyword('')
    setDraftDeptId('')
    setDraftIncludeDescendants(true)
    setDraftStatus('')
    setDraftRoleId('')
    onReset()
  }

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'keyword',
        label: '关键字',
        htmlFor: 'filter-user-keyword',
        className: 'min-w-[200px]',
        content: (
          <Input
            id="filter-user-keyword"
            value={draftKeyword}
            onChange={(e) => {
              setDraftKeyword(e.target.value)
            }}
            placeholder="工号 / 姓名 / 账号 / 邮箱"
            className="h-8 text-xs"
          />
        ),
      },
      {
        key: 'department',
        label: '归属部门',
        htmlFor: 'filter-user-department',
        className: 'sm:w-[270px] sm:shrink-0',
        content: (
          <div className="flex flex-wrap items-center gap-2">
            <ProSelect
              id="filter-user-department"
              aria-label="归属部门"
              value={draftDeptId}
              onChange={(nextValue) => {
                setDraftDeptId(nextValue)
              }}
              className="min-w-[144px] flex-1"
              options={[
                { value: '', label: '全部可见部门' },
                ...filterDepartments.map((dept) => {
                  const indent = dept.depth > 0 ? `${'　'.repeat(dept.depth)}└ ` : ''
                  return {
                    value: dept.department_id,
                    label: `${indent}${dept.name}`,
                    disabled: !dept.selectable,
                  }
                }),
              ]}
            />

            <Switch
              size="sm"
              isSelected={draftIncludeDescendants}
              onChange={(checked) => {
                setDraftIncludeDescendants(checked)
              }}
            >
              <Switch.Content className="text-xs whitespace-nowrap text-foreground">
                <Switch.Control>
                  <Switch.Thumb />
                </Switch.Control>
                含下级
              </Switch.Content>
            </Switch>
          </div>
        ),
      },
      {
        key: 'member_status',
        label: '成员状态',
        htmlFor: 'filter-user-status',
        className: 'min-w-[140px]',
        content: (
          <ProSelect
            id="filter-user-status"
            aria-label="成员状态"
            value={draftStatus}
            onChange={(nextValue) => {
              setDraftStatus(nextValue)
            }}
            options={[
              { value: '', label: '全部状态' },
              { value: TenantMembershipStatus.active, label: '正常' },
              { value: TenantMembershipStatus.disabled, label: '已停用' },
            ]}
          />
        ),
      },
      {
        key: 'role_id',
        label: '角色',
        htmlFor: 'filter-user-role',
        className: 'min-w-[160px]',
        content: (
          <ProSelect
            id="filter-user-role"
            aria-label="角色"
            value={draftRoleId}
            onChange={(nextValue) => {
              setDraftRoleId(nextValue)
            }}
            options={[
              { value: '', label: '全部角色' },
              ...filterRoles.map((role) => ({
                value: role.role_id,
                label: role.name,
              })),
            ]}
          />
        ),
      },
    ],
    [draftDeptId, draftIncludeDescendants, draftKeyword, draftRoleId, draftStatus, filterDepartments, filterRoles],
  )

  const currentDraftFilter = useMemo<Record<string, unknown>>(
    () => ({
      ...(draftDeptId ? { department_id: draftDeptId, include_descendants: draftIncludeDescendants } : {}),
      ...(draftStatus ? { member_status: draftStatus } : {}),
      ...(draftRoleId ? { role_id: draftRoleId } : {}),
    }),
    [draftDeptId, draftIncludeDescendants, draftRoleId, draftStatus],
  )

  const formatAiFilterEntry = useCallback(
    (key: string, value: unknown): { label: string; value: string } | null => {
      if (value === null || value === undefined || value === '') {
        return null
      }
      if (key === 'department_id' && typeof value === 'string') {
        const matched = filterDepartments.find((d) => d.department_id === value)
        return { label: '归属部门', value: matched?.name ?? value }
      }
      if (key === 'role_id' && typeof value === 'string') {
        const matched = filterRoles.find((r) => r.role_id === value)
        return { label: '角色', value: matched?.name ?? value }
      }
      if (key === 'keyword' && typeof value === 'string') {
        return { label: '关键字', value }
      }
      if (key === 'include_descendants' && typeof value === 'boolean') {
        return { label: '含下级部门', value: value ? '是' : '否' }
      }
      if (key === 'member_status' && typeof value === 'string') {
        return {
          label: '成员状态',
          value:
            value === TenantMembershipStatus.active
              ? '正常'
              : value === TenantMembershipStatus.disabled
                ? '已停用'
                : value,
        }
      }
      if (typeof value === 'string' || typeof value === 'number') {
        return { label: key, value: String(value) }
      }
      return null
    },
    [filterDepartments, filterRoles],
  )

  // 回填 AI 筛选建议到草稿筛选栏，绝不自动触发查询
  const handleAiFillDraft = useCallback((proposed: Record<string, unknown>) => {
    if ('keyword' in proposed) {
      setDraftKeyword(typeof proposed.keyword === 'string' ? proposed.keyword : '')
    }
    if ('department_id' in proposed) {
      setDraftDeptId(typeof proposed.department_id === 'string' ? proposed.department_id : '')
    }
    if ('include_descendants' in proposed && typeof proposed.include_descendants === 'boolean') {
      setDraftIncludeDescendants(proposed.include_descendants)
    }
    if ('member_status' in proposed) {
      setDraftStatus(typeof proposed.member_status === 'string' ? proposed.member_status : '')
    }
    if ('role_id' in proposed) {
      setDraftRoleId(typeof proposed.role_id === 'string' ? proposed.role_id : '')
    }
  }, [])

  return (
    <QueryFilter
      ariaLabel="员工筛选条件"
      items={filterItems}
      defaultVisibleCount={4}
      isSubmitting={isSubmitting}
      onSearch={handleApplyFilters}
      onReset={handleResetFilters}
      aiEntrySlot={
        <AiFilter
          pageKey="users.employees"
          currentFilter={currentDraftFilter}
          requiredPermission={USER_PERMISSIONS.read}
          sessionManager={sessionManager}
          formatFilterEntry={formatAiFilterEntry}
          onApply={handleAiFillDraft}
        />
      }
    />
  )
}

export function UsersPage({ search, sessionManager = defaultSessionManager, onSearchChange }: UsersPageProps) {
  const queryClient = useQueryClient()
  const currentEmployeeId = useStore(sessionManager.store, (state) => state.session?.employee?.employee_id ?? null)
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canReadEffective = hasPermission(permissions, GRANT_PERMISSIONS.effectiveRead)
  const canRequestArchiveExport =
    hasPermission(permissions, APPROVAL_PERMISSIONS.tenantRead) && hasPermission(permissions, USER_PERMISSIONS.export)

  const [detailEmployeeId, setDetailEmployeeId] = useState<string | null>(null)
  const [effectiveEmployeeId, setEffectiveEmployeeId] = useState<string | null>(null)
  const [archiveApprovalTarget, setArchiveApprovalTarget] = useState<CreateApprovalTarget | null>(null)
  const [formTarget, setFormTarget] = useState<EmployeeFormTarget | null>(null)
  const [transferTarget, setTransferTarget] = useState<EmployeeListItem | null>(null)
  const [statusAction, setStatusAction] = useState<EmployeeStatusAction | null>(null)
  const [isExportOpen, setIsExportOpen] = useState(false)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const initialPasswordBoxRef = useRef<{ password: string | null }>({ password: null })
  const [initialPasswordInfo, setInitialPasswordInfo] = useState<OneTimeEmployeePasswordInfo | null>(null)

  useEffect(() => {
    const box = initialPasswordBoxRef.current
    return () => {
      box.password = null
    }
  }, [])

  const readOneTimePassword = useCallback(() => initialPasswordBoxRef.current.password, [])

  const apiParams = useMemo(() => toListEmployeesApiParams(search), [search])
  const listQuery = useEmployeesListQuery(apiParams, sessionManager)
  const filterOptionsQuery = useEmployeeFilterOptionsQuery(sessionManager)

  useAiPageContext({
    routeName: AiContextRouteName.tenantusers,
    selected: detailEmployeeId ? { type: 'employee', ids: [detailEmployeeId] } : null,
    filter: apiParams,
  })

  const createExportMutation = useCreateEmployeeExport()
  const pollExportMutation = usePollEmployeeExportMutation()
  const downloadExportMutation = useDownloadEmployeeExportFileMutation()

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: EmployeeListItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? search.page_size

  const filterDepartments = useMemo(() => {
    const raw = filterOptionsQuery.data?.status === 200 ? filterOptionsQuery.data.data.departments : []
    return flattenFilterDepartments(raw)
  }, [filterOptionsQuery.data])

  const filterRoles = useMemo(
    () => (filterOptionsQuery.data?.status === 200 ? filterOptionsQuery.data.data.roles : []),
    [filterOptionsQuery.data],
  )

  const refreshEmployees = useCallback(
    async (employeeId?: string) => {
      await queryClient.invalidateQueries({ queryKey: getListEmployeesQueryKey() })
      if (employeeId) {
        await queryClient.invalidateQueries({ queryKey: getGetEmployeeQueryKey(employeeId) })
      }
    },
    [queryClient],
  )

  const searchFilterSignature = `${search.keyword ?? ''}|${search.department_id ?? ''}|${String(search.include_descendants ?? true)}|${search.member_status ?? ''}|${search.role_id ?? ''}`

  const compactActions = useMediaQuery('(width < 40rem)')
  const columns = useMemo<readonly ProTableColumn<EmployeeListItem>[]>(
    () => [
      {
        id: 'employee_no',
        header: '工号',
        isRowHeader: true,
        sortable: true,
        sortField: 'employee_no',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'font-mono font-medium whitespace-nowrap text-foreground',
        cell: (emp) => emp.employee_no,
      },
      {
        id: 'display_name',
        header: '姓名',
        sortable: true,
        sortField: 'display_name',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (emp) => (
          <button
            type="button"
            onClick={() => {
              setFeedback(null)
              setDetailEmployeeId(emp.employee_id)
            }}
            className="rounded-sm font-medium text-link hover:underline focus-visible:outline-2 focus-visible:outline-accent"
          >
            {emp.display_name}
          </button>
        ),
      },
      {
        id: 'username',
        header: '登录账号',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'font-mono whitespace-nowrap text-foreground',
        cell: (emp) => emp.username,
      },
      {
        id: 'email',
        header: '邮箱',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-muted',
        cell: (emp) => emp.email,
      },
      {
        id: 'phone',
        header: '手机号',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (emp) => <EmployeePhoneValue phone={emp.phone} phoneLevel={emp.phone_level} />,
      },
      {
        id: 'primary_department',
        header: '主部门',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-foreground',
        cell: (emp) => emp.primary_department.name,
      },
      {
        id: 'part_time_departments',
        header: '兼职部门',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (emp) =>
          emp.part_time_departments.length > 0 ? (
            <div className="inline-flex flex-nowrap items-center gap-1 whitespace-nowrap">
              {emp.part_time_departments.map((dept) => (
                <ProChip key={dept.department_id}>{dept.name}</ProChip>
              ))}
            </div>
          ) : (
            <span className="text-muted">{EMPTY_DISPLAY}</span>
          ),
      },
      {
        id: 'position',
        header: '岗位',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (emp) => emp.position ?? <span className="text-muted">{EMPTY_DISPLAY}</span>,
      },
      {
        id: 'roles',
        header: '角色',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (emp) =>
          emp.roles.length > 0 ? (
            <div className="inline-flex flex-nowrap items-center gap-1 whitespace-nowrap">
              {emp.roles.map((role) => (
                <ProChip key={role.role_id} tone="accent">
                  {role.name}
                </ProChip>
              ))}
            </div>
          ) : (
            <span className="text-muted">{EMPTY_DISPLAY}</span>
          ),
      },
      {
        id: 'member_status',
        header: '成员状态',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (emp) => (
          <ProStatusDot
            tone={emp.member_status === TenantMembershipStatus.active ? 'success' : 'danger'}
            label={emp.member_status === TenantMembershipStatus.active ? '正常' : '已停用'}
          />
        ),
      },
      {
        id: 'last_login_at',
        header: '最后登录时间',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (emp) => (
          <span className="text-muted tabular-nums">
            {formatDateTime(emp.last_login_at, { emptyText: '从未登录' })}
          </span>
        ),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (emp) => {
          const actions: ProRowActionItem[] = [
            {
              key: 'detail',
              label: '详情',
              onPress: () => {
                setFeedback(null)
                setDetailEmployeeId(emp.employee_id)
              },
            },
          ]

          if (canReadEffective) {
            actions.push({
              key: 'effective',
              label: '有效权限',
              onPress: () => {
                setFeedback(null)
                setEffectiveEmployeeId(emp.employee_id)
              },
            })
          }

          if (emp.allowed_actions.includes(EmployeeAllowedAction.edit)) {
            actions.push({
              key: 'edit',
              label: '编辑',
              onPress: () => {
                setFeedback(null)
                setFormTarget({ mode: 'edit', employeeId: emp.employee_id })
              },
            })
          }

          if (emp.allowed_actions.includes(EmployeeAllowedAction.transfer)) {
            actions.push({
              key: 'transfer',
              label: '调岗',
              onPress: () => {
                setFeedback(null)
                setTransferTarget(emp)
              },
            })
          }

          if (emp.allowed_actions.includes(EmployeeAllowedAction.update_status)) {
            const isActive = emp.member_status === TenantMembershipStatus.active
            actions.push({
              key: 'update_status',
              label: isActive ? '停用' : '启用',
              tone: isActive ? 'danger' : 'link',
              onPress: () => {
                setFeedback(null)
                setStatusAction({
                  employee: emp,
                  nextStatus: isActive ? TenantMembershipStatus.disabled : TenantMembershipStatus.active,
                })
              },
            })
          }

          if (!compactActions || actions.length <= 2) return <ProRowActions items={actions} />
          return (
            <div className="inline-flex flex-nowrap items-center gap-1 whitespace-nowrap">
              <ProRowActions items={actions.slice(0, 1)} />
              <Dropdown>
                <Button size="sm" variant="ghost" className="shrink-0 px-1 text-link">
                  更多
                </Button>
                <Dropdown.Popover placement="bottom end">
                  <Dropdown.Menu
                    aria-label="更多员工操作"
                    onAction={(key) => actions.find((action) => action.key === key)?.onPress()}
                  >
                    {actions.slice(1).map((action) => (
                      <Dropdown.Item
                        key={action.key}
                        id={action.key}
                        textValue={action.label}
                        variant={action.tone === 'danger' ? 'danger' : 'default'}
                      >
                        {action.label}
                      </Dropdown.Item>
                    ))}
                  </Dropdown.Menu>
                </Dropdown.Popover>
              </Dropdown>
            </div>
          )
        },
      },
    ],
    [canReadEffective, compactActions],
  )

  return (
    <div className="flex flex-col gap-3">
      <UsersFilterBar
        key={searchFilterSignature}
        search={search}
        sessionManager={sessionManager}
        filterDepartments={filterDepartments}
        filterRoles={filterRoles}
        isSubmitting={listQuery.isFetching}
        onValidationError={(message) => {
          setFeedback({ status: 'danger', message })
        }}
        onApply={(next) => {
          setFeedback(null)
          onSearchChange(next)
        }}
        onReset={() => {
          setFeedback(null)
          onSearchChange({
            page: USERS_DEFAULT_PAGE,
            page_size: search.page_size,
            ...(search.sort ? { sort: search.sort } : {}),
          })
        }}
      />

      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭员工提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="用户管理"
        description="按部门域与敏感字段策略受限地查看、管理、调岗与导出单位成员"
        ariaLabel="员工列表"
        minTableWidthClassName="min-w-[1260px]"
        columns={columns}
        data={items}
        getRowId={(emp) => emp.employee_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 名员工`}
        isLoading={listQuery.isPending}
        loadingText="正在加载员工列表…"
        isFetching={listQuery.isFetching}
        errorMessage={listQuery.isError ? '加载员工列表失败，请重试' : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        sort={search.sort ?? null}
        onSortChange={(nextSort) => {
          const validSort =
            nextSort && Object.values(EmployeeSortField).includes(nextSort as EmployeeSortField)
              ? (nextSort as EmployeeSortField)
              : undefined
          const nextSearch: UsersSearchParams = {
            ...search,
            page: USERS_DEFAULT_PAGE,
          }
          if (validSort) {
            nextSearch.sort = validSort
          } else {
            delete nextSearch.sort
          }
          onSearchChange(nextSearch)
        }}
        secondaryActions={
          <div className="flex flex-wrap items-center gap-2">
            <AiSummary
              pageKey="users.employees"
              target={{ list_query: apiParams }}
              requiredPermission={USER_PERMISSIONS.read}
              label="AI 摘要"
              sessionManager={sessionManager}
            />
            <Can permission={USER_PERMISSIONS.export}>
              <Button
                size="sm"
                variant="outline"
                onPress={() => {
                  setFeedback(null)
                  setIsExportOpen(true)
                }}
              >
                <Download className="size-3.5" aria-hidden="true" />
                导出
              </Button>
            </Can>
          </div>
        }
        primaryActions={
          <Can permission={USER_PERMISSIONS.create}>
            <Button
              size="sm"
              variant="primary"
              onPress={() => {
                setFeedback(null)
                setFormTarget({ mode: 'create' })
              }}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              新建员工
            </Button>
          </Can>
        }
        pagination={{
          page: search.page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: USERS_PAGE_SIZE_OPTIONS,
          onChange: (next) => {
            onSearchChange({
              ...search,
              page: next.page,
              page_size: next.page_size,
            })
          },
        }}
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
            <Users className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无符合条件的员工</p>
            <p className="text-xs text-muted">可调整上方筛选条件或重置查询条件后重试。</p>
          </div>
        }
      />

      <EmployeeDetailModal
        employeeId={detailEmployeeId}
        sessionManager={sessionManager}
        fallbackDepartments={filterDepartments}
        fallbackRoles={filterRoles}
        onClose={() => {
          setDetailEmployeeId(null)
        }}
        onNotFoundRefresh={() => {
          setDetailEmployeeId(null)
          setFeedback({
            status: 'danger',
            message: '目标员工不存在或已不在您的可见数据范围内，已刷新员工列表',
          })
          void refreshEmployees()
        }}
        onAssignmentsChanged={(empId) => {
          void refreshEmployees(empId)
        }}
      />

      <EmployeeFormModal
        key={
          formTarget === null
            ? 'emp-form-closed'
            : formTarget.mode === 'create'
              ? 'emp-form-create'
              : `emp-form-edit:${formTarget.employeeId}`
        }
        target={formTarget}
        fallbackDepartments={filterDepartments}
        sessionManager={sessionManager}
        onClose={() => {
          setFormTarget(null)
        }}
        onCreated={(created, oneTimeInitialPassword) => {
          setFormTarget(null)
          setFeedback({
            status: 'success',
            message: `已新增员工「${created.display_name}（${created.employee_no}）」`,
          })
          void refreshEmployees(created.employee_id)

          if (oneTimeInitialPassword) {
            initialPasswordBoxRef.current.password = oneTimeInitialPassword
            setInitialPasswordInfo({
              username: created.username,
              displayName: created.display_name,
              employeeNo: created.employee_no,
            })
          }
        }}
        onUpdated={(updated) => {
          setFormTarget(null)
          setFeedback({
            status: 'success',
            message: `已更新员工「${updated.display_name}（${updated.employee_no}）」资料`,
          })
          void refreshEmployees(updated.employee_id)
        }}
        onConflictRefresh={(message) => {
          const empId = formTarget?.mode === 'edit' ? formTarget.employeeId : undefined
          setFormTarget(null)
          setFeedback({ status: 'danger', message })
          void refreshEmployees(empId)
        }}
      />

      <EmployeeInitialPasswordModal
        key={initialPasswordInfo ? `pwd:${initialPasswordInfo.username}` : 'pwd-closed'}
        info={initialPasswordInfo}
        readPassword={readOneTimePassword}
        onClose={() => {
          initialPasswordBoxRef.current.password = null
          setInitialPasswordInfo(null)
        }}
      />

      <TransferEmployeeModal
        key={transferTarget ? `transfer:${transferTarget.employee_id}` : 'transfer-closed'}
        employee={transferTarget}
        departments={filterDepartments}
        sessionManager={sessionManager}
        onClose={() => {
          setTransferTarget(null)
        }}
        onTransferred={(updated) => {
          setTransferTarget(null)
          setFeedback({
            status: 'success',
            message: `已将员工「${updated.display_name}」调岗至「${updated.primary_department.name}」`,
          })
          void refreshEmployees(updated.employee_id)
        }}
        onConflictRefresh={(message) => {
          const empId = transferTarget?.employee_id
          setTransferTarget(null)
          setFeedback({ status: 'danger', message })
          void refreshEmployees(empId)
        }}
      />

      <EmployeeStatusDialog
        key={statusAction ? `status:${statusAction.employee.employee_id}:${statusAction.nextStatus}` : 'status-closed'}
        action={statusAction}
        currentEmployeeId={currentEmployeeId}
        onClose={() => {
          setStatusAction(null)
        }}
        onChanged={(updated, nextStatus) => {
          setStatusAction(null)
          const verb = nextStatus === TenantMembershipStatus.disabled ? '停用' : '启用'
          setFeedback({
            status: 'success',
            message: `已${verb}员工「${updated.display_name}」在本租户的成员关系`,
          })
          void refreshEmployees(updated.employee_id)
        }}
        onConflictRefresh={(message) => {
          const empId = statusAction?.employee.employee_id
          setStatusAction(null)
          setFeedback({ status: 'danger', message })
          void refreshEmployees(empId)
        }}
      />

      <ExportDialog
        isOpen={isExportOpen}
        onClose={() => {
          setIsExportOpen(false)
        }}
        title="导出员工数据"
        defaultFileName="员工列表.xlsx"
        sseClient={sessionManager.sseClient}
        createExport={async (scope) => {
          const res = await createExportMutation.mutateAsync({
            data: {
              scope,
              query: apiParams,
            },
          })
          if (res.status !== 201 && res.status !== 202) {
            throw new Error('创建员工导出任务失败')
          }
          return res.data
        }}
        getExport={(exportId) => pollExportMutation.mutateAsync(exportId)}
        downloadExport={(exportId) => downloadExportMutation.mutateAsync(exportId)}
        onRequestArchiveExport={
          canRequestArchiveExport
            ? () => {
                setArchiveApprovalTarget({
                  surface: 'tenant',
                  action: TenantApprovalActionInput.tenant_full_export,
                  dataSource: 'users.employees',
                  targetLabel: '全租户员工数据（users.employees）',
                })
              }
            : undefined
        }
      />

      <EffectivePermissionsModal
        key={effectiveEmployeeId ?? 'users-eff-closed'}
        employeeId={effectiveEmployeeId}
        sessionManager={sessionManager}
        onClose={() => {
          setEffectiveEmployeeId(null)
        }}
      />

      <CreateApprovalModal
        key={archiveApprovalTarget ? 'users-archive-export' : 'users-archive-export-closed'}
        target={archiveApprovalTarget}
        onClose={() => {
          setArchiveApprovalTarget(null)
        }}
        onCreated={(created) => {
          setFeedback({
            status: 'success',
            message: `已提交租户全量归档导出审批单（${created.approval_id}）`,
          })
        }}
      />
    </div>
  )
}
