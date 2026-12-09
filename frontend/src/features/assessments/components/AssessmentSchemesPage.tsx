import { Alert, AlertDialog, Button, CloseButton, Input } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { useRouter } from '@tanstack/react-router'
import { FileSpreadsheet, Plus } from 'lucide-react'
import { useCallback, useMemo, useState } from 'react'
import { useStore } from 'zustand'

import { AssessmentSchemeStatus, DataSourceStatus, type AssessmentSchemeItem } from '@/api/generated/model'
import { Can, hasPermission } from '@/components/common/Can'
import { ProChip, ProRowActions, ProStatusDot, type ProRowActionItem } from '@/components/common/ProChip'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { QueryFilter, type QueryFilterItem } from '@/components/common/QueryFilter'
import { AssessmentSchemeFormModal } from '@/features/assessments/components/AssessmentSchemeFormModal'
import {
  ASSESSMENT_DEFAULT_PAGE,
  ASSESSMENT_PAGE_SIZE_OPTIONS,
  ASSESSMENT_PERMISSIONS,
  ASSESSMENT_SCHEME_STATUS_FILTER_OPTIONS,
  ASSESSMENT_SCHEME_STATUS_META,
} from '@/features/assessments/constants'
import {
  getGetAssessmentSchemeQueryKey,
  getListAssessmentSchemesQueryKey,
  useAssessmentDataSourceOptionsQuery,
  useAssessmentSchemesListQuery,
  useUpdateAssessmentScheme,
} from '@/features/assessments/hooks'
import { resolveAssessmentActionError } from '@/features/assessments/utils/assessment-helpers'
import { buildDataSourceCatalog, buildDepartmentCatalog } from '@/features/assessments/utils/catalog-options'
import {
  toListAssessmentSchemesApiParams,
  type AssessmentSchemesSearchParams,
} from '@/features/assessments/utils/search-params'
import { useDepartmentTreeQuery } from '@/features/org/hooks'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AssessmentSchemesPageProps {
  search: AssessmentSchemesSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: AssessmentSchemesSearchParams) => void
}

interface SchemesFilterBarProps {
  search: AssessmentSchemesSearchParams
  departmentOptions: readonly ProSelectOption[]
  showDepartmentFilter: boolean
  isSubmitting: boolean
  onApply: (next: AssessmentSchemesSearchParams) => void
  onReset: () => void
}

