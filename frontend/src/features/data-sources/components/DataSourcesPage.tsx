import { Alert, AlertDialog, Button, CloseButton, Input, Modal } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { CheckCircle2, Database, Plus, XCircle } from 'lucide-react'
import { useCallback, useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  DataSourceDbKind,
  DataSourceStatus,
  type DataSourceConnectionTestResponse,
  type DataSourceItem,
} from '@/api/generated/model'
import { Can, hasPermission } from '@/components/common/Can'
import { ProChip, ProRowActions, ProStatusDot, type ProRowActionItem } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { QueryFilter, type QueryFilterItem } from '@/components/common/QueryFilter'
import { DataSourceFormModal } from '@/features/data-sources/components/DataSourceFormModal'
import { DataSourceTablesModal } from '@/features/data-sources/components/DataSourceTablesModal'
import {
  DATA_SOURCE_DB_KIND_META,
  DATA_SOURCE_DEFAULT_PAGE,
  DATA_SOURCE_PAGE_SIZE_OPTIONS,
  DATA_SOURCE_PERMISSIONS,
  DATA_SOURCE_SSL_MODE_LABELS,
  DATA_SOURCE_STATUS_FILTER_OPTIONS,
  DATA_SOURCE_STATUS_META,
} from '@/features/data-sources/constants'
import {
  getGetDataSourceQueryKey,
  getInspectDataSourceTablesQueryKey,
  getListDataSourcesQueryKey,
  useDataSourcesListQuery,
  useDisableDataSource,
  useEnableDataSource,
  useTestDataSourceConnection,
} from '@/features/data-sources/hooks'
import {
  readConnectorConfigFromItem,
  resolveDataSourceActionError,
} from '@/features/data-sources/utils/data-source-helpers'
import { toListDataSourcesApiParams, type DataSourcesSearchParams } from '@/lib/data-sources-search'
import { formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface DataSourcesPageProps {
  search: DataSourcesSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: DataSourcesSearchParams) => void
  onCreateDataset?: (sourceId: string) => void
}

interface DataSourcesFilterBarProps {
  search: DataSourcesSearchParams
  isSubmitting: boolean
  onApply: (next: DataSourcesSearchParams) => void
  onReset: () => void
}

function DataSourcesFilterBar({ search, isSubmitting, onApply, onReset }: DataSourcesFilterBarProps) {
  const [draftKeyword, setDraftKeyword] = useState(search.keyword ?? '')
  const [draftStatus, setDraftStatus] = useState<string>(search.status ?? '')

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'keyword',
        label: '关键字',
        htmlFor: 'filter-ds-keyword',
        className: 'min-w-[220px]',
        content: (
          <Input
            id="filter-ds-keyword"
            value={draftKeyword}
            onChange={(event) => {
              setDraftKeyword(event.target.value)
            }}
            placeholder="编码 / 名称 / 主机 / 库名"
          />
        ),
      },
      {
        key: 'status',
        label: '状态',
        htmlFor: 'filter-ds-status',
        className: 'min-w-[140px]',
        content: (
          <ProSelect
            id="filter-ds-status"
            aria-label="筛选数据源状态"
            value={draftStatus}
            options={DATA_SOURCE_STATUS_FILTER_OPTIONS}
            onChange={setDraftStatus}
          />
        ),
      },
    ],
    [draftKeyword, draftStatus],
  )

  return (
    <QueryFilter
      ariaLabel="业务数据源筛选条件"
      items={filterItems}
      defaultVisibleCount={2}
      isSubmitting={isSubmitting}
      onSearch={() => {
        const kw = draftKeyword.trim()
        const status =
          draftStatus === DataSourceStatus.enabled || draftStatus === DataSourceStatus.disabled
            ? draftStatus
            : undefined
        onApply({
          page: DATA_SOURCE_DEFAULT_PAGE,
          page_size: search.page_size,
          ...(kw ? { keyword: kw } : {}),
          ...(status ? { status } : {}),
        })
      }}
      onReset={() => {
        setDraftKeyword('')
        setDraftStatus('')
        onReset()
      }}
    />
  )
}

interface StatusToggleTarget {
  item: DataSourceItem
  nextStatus: DataSourceStatus
}

