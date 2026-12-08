import { SearchCheck } from 'lucide-react'
import { useMemo, useState } from 'react'

import type { PermissionHolderItem } from '@/api/generated/model'
import { ProChip, ProRowActions } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { QueryFilter, type QueryFilterItem } from '@/components/common/QueryFilter'
import { EffectivePermissionsDrawer } from '@/features/grants/components/EffectivePermissionsDrawer'
import { EFFECTIVE_SOURCE_TYPE_META, GRANTS_DEFAULT_PAGE, GRANTS_PAGE_SIZE_OPTIONS } from '@/features/grants/constants'
import {
  useGrantsDepartmentTreeQuery,
  useGrantsPermissionCatalogQuery,
  usePermissionHoldersQuery,
} from '@/features/grants/hooks'
import type { PermissionHoldersSearchParams } from '@/features/grants/utils/grant-helpers'
import { flattenDepartmentTree } from '@/features/org/utils/department-tree'
import { formatDateTime, formatNumber, formatRemainingDuration } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface PermissionHoldersPageProps {
  search: PermissionHoldersSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: PermissionHoldersSearchParams) => void
}

export function PermissionHoldersPage({
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
}: PermissionHoldersPageProps) {
  const [draftPermCode, setDraftPermCode] = useState(search.permission_code ?? '')
  const [draftDeptId, setDraftDeptId] = useState(search.department_id ?? '')
  const [traceEmployeeId, setTraceEmployeeId] = useState<string | null>(null)

  const permCatalogQuery = useGrantsPermissionCatalogQuery(sessionManager)
  const deptTreeQuery = useGrantsDepartmentTreeQuery(sessionManager)

  const holdersQuery = usePermissionHoldersQuery(
    search.permission_code
      ? {
          permission_code: search.permission_code,
          ...(search.department_id ? { department_id: search.department_id } : {}),
          page: search.page,
          page_size: search.page_size,
        }
      : null,
    sessionManager,
  )

  const permGroups = useMemo(
    () => (permCatalogQuery.data?.status === 200 ? permCatalogQuery.data.data : []),
    [permCatalogQuery.data],
  )
  const flatDepartments = useMemo(() => {
    const root = deptTreeQuery.data?.status === 200 ? deptTreeQuery.data.data.root : null
    return root ? flattenDepartmentTree(root) : []
  }, [deptTreeQuery.data])

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'permission_code',
        label: '权限码',
        htmlFor: 'holders-perm-select',
        className: 'min-w-[260px]',
        content: (
          <ProSelect
            id="holders-perm-select"
            aria-label="选择要反查的权限码"
            placeholder="请选择权限码"
            value={draftPermCode}
            onChange={(nextValue) => {
              setDraftPermCode(nextValue)
            }}
            options={permGroups.flatMap((g) =>
              g.permissions.map((p) => ({
                value: p.code,
                label: `${p.title}（${p.code}）`,
                description: g.module_title,
              })),
            )}
          />
        ),
      },
      {
        key: 'department_id',
        label: '部门域（可选）',
        htmlFor: 'holders-dept-select',
        className: 'min-w-[200px]',
        content: (
          <ProSelect
            id="holders-dept-select"
            aria-label="限定部门域"
            value={draftDeptId}
            onChange={(nextValue) => {
              setDraftDeptId(nextValue)
            }}
            options={[
              { value: '', label: '任意部门域' },
              ...flatDepartments.map((entry) => ({
                value: entry.node.department_id,
                label: `${entry.depth > 0 ? `${'　'.repeat(entry.depth)}└ ` : ''}${entry.node.name}`,
              })),
            ]}
          />
        ),
      },
    ],
    [draftDeptId, draftPermCode, flatDepartments, permGroups],
  )

  const columns = useMemo<readonly ProTableColumn<PermissionHolderItem>[]>(
    () => [
      {
        id: 'employee',
        header: '员工',
        isRowHeader: true,
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <div className="flex flex-col gap-0.5 text-xs">
            <span className="font-medium text-foreground">{item.employee.display_name}</span>
            {item.employee.employee_no ? (
              <span className="font-mono text-muted">{item.employee.employee_no}</span>
            ) : null}
          </div>
        ),
      },
      {
        id: 'domains',
        header: '持有部门域',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <div className="inline-flex flex-nowrap items-center gap-1 whitespace-nowrap">
            {item.domains.map((d) => (
              <ProChip key={d.department_id} tone="accent">
                {d.name}
              </ProChip>
            ))}
          </div>
        ),
      },
      {
        id: 'source_types',
        header: '授权来源',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <div className="inline-flex flex-nowrap items-center gap-1 whitespace-nowrap">
            {item.source_types.map((src) => (
              <ProChip key={src} tone={EFFECTIVE_SOURCE_TYPE_META[src]?.tone ?? 'default'}>
                {EFFECTIVE_SOURCE_TYPE_META[src]?.label ?? src}
              </ProChip>
            ))}
          </div>
        ),
      },
      {
        id: 'expires_at',
        header: '最早到期时间',
        cellClassName: 'whitespace-nowrap text-xs tabular-nums',
        cell: (item) =>
          item.expires_at ? (
            <div className="flex flex-col gap-0.5">
              <span>{formatDateTime(item.expires_at)}</span>
              <span className="text-[11px] text-muted">{formatRemainingDuration(item.expires_at)}</span>
            </div>
          ) : (
            <span className="text-muted">长期有效</span>
          ),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (item) => (
          <ProRowActions
            items={[
              {
                key: 'trace',
                label: '有效权限溯源',
                onPress: () => {
                  setTraceEmployeeId(item.employee.employee_id)
                },
              },
            ]}
          />
        ),
      },
    ],
    [],
  )

  const listData = holdersQuery.data?.status === 200 ? holdersQuery.data.data : undefined

  return (
    <div className="flex flex-col gap-3">
      <QueryFilter
        ariaLabel="权限反查条件"
        items={filterItems}
        defaultVisibleCount={2}
        isSubmitting={holdersQuery.isFetching}
        onSearch={() => {
          onSearchChange({
            page: GRANTS_DEFAULT_PAGE,
            page_size: search.page_size,
            ...(draftPermCode ? { permission_code: draftPermCode } : {}),
            ...(draftDeptId ? { department_id: draftDeptId } : {}),
          })
        }}
        onReset={() => {
          setDraftPermCode('')
          setDraftDeptId('')
          onSearchChange({
            page: GRANTS_DEFAULT_PAGE,
            page_size: search.page_size,
          })
        }}
      />

      <ProTable
        title="权限持有人反查"
        description="按权限码（可选限定部门域）实时现算拥有该权限的全部可见员工、持有域与授权来源"
        ariaLabel="权限持有人列表"
        minTableWidthClassName="min-w-[820px]"
        columns={columns}
        data={search.permission_code ? (listData?.items ?? []) : []}
        getRowId={(item) => item.employee.employee_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 名持有人`}
        isLoading={Boolean(search.permission_code) && holdersQuery.isPending}
        loadingText="正在反查权限持有人…"
        isFetching={holdersQuery.isFetching}
        errorMessage={holdersQuery.isError ? '权限反查失败，请重试' : null}
        onRefresh={() => {
          if (search.permission_code) {
            void holdersQuery.refetch()
          }
        }}
        pagination={{
          page: search.page,
          pageSize: listData?.page_size ?? search.page_size,
          total: search.permission_code ? (listData?.total ?? 0) : 0,
          pageSizeOptions: GRANTS_PAGE_SIZE_OPTIONS,
          onChange: (next) => {
            onSearchChange({ ...search, page: next.page, page_size: next.page_size })
          },
        }}
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
            <SearchCheck className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">
              {search.permission_code ? '当前条件下无持有人' : '请先在上方选择要反查的权限码'}
            </p>
          </div>
        }
      />

      <EffectivePermissionsDrawer
        key={traceEmployeeId ?? 'holders-trace-closed'}
        employeeId={traceEmployeeId}
        sessionManager={sessionManager}
        onClose={() => {
          setTraceEmployeeId(null)
        }}
      />
    </div>
  )
}