function SchemesFilterBar({
  search,
  departmentOptions,
  showDepartmentFilter,
  isSubmitting,
  onApply,
  onReset,
}: SchemesFilterBarProps) {
  const [draftKeyword, setDraftKeyword] = useState(search.keyword ?? '')
  const [draftStatus, setDraftStatus] = useState<string>(search.status ?? '')
  const [draftDepartmentId, setDraftDepartmentId] = useState<string>(search.department_id ?? '')

  const departmentFilterOptions = useMemo<readonly ProSelectOption[]>(
    () => [{ value: '', label: '全部部门' }, ...departmentOptions],
    [departmentOptions],
  )

  const filterItems = useMemo<readonly QueryFilterItem[]>(() => {
    const items: QueryFilterItem[] = [
      {
        key: 'keyword',
        label: '关键字',
        htmlFor: 'filter-assessment-scheme-keyword',
        className: 'sm:min-w-[220px]',
        content: (
          <Input
            id="filter-assessment-scheme-keyword"
            value={draftKeyword}
            onChange={(event) => {
              setDraftKeyword(event.target.value)
            }}
            placeholder="例如：sales_monthly 或销售绩效"
            className="h-8 text-xs"
          />
        ),
      },
      {
        key: 'status',
        label: '状态',
        htmlFor: 'filter-assessment-scheme-status',
        className: 'sm:min-w-[140px]',
        content: (
          <ProSelect
            id="filter-assessment-scheme-status"
            aria-label="筛选方案状态"
            size="sm"
            value={draftStatus}
            options={ASSESSMENT_SCHEME_STATUS_FILTER_OPTIONS}
            onChange={setDraftStatus}
          />
        ),
      },
    ]

    if (showDepartmentFilter) {
      items.push({
        key: 'department_id',
        label: '归属部门',
        htmlFor: 'filter-assessment-scheme-department',
        className: 'sm:min-w-[190px]',
        content: (
          <ProSelect
            id="filter-assessment-scheme-department"
            aria-label="筛选归属部门"
            size="sm"
            searchable
            value={draftDepartmentId}
            options={departmentFilterOptions}
            onChange={setDraftDepartmentId}
          />
        ),
      })
    }

    return items
  }, [departmentFilterOptions, draftDepartmentId, draftKeyword, draftStatus, showDepartmentFilter])

  return (
    <QueryFilter
      ariaLabel="考核方案筛选条件"
      items={filterItems}
      defaultVisibleCount={3}
      isSubmitting={isSubmitting}
      onSearch={() => {
        const kw = draftKeyword.trim()
        const status =
          draftStatus === AssessmentSchemeStatus.active || draftStatus === AssessmentSchemeStatus.archived
            ? draftStatus
            : undefined
        const departmentId = draftDepartmentId.trim() || undefined
        onApply({
          page: ASSESSMENT_DEFAULT_PAGE,
          page_size: search.page_size,
          ...(kw ? { keyword: kw } : {}),
          ...(status ? { status } : {}),
          ...(departmentId ? { department_id: departmentId } : {}),
        })
      }}
      onReset={() => {
        setDraftKeyword('')
        setDraftStatus('')
        setDraftDepartmentId('')
        onReset()
      }}
    />
  )
}

interface StatusToggleTarget {
  item: AssessmentSchemeItem
  nextStatus: AssessmentSchemeStatus
}