interface TestFeedbackModalState {
  item: DataSourceItem
  result: DataSourceConnectionTestResponse
}

export function DataSourcesPage({
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
  onCreateDataset,
}: DataSourcesPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canManage = hasPermission(permissions, DATA_SOURCE_PERMISSIONS.manage)
  const canManageDatasets = hasPermission(permissions, 'analysis:dataset:manage')

  const [formState, setFormState] = useState<{ mode: 'create' | 'edit'; target: DataSourceItem | null } | null>(null)
  const [tablesTarget, setTablesTarget] = useState<DataSourceItem | null>(null)
  const [statusTarget, setStatusTarget] = useState<StatusToggleTarget | null>(null)
  const [testModalState, setTestModalState] = useState<TestFeedbackModalState | null>(null)
  const [testingId, setTestingId] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const apiParams = useMemo(() => toListDataSourcesApiParams(search), [search])
  const listQuery = useDataSourcesListQuery(apiParams, sessionManager)
  const enableMutation = useEnableDataSource()
  const disableMutation = useDisableDataSource()
  const testMutation = useTestDataSourceConnection()
  // 回调只依赖稳定的 mutateAsync：useMutation 每次渲染返回新对象，依赖整个对象会让表格列定义每次渲染都变、单元格重挂（#234）
  const testDataSourceConnection = testMutation.mutateAsync

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: DataSourceItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? search.page_size

  const refreshDataSources = useCallback(
    async (dataSourceId?: string) => {
      const tasks: Promise<unknown>[] = [queryClient.invalidateQueries({ queryKey: getListDataSourcesQueryKey() })]
      if (dataSourceId) {
        tasks.push(
          queryClient.invalidateQueries({ queryKey: getGetDataSourceQueryKey(dataSourceId) }),
          queryClient.invalidateQueries({ queryKey: getInspectDataSourceTablesQueryKey(dataSourceId) }),
        )
      }
      await Promise.all(tasks)
    },
    [queryClient],
  )

  const handleTestConnection = useCallback(
    async (item: DataSourceItem) => {
      setFeedback(null)
      setTestingId(item.id)
      try {
        const res = await testDataSourceConnection({ dataSourceId: item.id })
        if (res.status === 200) {
          setTestModalState({ item, result: res.data })
          await refreshDataSources(item.id)
        }
      } catch (error) {
        const resolved = resolveDataSourceActionError(error)
        if (resolved) {
          setFeedback({ status: 'danger', message: resolved.message })
        }
      } finally {
        setTestingId(null)
      }
    },
    [refreshDataSources, testDataSourceConnection],
  )

  const handleConfirmToggleStatus = async () => {
    if (!statusTarget) {
      return
    }
    setFeedback(null)
    const { item, nextStatus } = statusTarget
    try {
      const res =
        nextStatus === DataSourceStatus.enabled
          ? await enableMutation.mutateAsync({
              dataSourceId: item.id,
              data: { expected_version: item.version },
            })
          : await disableMutation.mutateAsync({
              dataSourceId: item.id,
              data: { expected_version: item.version },
            })
      if (res.status === 200) {
        setStatusTarget(null)
        setFeedback({
          status: 'success',
          message:
            nextStatus === DataSourceStatus.enabled
              ? `已启用业务数据源「${item.name}」`
              : `已停用业务数据源「${item.name}」`,
        })
        await refreshDataSources(item.id)
      }
    } catch (error) {
      setStatusTarget(null)
      const resolved = resolveDataSourceActionError(error)
      if (resolved) {
        setFeedback({ status: 'danger', message: resolved.message })
        if (resolved.shouldRefresh) {
          await refreshDataSources(item.id)
        }
      }
    }
  }

  const columns = useMemo<readonly ProTableColumn<DataSourceItem>[]>(
    () => [
      {
        id: 'name',
        header: '业务数据源',
        cell: (item) => {
          const kindMeta = DATA_SOURCE_DB_KIND_META[item.db_kind]
          return (
            <div className="flex max-w-[260px] min-w-[180px] flex-col gap-1">
              <div className="flex items-center gap-1.5">
                <span className="truncate font-medium text-foreground" title={item.name}>
                  {item.name}
                </span>
                <ProChip tone={kindMeta.tone}>{kindMeta.badgeLabel}</ProChip>
              </div>
              <span className="truncate font-mono text-xs text-muted" title={item.code}>
                {item.code}
              </span>
              {item.description ? (
                <span className="truncate text-xs text-muted" title={item.description}>
                  {item.description}
                </span>
              ) : null}
            </div>
          )
        },
      },
      {
        id: 'endpoint',
        header: '只读连接目标',
        cell: (item) => {
          const endpointText =
            item.db_kind === DataSourceDbKind.postgresql
              ? `${item.host}:${String(item.port)}`
              : `https://${item.host}:${String(item.port)}`
          const cfg = readConnectorConfigFromItem(item)
          const subText =
            item.db_kind === DataSourceDbKind.postgresql
              ? `${item.database_name}.${item.schema_name}`
              : item.db_kind === DataSourceDbKind.clickhouse_http
                ? `${item.database_name} · ${cfg.endpointPath}`
                : item.db_kind === DataSourceDbKind.remote_file_https
                  ? `${cfg.endpointPath} · ${cfg.fileFormat.toUpperCase()}`
                  : `${cfg.endpointPath}${cfg.recordsPath ? ` · ${cfg.recordsPath}` : ''}`
          return (
            <div className="flex max-w-[260px] min-w-[160px] flex-col gap-0.5">
              <span className="truncate font-mono text-xs text-foreground tabular-nums" title={endpointText}>
                {endpointText}
              </span>
              <span className="truncate font-mono text-xs text-muted" title={subText}>
                {subText}
              </span>
            </div>
          )
        },
      },
      {
        id: 'credentials',
        header: '只读账号与加密',
        cell: (item) => (
          <div className="flex flex-col gap-1 whitespace-nowrap">
            <div className="flex items-center gap-1.5">
              <span className="font-mono text-xs text-foreground">{item.username}</span>
              <ProChip tone="default">{DATA_SOURCE_SSL_MODE_LABELS[item.ssl_mode]}</ProChip>
            </div>
            <span className="font-mono text-xs text-muted">{item.password_masked}</span>
          </div>
        ),
      },
      {
        id: 'allowed_tables',
        header: '白名单表 / 资源',
        cell: (item) => {
          const tables = item.allowed_tables ?? []
          const preview = tables.join(', ')
          const unit = DATA_SOURCE_DB_KIND_META[item.db_kind].allowResourcePaths ? '条路径' : '张表'
          return (
            <div className="flex max-w-[180px] min-w-[120px] flex-col gap-0.5">
              <span className="text-xs font-medium text-foreground tabular-nums">
                {formatNumber(tables.length)} {unit}
              </span>
              <span className="truncate font-mono text-xs text-muted" title={preview || '未配置白名单'}>
                {preview || '未配置'}
              </span>
            </div>
          )
        },
      },
      {
        id: 'last_test',
        header: '最近连通性',
        cell: (item) => {
          if (item.last_tested_at === null || item.last_tested_at === undefined) {
            return <span className="text-xs whitespace-nowrap text-muted">尚未测试</span>
          }
          const ok = item.last_test_ok === true
          return (
            <div className="flex max-w-[200px] min-w-[140px] flex-col gap-0.5">
              <ProStatusDot tone={ok ? 'success' : 'danger'} label={ok ? '连接正常' : '连接异常'} />
              <span className="text-xs whitespace-nowrap text-muted tabular-nums">
                {formatDateTime(item.last_tested_at)}
              </span>
              {item.last_test_message ? (
                <span className="truncate text-xs text-muted" title={item.last_test_message}>
                  {item.last_test_message}
                </span>
              ) : null}
            </div>
          )
        },
      },
      {
        id: 'status',
        header: '状态',
        cell: (item) => {
          const meta = DATA_SOURCE_STATUS_META[item.status]
          return <ProStatusDot tone={meta.tone} label={meta.label} />
        },
      },
      {
        id: 'updated_at',
        header: '更新时间',
        cell: (item) => (
          <span className="text-xs whitespace-nowrap text-muted tabular-nums">{formatDateTime(item.updated_at)}</span>
        ),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (item) => {
          const actions: ProRowActionItem[] = [
            {
              key: 'tables',
              label: '表结构',
              onPress: () => {
                setFeedback(null)
                setTablesTarget(item)
              },
            },
          ]
          if (canManage) {
            if (canManageDatasets && onCreateDataset && item.status === DataSourceStatus.enabled) {
              actions.push({
                key: 'create-dataset',
                label: '新建数据集',
                onPress: () => {
                  onCreateDataset(item.id)
                },
              })
            }
            actions.push(
              {
                key: 'test',
                label: testingId === item.id ? '测试中…' : '测试连接',
                disabled: testingId !== null,
                onPress: () => {
                  void handleTestConnection(item)
                },
              },
              {
                key: 'edit',
                label: '编辑',
                onPress: () => {
                  setFeedback(null)
                  setFormState({ mode: 'edit', target: item })
                },
              },
            )
            if (item.status === DataSourceStatus.enabled) {
              actions.push({
                key: 'disable',
                label: '停用',
                tone: 'danger',
                onPress: () => {
                  setFeedback(null)
                  setStatusTarget({ item, nextStatus: DataSourceStatus.disabled })
                },
              })
            } else {
              actions.push({
                key: 'enable',
                label: '启用',
                onPress: () => {
                  setFeedback(null)
                  setStatusTarget({ item, nextStatus: DataSourceStatus.enabled })
                },
              })
            }
          }
          return <ProRowActions items={actions} />
        },
      },
    ],
    [canManage, canManageDatasets, handleTestConnection, onCreateDataset, testingId],
  )

  const filterBarKey = `${search.keyword ?? ''}|${search.status ?? ''}`
  const isTogglingStatus = enableMutation.isPending || disableMutation.isPending

  return (
    <div className="flex flex-col gap-3">
      <DataSourcesFilterBar
        key={filterBarKey}
        search={search}
        isSubmitting={listQuery.isFetching}
        onApply={onSearchChange}
        onReset={() => {
          onSearchChange({
            page: DATA_SOURCE_DEFAULT_PAGE,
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
              aria-label="关闭数据源提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="业务数据源管理"
        description="管理本租户的只读 PostgreSQL、HTTPS JSON API、ClickHouse HTTP 与远程 HTTPS CSV/Parquet 连接及白名单资源，供分析数据集取数。"
        ariaLabel="业务数据源列表"
        minTableWidthClassName="min-w-[1040px]"
        columns={columns}
        data={items}
        getRowId={(item) => item.id}
        totalLabel={(count) => `共 ${formatNumber(count)} 个业务数据源`}
        isLoading={listQuery.isPending}
        loadingText="正在加载业务数据源列表…"
        isFetching={listQuery.isFetching}
        errorMessage={listQuery.isError ? '加载业务数据源列表失败，请重试' : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        primaryActions={
          <Can permission={DATA_SOURCE_PERMISSIONS.manage}>
            <Button
              type="button"
              variant="primary"
              onPress={() => {
                setFeedback(null)
                setFormState({ mode: 'create', target: null })
              }}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              新建数据源
            </Button>
          </Can>
        }
        pagination={{
          page: search.page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: DATA_SOURCE_PAGE_SIZE_OPTIONS,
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
            <Database className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无业务数据源</p>
            <p className="text-xs text-muted">
              {canManage
                ? '点击右上角「新建数据源」接入本租户只读 PostgreSQL 业务库或 HTTPS JSON / ClickHouse HTTP / 远程文件只读连接器。'
                : '当前租户尚未配置业务数据源，请联系拥有管理权限的管理员新增配置。'}
            </p>
          </div>
        }
      />

      <DataSourceFormModal
        isOpen={formState !== null}
        mode={formState?.mode ?? 'create'}
        target={formState?.target ?? null}
        onClose={() => {
          setFormState(null)
        }}
        onSaved={(saved, mode) => {
          setFormState(null)
          setFeedback({
            status: 'success',
            message: mode === 'create' ? `已新建业务数据源「${saved.name}」` : `已保存业务数据源「${saved.name}」配置`,
          })
          void refreshDataSources(saved.id)
        }}
        onVersionConflict={() => {
          void refreshDataSources(formState?.target?.id)
        }}
      />

      <DataSourceTablesModal
        target={tablesTarget}
        sessionManager={sessionManager}
        onClose={() => {
          setTablesTarget(null)
        }}
      />

      <Modal.Backdrop
        isOpen={testModalState !== null}
        onOpenChange={(open) => {
          if (!open) {
            setTestModalState(null)
          }
        }}
      >
        <Modal.Container placement="center">
          <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[480px] flex-col overflow-hidden rounded-lg">
            {testModalState ? (
              <>
                <Modal.Header className="shrink-0">
                  <Modal.Icon
                    className={
                      testModalState.result.ok
                        ? 'bg-success-soft text-success-soft-foreground'
                        : 'bg-danger-soft text-danger-soft-foreground'
                    }
                  >
                    {testModalState.result.ok ? (
                      <CheckCircle2 className="size-5" aria-hidden="true" />
                    ) : (
                      <XCircle className="size-5" aria-hidden="true" />
                    )}
                  </Modal.Icon>
                  <Modal.Heading>{testModalState.result.ok ? '只读连接测试成功' : '只读连接测试失败'}</Modal.Heading>
                </Modal.Header>
                <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto overscroll-contain text-sm">
                  <div className="grid grid-cols-2 gap-2 rounded-lg border border-separator bg-surface-secondary p-3 text-xs">
                    <div className="min-w-0">
                      <span className="text-muted">数据源</span>
                      <p className="mt-0.5 font-medium break-words text-foreground">{testModalState.item.name}</p>
                    </div>
                    <div className="min-w-0">
                      <span className="text-muted">响应耗时</span>
                      <p className="mt-0.5 font-medium text-foreground tabular-nums">
                        {formatNumber(testModalState.result.latency_ms)} ms
                      </p>
                    </div>
                    <div className="min-w-0">
                      <span className="text-muted">连接器类型</span>
                      <p className="mt-0.5 font-medium text-foreground">
                        {DATA_SOURCE_DB_KIND_META[testModalState.item.db_kind].badgeLabel}
                      </p>
                    </div>
                    <div className="min-w-0">
                      <span className="text-muted">
                        {testModalState.item.db_kind === DataSourceDbKind.postgresql ? 'PostgreSQL 版本' : '服务端信息'}
                      </span>
                      <p className="mt-0.5 font-mono break-words text-foreground">
                        {testModalState.result.server_version ?? '—'}
                      </p>
                    </div>
                  </div>
                  <p className="text-xs leading-relaxed text-foreground">{testModalState.result.message}</p>
                  <p className="text-xs text-muted tabular-nums">
                    测试时间：{formatDateTime(testModalState.result.tested_at)}
                  </p>
                </Modal.Body>
                <Modal.Footer className="shrink-0">
                  <Button
                    type="button"
                    size="sm"
                    variant="primary"
                    onPress={() => {
                      setTestModalState(null)
                    }}
                  >
                    知道了
                  </Button>
                </Modal.Footer>
              </>
            ) : null}
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>

      <AlertDialog.Backdrop
        isOpen={statusTarget !== null}
        onOpenChange={(open) => {
          if (!open && !isTogglingStatus) {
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
                    status={statusTarget.nextStatus === DataSourceStatus.disabled ? 'danger' : 'accent'}
                  />
                  <AlertDialog.Heading>
                    {statusTarget.nextStatus === DataSourceStatus.disabled
                      ? `确认停用数据源「${statusTarget.item.name}」？`
                      : `确认启用数据源「${statusTarget.item.name}」？`}
                  </AlertDialog.Heading>
                </AlertDialog.Header>
                <AlertDialog.Body>
                  <p className="text-sm text-muted">
                    {statusTarget.nextStatus === DataSourceStatus.disabled
                      ? '停用后，引用此数据源的数据集将无法取数。'
                      : '启用后，分析数据集可重新读取此数据源的白名单表。'}
                  </p>
                </AlertDialog.Body>
                <AlertDialog.Footer>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    isDisabled={isTogglingStatus}
                    onPress={() => {
                      setStatusTarget(null)
                    }}
                  >
                    取消
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant={statusTarget.nextStatus === DataSourceStatus.disabled ? 'danger' : 'primary'}
                    isPending={isTogglingStatus}
                    onPress={() => {
                      void handleConfirmToggleStatus()
                    }}
                  >
                    {statusTarget.nextStatus === DataSourceStatus.disabled ? '确认停用' : '确认启用'}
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