export function AssessmentSchemesPage({
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
}: AssessmentSchemesPageProps) {
  const router = useRouter()
  const queryClient = useQueryClient()
  const session = useStore(sessionManager.store, (state) => state.session)
  const permissions = session?.permissions
  const canManage = hasPermission(permissions, ASSESSMENT_PERMISSIONS.schemeManage)
  const canReadDepartments = hasPermission(permissions, ASSESSMENT_PERMISSIONS.departmentRead)
  const canReadDataSources = hasPermission(permissions, ASSESSMENT_PERMISSIONS.dataSourceRead)

  const [formState, setFormState] = useState<{ mode: 'create' | 'edit'; target: AssessmentSchemeItem | null } | null>(
    null,
  )
  const [statusTarget, setStatusTarget] = useState<StatusToggleTarget | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const apiParams = useMemo(() => toListAssessmentSchemesApiParams(search), [search])
  const listQuery = useAssessmentSchemesListQuery(apiParams, sessionManager)
  const departmentTreeQuery = useDepartmentTreeQuery(sessionManager, { enabled: canReadDepartments })
  const dataSourcesQuery = useAssessmentDataSourceOptionsQuery(
    { status: DataSourceStatus.enabled, page: 1, page_size: 100 },
    sessionManager,
    { enabled: canReadDataSources },
  )
  const updateSchemeMutation = useUpdateAssessmentScheme()

  const departmentRoot = departmentTreeQuery.data?.status === 200 ? departmentTreeQuery.data.data.root : null
  const departmentCatalog = useMemo(
    () => buildDepartmentCatalog(departmentRoot, session?.employee?.primary_department ?? null),
    [departmentRoot, session?.employee?.primary_department],
  )

  const dataSourceItems = useMemo(
    () => (dataSourcesQuery.data?.status === 200 ? dataSourcesQuery.data.data.items : []),
    [dataSourcesQuery.data],
  )
  const dataSourceCatalog = useMemo(() => buildDataSourceCatalog(dataSourceItems), [dataSourceItems])

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: AssessmentSchemeItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? search.page_size

  const listErrorMessage = useMemo(() => {
    if (!listQuery.isError) {
      return null
    }
    const resolved = resolveAssessmentActionError(listQuery.error)
    return resolved?.message ?? '加载考核方案列表失败，请稍后重试'
  }, [listQuery.error, listQuery.isError])

  const refreshSchemes = useCallback(
    async (schemeId?: string) => {
      const tasks: Promise<unknown>[] = [
        queryClient.invalidateQueries({ queryKey: getListAssessmentSchemesQueryKey() }),
      ]
      if (schemeId) {
        tasks.push(queryClient.invalidateQueries({ queryKey: getGetAssessmentSchemeQueryKey(schemeId) }))
      }
      await Promise.all(tasks)
    },
    [queryClient],
  )

  const navigateToDetail = useCallback(
    (schemeId: string) => {
      void router.navigate({
        to: '/assessment/schemes/$schemeId',
        params: { schemeId },
      })
    },
    [router],
  )

  const handleConfirmStatusToggle = async () => {
    if (!statusTarget) {
      return
    }
    setFeedback(null)
    const { item, nextStatus } = statusTarget
    try {
      const res = await updateSchemeMutation.mutateAsync({
        schemeId: item.id,
        data: {
          expected_version: item.version,
          status: nextStatus,
        },
      })
      if (res.status === 200) {
        setStatusTarget(null)
        setFeedback({
          status: 'success',
          message:
            nextStatus === AssessmentSchemeStatus.archived
              ? `已归档考核方案「${item.name}」`
              : `已恢复启用考核方案「${item.name}」`,
        })
        await refreshSchemes(item.id)
      }
    } catch (error) {
      setStatusTarget(null)
      const resolved = resolveAssessmentActionError(error, {
        expectedVersion: item.version,
        context: 'scheme',
      })
      if (resolved) {
        setFeedback({ status: 'danger', message: resolved.message })
        if (resolved.shouldRefresh) {
          await refreshSchemes(item.id)
        }
      }
    }
  }

  const columns = useMemo<readonly ProTableColumn<AssessmentSchemeItem>[]>(
    () => [
      {
        id: 'name',
        header: '考核方案',
        cell: (item) => (
          <div className="flex max-w-[280px] min-w-[180px] flex-col gap-0.5">
            <button
              type="button"
              className="w-fit max-w-full cursor-pointer truncate rounded-xs text-start text-sm font-medium text-link underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
              title={item.name}
              onClick={() => {
                navigateToDetail(item.id)
              }}
            >
              {item.name}
            </button>
            <span className="truncate font-mono text-xs text-muted" title={item.code}>
              {item.code}
            </span>
            {item.description ? (
              <span className="truncate text-xs text-muted" title={item.description}>
                {item.description}
              </span>
            ) : null}
          </div>
        ),
      },
      {
        id: 'department',
        header: '归属部门',
        cell: (item) => {
          const deptName = departmentCatalog.nameById.get(item.department_id)
          const deptPath = departmentCatalog.pathById.get(item.department_id)
          const displayLabel = deptName ?? `${item.department_id.slice(0, 8)}…`
          return (
            <div className="flex max-w-[200px] min-w-[120px] flex-col gap-0.5">
              <span className="truncate text-xs font-medium text-foreground" title={deptPath ?? item.department_id}>
                {displayLabel}
              </span>
              {deptPath && deptPath !== deptName ? (
                <span className="truncate text-xs text-muted" title={deptPath}>
                  {deptPath}
                </span>
              ) : null}
            </div>
          )
        },
      },
      {
        id: 'default_data_source',
        header: '默认数据源',
        cell: (item) => {
          if (!item.default_data_source_id) {
            return <span className="text-xs whitespace-nowrap text-muted">未指定</span>
          }
          const ds = dataSourceCatalog.itemById.get(item.default_data_source_id)
          if (!ds) {
            return (
              <span className="font-mono text-xs whitespace-nowrap text-muted" title={item.default_data_source_id}>
                {item.default_data_source_id.slice(0, 8)}…
              </span>
            )
          }
          return (
            <div className="flex max-w-[200px] min-w-[130px] flex-col gap-0.5">
              <span className="truncate text-xs font-medium text-foreground" title={ds.name}>
                {ds.name}
              </span>
              <span className="truncate font-mono text-xs text-muted" title={ds.code}>
                {ds.code}
              </span>
            </div>
          )
        },
      },
      {
        id: 'status',
        header: '状态',
        cell: (item) => {
          const meta = ASSESSMENT_SCHEME_STATUS_META[item.status]
          return <ProStatusDot tone={meta.tone} label={meta.label} />
        },
      },
      {
        id: 'access',
        header: '协作权限',
        cell: (item) => (
          <ProChip tone={item.can_edit ? 'accent' : 'default'}>{item.can_edit ? '可编辑' : '仅只读'}</ProChip>
        ),
      },
      {
        id: 'version',
        header: '版本',
        cell: (item) => (
          <span className="font-mono text-xs whitespace-nowrap text-muted tabular-nums">
            v{formatNumber(item.version)}
          </span>
        ),
      },
      {
        id: 'updated_at',
        header: '更新时间',
        cell: (item) => (
          <span className="text-xs whitespace-nowrap text-muted tabular-nums">
            {formatDateTime(item.updated_at, { emptyText: EMPTY_DISPLAY })}
          </span>
        ),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (item) => {
          const actions: ProRowActionItem[] = [
            {
              key: 'detail',
              label: '详情',
              onPress: () => {
                navigateToDetail(item.id)
              },
            },
          ]

          if (canManage && item.can_edit) {
            actions.push({
              key: 'edit',
              label: '编辑',
              onPress: () => {
                setFeedback(null)
                setFormState({ mode: 'edit', target: item })
              },
            })
            if (item.status === AssessmentSchemeStatus.active) {
              actions.push({
                key: 'archive',
                label: '归档',
                tone: 'danger',
                onPress: () => {
                  setFeedback(null)
                  setStatusTarget({ item, nextStatus: AssessmentSchemeStatus.archived })
                },
              })
            } else {
              actions.push({
                key: 'activate',
                label: '恢复启用',
                onPress: () => {
                  setFeedback(null)
                  setStatusTarget({ item, nextStatus: AssessmentSchemeStatus.active })
                },
              })
            }
          }

          return <ProRowActions items={actions} />
        },
      },
    ],
    [canManage, dataSourceCatalog.itemById, departmentCatalog.nameById, departmentCatalog.pathById, navigateToDetail],
  )

  const filterBarKey = `${search.keyword ?? ''}|${search.status ?? ''}|${search.department_id ?? ''}`
  const hasFilters = Boolean(search.keyword || search.status || search.department_id)

  return (
    <div className="flex flex-col gap-3">
      <SchemesFilterBar
        key={filterBarKey}
        search={search}
        departmentOptions={departmentCatalog.options}
        showDepartmentFilter={canReadDepartments && departmentCatalog.options.length > 0}
        isSubmitting={listQuery.isFetching}
        onApply={onSearchChange}
        onReset={() => {
          onSearchChange({
            page: ASSESSMENT_DEFAULT_PAGE,
            page_size: search.page_size,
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
              aria-label="关闭考核方案提示"
              onPress={() => {
                setFeedback(null)
                setFormState({ mode: 'create', target: null })
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="考核方案"
        description="按部门域与对象级协作者授权管理月度考核方案，维护默认只读数据源与公式版本工作台入口"
        ariaLabel="考核方案列表"
        minTableWidthClassName="min-w-[1040px]"
        columns={columns}
        data={items}
        getRowId={(item) => item.id}
        totalLabel={(count) => `共 ${formatNumber(count)} 个考核方案`}
        isLoading={listQuery.isPending}
        loadingText="正在加载考核方案列表…"
        isFetching={listQuery.isFetching}
        errorMessage={listErrorMessage}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        primaryActions={
          <Can permission={ASSESSMENT_PERMISSIONS.schemeManage} sessionManager={sessionManager}>
            <Button
              type="button"
              size="sm"
              variant="primary"
              onPress={() => {
                setFeedback(null)
                setFormState({ mode: 'create', target: null })
              }}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              新建方案
            </Button>
          </Can>
        }
        pagination={{
          page: search.page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: ASSESSMENT_PAGE_SIZE_OPTIONS,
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
            <FileSpreadsheet className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">
              {hasFilters ? '未找到符合筛选条件的考核方案' : '暂无考核方案'}
            </p>
            <p className="text-xs text-muted">
              {hasFilters
                ? '可以清空筛选条件后重新查看全部授权可见的考核方案。'
                : canManage
                  ? '点击右上角「新建方案」创建考核方案，随后可在详情页配置协作者与月度公式版本。'
                  : '当前账号下尚无可见考核方案，如需访问请联系方案负责人授予协作者权限。'}
            </p>
          </div>
        }
      />

      <AssessmentSchemeFormModal
        isOpen={formState !== null}
        mode={formState?.mode ?? 'create'}
        target={formState?.target ?? null}
        departmentOptions={departmentCatalog.options}
        dataSourceOptions={dataSourceCatalog.options}
        canReadDepartments={canReadDepartments}
        canReadDataSources={canReadDataSources}
        defaultDepartmentId={session?.employee?.primary_department.department_id}
        onClose={() => {
          setFormState(null)
        }}
        onSaved={(saved, mode) => {
          setFormState(null)
          setFeedback({
            status: 'success',
            message: mode === 'create' ? `已新建考核方案「${saved.name}」` : `已保存考核方案「${saved.name}」配置`,
          })
          void refreshSchemes(saved.id)
        }}
        onVersionConflict={() => {
          void refreshSchemes(formState?.target?.id)
        }}
      />

      <AlertDialog.Backdrop
        isOpen={statusTarget !== null}
        onOpenChange={(open) => {
          if (!open && !updateSchemeMutation.isPending) {
            setStatusTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px] rounded-lg">
            {statusTarget ? (
              <>
                <AlertDialog.Header>
                  <AlertDialog.Icon
                    status={statusTarget.nextStatus === AssessmentSchemeStatus.archived ? 'danger' : 'accent'}
                  />
                  <AlertDialog.Heading>
                    {statusTarget.nextStatus === AssessmentSchemeStatus.archived
                      ? `归档考核方案「${statusTarget.item.name}」？`
                      : `恢复启用考核方案「${statusTarget.item.name}」？`}
                  </AlertDialog.Heading>
                </AlertDialog.Header>
                <AlertDialog.Body>
                  <p className="text-sm text-muted">
                    {statusTarget.nextStatus === AssessmentSchemeStatus.archived
                      ? '归档后，该考核方案仍可查看历史公式版本与结果记录，可随时恢复启用。'
                      : '恢复启用后，该考核方案将重新进入生效中状态，可继续维护公式版本与月度考核。'}
                  </p>
                </AlertDialog.Body>
                <AlertDialog.Footer>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    isDisabled={updateSchemeMutation.isPending}
                    onPress={() => {
                      setStatusTarget(null)
                    }}
                  >
                    取消
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant={statusTarget.nextStatus === AssessmentSchemeStatus.archived ? 'danger' : 'primary'}
                    isPending={updateSchemeMutation.isPending}
                    onPress={() => {
                      void handleConfirmStatusToggle()
                    }}
                  >
                    {statusTarget.nextStatus === AssessmentSchemeStatus.archived ? '确认归档' : '确认恢复'}
                  </Button>
                </AlertDialog.Footer>
              </>
            ) : null}
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </div>
  )
}
