import { Alert, Button, Chip, Input, InputGroup, Modal, Tabs } from '@heroui/react'
import { useMutation } from '@tanstack/react-query'
import {
  ExternalLink,
  FileSpreadsheet,
  GitBranch,
  Layers,
  Network,
  Plus,
  RefreshCw,
  Search,
  Shield,
  ShieldAlert,
  Table2,
  X,
} from 'lucide-react'
import { useMemo, useRef, useState } from 'react'
import { useStore } from 'zustand'

import type {
  AnalysisProjectItem,
  DatasetGrant,
  DatasetItem,
  DatasetSave,
  ExternalBinding,
} from '@/api/generated/model'
import {
  deleteAnalysisDataset,
  getListAnalysisCanvasesQueryKey,
  getListAnalysisDatasetsQueryKey,
  getListAnalysisProjectsQueryKey,
  refreshAnalysisDerivedDataset,
  renameAnalysisDataset,
  saveAnalysisDataset,
  useListAnalysisCanvases,
  useListAnalysisDatasets,
  useListAnalysisProjects,
} from '@/api/generated/react-query/analysis/analysis'
import { hasPermission } from '@/components/common/Can'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable } from '@/components/common/ProTable'
import { DatasetPoliciesModal } from '@/features/analysis/DatasetPoliciesModal'
import { DataSourcePicker } from '@/features/analysis/DataSourcePicker'
import { CreateFileDatasetModal, FileBatchesModal } from '@/features/analysis/FileDatasetModals'
import { LineageDrawer } from '@/features/analysis/LineageDrawer'
import { StandaloneAssetGovernanceModal } from '@/features/analysis/StandaloneAssetGovernanceModal'
import { ManualTableBuilderModal } from '@/features/canvas/ManualTableBuilderModal'
import { DATA_SOURCE_PERMISSIONS } from '@/features/data-sources/constants'
import { useDataSourceTablesQuery } from '@/features/data-sources/hooks'
import { useDepartmentTreeQuery } from '@/features/org/hooks'
import { flattenDepartmentTree } from '@/features/org/utils/department-tree'
import { useEmployeesListQuery } from '@/features/users/hooks'
import { ApiError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

const labels: Record<DatasetItem['kind'], string> = {
  employees: '员工',
  departments: '部门',
  external: '外部只读表',
  file: '持久文件集',
  derived: '派生数据集',
}
const blank: ExternalBinding = { source_id: '', table: '', columns: {}, person_related: true }
const STANDALONE_PROJECT = '__standalone__'
type Dialog =
  | { mode: '新建'; initialSourceId?: string }
  | { mode: '保存文件' }
  | { mode: '手工建表' }
  | { mode: '独立资产治理' }
  | {
      mode: '编辑' | '删除' | '查看结构' | '重命名' | '引用画布' | '批次管理' | '五级授权' | '血缘与影响'
      item: DatasetItem
    }

function Binding({ value, onChange }: { value: ExternalBinding; onChange: (next: ExternalBinding) => void }) {
  const tables = useDataSourceTablesQuery(value.source_id)
  const available = tables.data?.status === 200 ? (tables.data.data.tables ?? []).filter((t) => t.exists_in_schema) : []
  const columns = available.find((t) => t.table_name === value.table)?.columns ?? []
  const fields = columns.map((c) => ({ value: c.column_name, label: c.column_name }))
  return (
    <>
      <DataSourcePicker
        value={value.source_id}
        onChange={(source_id) => {
          onChange({ ...blank, source_id })
        }}
      />
      <ProSelect
        label="白名单表"
        value={value.table}
        options={available.map((t) => ({ value: t.table_name, label: t.table_name }))}
        onChange={(table) => {
          onChange({ ...blank, source_id: value.source_id, table })
        }}
      />
      {tables.isError && <p role="alert">无法加载数据源结构，请检查连接和读取权限。</p>}
      {value.table && (
        <>
          <ProSelect
            label="人员信息"
            value={value.person_related ? 'yes' : 'no'}
            options={[
              { value: 'yes', label: '涉人，按工号去重' },
              { value: 'no', label: '不涉人，独立业务表（部门列可选）' },
            ]}
            onChange={(v) => {
              onChange({ ...value, person_related: v === 'yes', employee_no_column: null, columns: {} })
            }}
          />
          {value.person_related && (
            <ProSelect
              label="工号列"
              value={value.employee_no_column ?? ''}
              options={fields}
              onChange={(employee_no_column) => {
                onChange({ ...value, employee_no_column })
              }}
            />
          )}
          <ProSelect
            label="部门编号列"
            description="可选。非涉人市场表留空后按五级策略授权；涉人表留空时按工号匹配主部门。"
            clearable
            value={value.department_id_column ?? ''}
            options={fields}
            onChange={(v) => {
              onChange({ ...value, department_id_column: v || null })
            }}
          />
          <h3 className="font-medium">可用字段</h3>
          <p className="text-xs text-muted">
            {value.person_related
              ? '仅按系统主部门汇总。请选择数值度量，工号仅用于映射和去重。'
              : '映射键仅用于校验。请勿开放姓名、联系方式等个人信息。'}
          </p>
          {columns
            .filter((c) => ![value.employee_no_column, value.department_id_column].includes(c.column_name))
            .map(({ column_name: key, data_type }) => (
              <ProSelect
                key={key}
                label={key + ' · ' + data_type}
                value={typeof value.columns[key] === 'string' ? value.columns[key] : 'none'}
                options={[
                  { value: 'none', label: '不公开' },
                  ...(value.person_related ? [] : [{ value: 'dimension', label: '维度' }]),
                  { value: 'measure', label: '度量' },
                ]}
                onChange={(v) => {
                  const next = Object.fromEntries(Object.entries(value.columns).filter(([name]) => name !== key))
                  if (v !== 'none') next[key] = v
                  onChange({ ...value, columns: next })
                }}
              />
            ))}
        </>
      )}
    </>
  )
}

export function Grants({
  items,
  change,
  canvas = false,
}: {
  items: DatasetGrant[]
  change: (g: DatasetGrant[]) => void
  canvas?: boolean
}) {
  const permissions = useStore(sessionManager.store, (s) => s.session?.permissions)
  const [type, setType] = useState<DatasetGrant['grantee_type']>('employee')
  const [keyword, setKeyword] = useState('')
  const people = useEmployeesListQuery(
    { page: 1, page_size: 20, ...(keyword.trim() ? { keyword: keyword.trim() } : {}) },
    sessionManager,
    { enabled: type === 'employee' && hasPermission(permissions, 'user:employee:read'), retry: false },
  )
  const tree = useDepartmentTreeQuery(sessionManager, { enabled: hasPermission(permissions, 'org:department:read') })
  const options =
    type === 'employee'
      ? people.data?.status === 200
        ? people.data.data.items.map((e) => ({ value: e.employee_id, label: e.display_name + ' · ' + e.employee_no }))
        : []
      : tree.data?.status === 200
        ? flattenDepartmentTree(tree.data.data.root).map((d) => ({
            value: d.node.department_id,
            label: d.pathNames.join(' / '),
          }))
        : []
  return (
    <section className="flex flex-col gap-2">
      <h3 className="font-medium">协作者</h3>
      <p className="text-xs text-muted">
        {canvas
          ? '只共享定义。协作者须另获数据集授权，结果按其本人的权限计算。'
          : '仅共享定义。可编辑的协作者可以重命名数据集。'}
      </p>
      <ProSelect
        label="授权对象"
        value={type}
        options={[
          { value: 'employee', label: '员工' },
          { value: 'department', label: '部门' },
        ]}
        onChange={(v) => {
          setType(v === 'employee' ? 'employee' : 'department')
        }}
      />
      {type === 'employee' && (
        <Input
          aria-label="搜索员工"
          placeholder="搜索姓名或工号"
          value={keyword}
          onChange={(e) => {
            setKeyword(e.target.value)
          }}
        />
      )}
      <ProSelect
        aria-label="添加协作者"
        placeholder="选择协作者"
        value=""
        options={options.filter((o) => !items.some((i) => i.grantee_type === type && i.grantee_id === o.value))}
        onChange={(id) => {
          if (id)
            change([
              ...items,
              {
                grantee_type: type,
                grantee_id: id,
                display_name: options.find((o) => o.value === id)?.label,
                access_level: 'read',
              },
            ])
        }}
      />
      {items.map((g, i) => (
        <div key={g.grantee_type + g.grantee_id} className="flex flex-wrap items-center gap-2">
          <span className="flex-1 break-all">
            {g.grantee_type === 'employee' ? '员工' : '部门'} · {g.display_name}
          </span>
          <ProSelect
            aria-label="协作权限"
            value={g.access_level}
            options={[
              { value: 'read', label: '只读' },
              { value: 'edit', label: '可编辑' },
            ]}
            onChange={(v) => {
              change(items.map((x, j) => (i === j ? { ...x, access_level: v === 'edit' ? 'edit' : 'read' } : x)))
            }}
          />
          <Button
            size="sm"
            variant="ghost"
            onPress={() => {
              change(items.filter((_, j) => i !== j))
            }}
          >
            移除
          </Button>
        </div>
      ))}
    </section>
  )
}

function ReferencingCanvasesModal({
  tenant,
  dataset,
  canAnalyze,
  onAnalyzeInCanvas,
  onOpenCanvas,
  close,
}: {
  tenant: string
  dataset: DatasetItem
  canAnalyze: boolean
  onAnalyzeInCanvas?: (datasetId: string) => void
  onOpenCanvas?: (canvasId: string) => void
  close: () => void
}) {
  const canvasesQuery = useListAnalysisCanvases(undefined, {
    query: {
      queryKey: withTenantQueryKey(getListAnalysisCanvasesQueryKey(), tenant),
    },
  })
  const referencing = useMemo(() => {
    if (canvasesQuery.data?.status !== 200) return []
    return canvasesQuery.data.data.items.filter((canvas) =>
      canvas.definition.nodes.some((node) => node.type === 'dataset' && node.config.dataset_id === dataset.id),
    )
  }, [canvasesQuery.data, dataset.id])

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open) close()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[600px] flex-col overflow-hidden rounded-lg">
          <Modal.Header className="shrink-0">
            <Modal.Heading>{dataset.name} · 引用画布</Modal.Heading>
          </Modal.Header>
          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto overscroll-contain text-sm">
            <p className="text-xs text-muted">仅列出您当前获授权可查看且引用了该数据集的分析画布与配方。</p>
            {canvasesQuery.isLoading ? (
              <p role="status" className="py-4 text-center text-xs text-muted">
                正在查询引用画布…
              </p>
            ) : canvasesQuery.isError ? (
              <p role="alert" className="text-xs text-danger">
                无法加载引用画布列表，请稍后重试。
              </p>
            ) : referencing.length === 0 ? (
              <div className="flex flex-col items-center gap-2 py-6 text-center">
                <p className="text-sm font-medium text-foreground">暂无引用该数据集的可见画布</p>
                {canAnalyze && onAnalyzeInCanvas && (
                  <Button
                    size="sm"
                    variant="primary"
                    onPress={() => {
                      close()
                      onAnalyzeInCanvas(dataset.id)
                    }}
                  >
                    <GitBranch size={14} aria-hidden />
                    基于此数据集新建画布
                  </Button>
                )}
              </div>
            ) : (
              <ul className="grid gap-1.5" aria-label="引用该数据集的画布列表">
                {referencing.map((canvas) => (
                  <li
                    key={canvas.id}
                    className="flex items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary/40 px-3 py-2"
                  >
                    <div className="flex min-w-0 flex-col gap-0.5">
                      <div className="flex items-center gap-1.5">
                        <span className="truncate font-medium text-foreground">{canvas.name}</span>
                        {canvas.is_recipe && (
                          <Chip size="sm" variant="soft" color="accent">
                            配方
                          </Chip>
                        )}
                      </div>
                      <span className="text-xs text-muted tabular-nums">
                        版本 {formatNumber(canvas.version)} · {formatNumber(canvas.definition.nodes.length)} 个节点
                      </span>
                    </div>
                    {onOpenCanvas && (
                      <Button
                        size="sm"
                        variant="outline"
                        onPress={() => {
                          close()
                          onOpenCanvas(canvas.id)
                        }}
                      >
                        <ExternalLink size={13} aria-hidden />
                        打开画布
                      </Button>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </Modal.Body>
          <Modal.Footer className="shrink-0">
            <Button variant="ghost" onPress={close}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

function Editor({
  dialog,
  projects,
  close,
  done,
}: {
  dialog: Exclude<
    Dialog,
    | { mode: '引用画布' }
    | { mode: '保存文件' }
    | { mode: '手工建表' }
    | { mode: '独立资产治理' }
    | { mode: '批次管理' }
    | { mode: '五级授权' }
    | { mode: '血缘与影响' }
  >
  projects: readonly AnalysisProjectItem[]
  close: () => void
  done: () => void
}) {
  const mode = dialog.mode
  const item = dialog.mode === '新建' ? undefined : dialog.item
  const initialSourceId = dialog.mode === '新建' ? dialog.initialSourceId : undefined
  const permissions = useStore(sessionManager.store, (s) => s.session?.permissions)
  const [draft, setDraft] = useState<DatasetSave>(() => {
    if (item?.management)
      return { ...item.management, project_id: item.management.project_id ?? item.project_id ?? null }
    if (initialSourceId) {
      return {
        name: '',
        project_id: null,
        definition: { kind: 'external', external: { ...blank, source_id: initialSourceId } },
      }
    }
    return { name: item?.name ?? '', project_id: item?.project_id ?? null, definition: { kind: 'employees' } }
  })
  const projectOptions = useMemo(() => {
    const opts = [{ value: STANDALONE_PROJECT, label: '独立分析（不归属项目）' }]
    for (const p of projects) {
      if (p.status === 'active' && p.can_edit) {
        opts.push({ value: p.id, label: p.name })
      } else if (draft.project_id && p.id === draft.project_id) {
        opts.push({ value: p.id, label: p.status === 'archived' ? `${p.name}（已归档）` : p.name })
      }
    }
    return opts
  }, [projects, draft.project_id])
  const edit = mode === '新建' || mode === '编辑'
  const mutation = useMutation({
    mutationFn: async () => {
      if (mode === '删除' && item) await deleteAnalysisDataset(item.id, { version: item.version })
      else if (mode === '重命名' && item)
        await renameAnalysisDataset(item.id, { version: item.version, name: draft.name })
      else await saveAnalysisDataset(draft)
    },
    onSuccess: done,
  })
  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !mutation.isPending) close()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[600px] flex-col overflow-hidden rounded-lg">
          <Modal.Header className="shrink-0">
            <Modal.Heading>{mode === '查看结构' ? (item?.name ?? '') + ' · 字段结构' : mode + '数据集'}</Modal.Heading>
          </Modal.Header>
          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain text-sm">
            {mode === '删除' ? (
              <p>删除「{item?.name}」及其协作者授权？此操作无法撤销。</p>
            ) : mode === '查看结构' ? (
              Object.entries(item?.columns ?? {}).map(([key, kind]) => (
                <div key={key} className="flex justify-between gap-2 border-b border-separator pb-2">
                  <span className="font-mono break-all">{key}</span>
                  <span className="shrink-0 text-muted">{kind === 'dimension' ? '维度' : '度量'}</span>
                </div>
              ))
            ) : (
              <label className="grid gap-1">
                数据集名称
                <Input
                  maxLength={80}
                  value={draft.name}
                  onChange={(e) => {
                    setDraft({ ...draft, name: e.target.value })
                  }}
                />
              </label>
            )}
            {edit && (
              <>
                {projectOptions.length > 1 && (
                  <ProSelect
                    label="所属项目"
                    description="可选。归属项目后遵循项目成员角色与归档状态约束。"
                    value={draft.project_id ?? STANDALONE_PROJECT}
                    options={projectOptions}
                    onChange={(v) => {
                      setDraft({ ...draft, project_id: v === STANDALONE_PROJECT ? null : v })
                    }}
                  />
                )}
                <ProSelect
                  label="来源"
                  value={draft.definition.kind}
                  options={Object.entries(labels)
                    .filter(
                      ([key]) =>
                        key !== 'file' &&
                        key !== 'derived' &&
                        (key !== 'external' || hasPermission(permissions, DATA_SOURCE_PERMISSIONS.manage)),
                    )
                    .map(([value, label]) => ({ value, label }))}
                  onChange={(v) => {
                    setDraft({
                      ...draft,
                      definition: { kind: v as DatasetItem['kind'], external: v === 'external' ? blank : null },
                    })
                  }}
                />
                {draft.definition.external && (
                  <Binding
                    value={draft.definition.external}
                    onChange={(external) => {
                      const columns = Object.fromEntries(
                        Object.entries(external.columns).filter(
                          ([name]) => ![external.department_id_column, external.employee_no_column].includes(name),
                        ),
                      )
                      setDraft({ ...draft, definition: { kind: 'external', external: { ...external, columns } } })
                    }}
                  />
                )}
                <Grants
                  items={draft.grants ?? []}
                  change={(grants) => {
                    setDraft({ ...draft, grants })
                  }}
                />
              </>
            )}
            {mutation.isError && (
              <p role="alert" className="text-danger">
                {mutation.error instanceof ApiError ? mutation.error.message : '操作失败，请刷新后重试'}
              </p>
            )}
          </Modal.Body>
          <Modal.Footer className="shrink-0">
            <Button variant="ghost" isDisabled={mutation.isPending} onPress={close}>
              {mode === '查看结构' ? '关闭' : '取消'}
            </Button>
            {mode !== '查看结构' && (
              <Button
                variant={mode === '删除' ? 'danger' : 'primary'}
                isDisabled={!draft.name.trim() || mutation.isPending}
                onPress={() => {
                  mutation.mutate()
                }}
              >
                {mode === '删除' ? '确认删除' : '保存'}
              </Button>
            )}
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

interface DatasetsPageProps {
  initialSourceId?: string
  onConsumeInitialSource?: () => void
  onAnalyzeInCanvas?: (datasetId: string) => void
  onOpenCanvas?: (canvasId: string) => void
}

type PrivacyFilter = 'all' | 'personal' | 'non_personal'

export function DatasetsPage({
  initialSourceId,
  onConsumeInitialSource,
  onAnalyzeInCanvas,
  onOpenCanvas,
}: DatasetsPageProps) {
  const tenant = useStore(sessionManager.store, (s) => s.session?.tenant?.tenant_id ?? null)
  return tenant ? (
    <TenantDatasets
      key={tenant}
      tenant={tenant}
      initialSourceId={initialSourceId}
      onConsumeInitialSource={onConsumeInitialSource}
      onAnalyzeInCanvas={onAnalyzeInCanvas}
      onOpenCanvas={onOpenCanvas}
    />
  ) : null
}

function TenantDatasets({
  tenant,
  initialSourceId,
  onConsumeInitialSource,
  onAnalyzeInCanvas,
  onOpenCanvas,
}: {
  tenant: string
  initialSourceId?: string
  onConsumeInitialSource?: () => void
  onAnalyzeInCanvas?: (datasetId: string) => void
  onOpenCanvas?: (canvasId: string) => void
}) {
  const permissions = useStore(sessionManager.store, (s) => s.session?.permissions)
  const isTenantAdmin = useStore(sessionManager.store, (s) => Boolean(s.session?.is_tenant_admin))
  const canReadCanvas = hasPermission(permissions, 'analysis:canvas:read')
  const canManageCanvas = hasPermission(permissions, 'analysis:canvas:manage')
  const canExecuteCanvas = hasPermission(permissions, 'analysis:canvas:execute')
  const canManageDatasets = hasPermission(permissions, 'analysis:dataset:manage')
  const canManageDataSource = hasPermission(permissions, DATA_SOURCE_PERMISSIONS.manage)
  const canOpenStandaloneGovernance = isTenantAdmin && (canManageDatasets || canManageCanvas)
  const [refreshFeedback, setRefreshFeedback] = useState<{ tone: 'success' | 'danger'; text: string } | null>(null)
  const [refreshingId, setRefreshingId] = useState<string | null>(null)
  const [projectScopeFilter, setProjectScopeFilter] = useState<string>(STANDALONE_PROJECT)
  const listParams = useMemo(() => {
    const next: { manage_view?: boolean; project_id?: string } = {}
    if (canManageDatasets) next.manage_view = true
    if (projectScopeFilter !== STANDALONE_PROJECT) next.project_id = projectScopeFilter
    return Object.keys(next).length > 0 ? next : undefined
  }, [canManageDatasets, projectScopeFilter])
  const query = useListAnalysisDatasets(listParams, {
    query: { queryKey: withTenantQueryKey(getListAnalysisDatasetsQueryKey(listParams), tenant) },
  })
  const projectsQuery = useListAnalysisProjects({
    query: {
      queryKey: withTenantQueryKey(getListAnalysisProjectsQueryKey(), tenant),
      enabled: canReadCanvas,
      retry: false,
    },
  })
  const projects = useMemo(
    () => (projectsQuery.data?.status === 200 ? projectsQuery.data.data.items : []),
    [projectsQuery.data],
  )
  const projectNameById = useMemo(() => {
    const map = new Map<string, string>()
    for (const p of projects) map.set(p.id, p.name)
    return map
  }, [projects])
  const [dialog, show] = useState<Dialog | null>(null)
  const [dismissedSourceId, setDismissedSourceId] = useState<string | null>(null)
  const [searchInput, setSearchInput] = useState('')
  const [searchQuery, setSearchQuery] = useState('')
  const [privacyFilter, setPrivacyFilter] = useState<PrivacyFilter>('all')
  const composingRef = useRef(false)
  const data = query.data?.status === 200 ? query.data.data : null
  const activeDialog: Dialog | null =
    dialog ??
    (initialSourceId && dismissedSourceId !== initialSourceId && data?.can_manage && canManageDataSource
      ? { mode: '新建', initialSourceId }
      : null)
  const closeDialog = () => {
    show(null)
    if (initialSourceId && dismissedSourceId !== initialSourceId) {
      setDismissedSourceId(initialSourceId)
      onConsumeInitialSource?.()
    }
  }

  const filteredItems = useMemo(() => {
    const items = data?.items ?? []
    const needle = searchQuery.trim().toLowerCase()
    return items.filter((item) => {
      if (privacyFilter === 'personal' && !item.person_related) return false
      if (privacyFilter === 'non_personal' && item.person_related) return false
      if (!needle) return true
      return item.name.toLowerCase().includes(needle) || labels[item.kind].toLowerCase().includes(needle)
    })
  }, [data?.items, privacyFilter, searchQuery])

  const hasFilters = Boolean(searchQuery.trim()) || privacyFilter !== 'all'

  const handleQuickRefreshDerived = async (item: DatasetItem) => {
    if (refreshingId) return
    setRefreshingId(item.id)
    setRefreshFeedback(null)
    try {
      const res = await refreshAnalysisDerivedDataset(item.id, { expected_version: item.version })
      if (res.status !== 200) throw new Error('刷新快照失败')
      setRefreshFeedback({
        tone: 'success',
        text: `已刷新「${item.name}」快照至 v${formatNumber(res.data.snapshot_version)}（共 ${formatNumber(res.data.row_count)} 行）`,
      })
      void query.refetch()
    } catch (error) {
      setRefreshFeedback({
        tone: 'danger',
        text: error instanceof ApiError ? error.message : '刷新派生数据集快照失败，请稍后重试。',
      })
    } finally {
      setRefreshingId(null)
    }
  }

  return (
    <div className="flex flex-col gap-3">
      {refreshFeedback && (
        <Alert status={refreshFeedback.tone} role={refreshFeedback.tone === 'danger' ? 'alert' : 'status'}>
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Description>{refreshFeedback.text}</Alert.Description>
          </Alert.Content>
        </Alert>
      )}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-separator bg-surface px-3 py-2">
        <Tabs
          aria-label="数据集隐私口径筛选"
          selectedKey={privacyFilter}
          onSelectionChange={(key) => {
            setPrivacyFilter(String(key) as PrivacyFilter)
          }}
        >
          <Tabs.ListContainer>
            <Tabs.List aria-label="隐私口径" className="w-fit">
              <Tabs.Tab id="all" className="text-xs whitespace-nowrap">
                全部
                <Tabs.Indicator />
              </Tabs.Tab>
              <Tabs.Tab id="personal" className="text-xs whitespace-nowrap">
                涉人保护
                <Tabs.Indicator />
              </Tabs.Tab>
              <Tabs.Tab id="non_personal" className="text-xs whitespace-nowrap">
                非涉人
                <Tabs.Indicator />
              </Tabs.Tab>
            </Tabs.List>
          </Tabs.ListContainer>
        </Tabs>

        <div className="flex flex-wrap items-center gap-2">
          {projects.length > 0 && (
            <div className="w-full min-w-[180px] sm:w-52">
              <ProSelect
                size="sm"
                aria-label="按分析项目查看授权数据集"
                value={projectScopeFilter}
                options={[
                  {
                    value: STANDALONE_PROJECT,
                    label: canManageDatasets ? '全部范围（管理视图）' : '独立分析 / 全局授权',
                  },
                  ...projects.map((p) => ({ value: p.id, label: `项目：${p.name}` })),
                ]}
                onChange={setProjectScopeFilter}
              />
            </div>
          )}
          <InputGroup className="h-8 w-full min-w-[200px] sm:w-64">
            <InputGroup.Prefix className="border-e-0 pe-1 text-muted">
              <Search size={14} aria-hidden />
            </InputGroup.Prefix>
            <InputGroup.Input
              aria-label="搜索数据集"
              placeholder="搜索名称或来源…"
              className="min-w-0 flex-1 text-xs"
              value={searchInput}
              onCompositionStart={() => {
                composingRef.current = true
              }}
              onCompositionEnd={(e) => {
                composingRef.current = false
                setSearchInput(e.currentTarget.value)
                setSearchQuery(e.currentTarget.value)
              }}
              onChange={(e) => {
                setSearchInput(e.target.value)
                if (!composingRef.current) {
                  setSearchQuery(e.target.value)
                }
              }}
            />
            {searchInput && (
              <InputGroup.Suffix className="border-s-0 ps-0">
                <Button
                  isIconOnly
                  size="sm"
                  variant="ghost"
                  className="size-6 min-w-6"
                  aria-label="清空搜索"
                  onPress={() => {
                    setSearchInput('')
                    setSearchQuery('')
                  }}
                >
                  <X size={12} aria-hidden />
                </Button>
              </InputGroup.Suffix>
            )}
          </InputGroup>
        </div>
      </div>

      <ProTable<DatasetItem>
        title="数据集"
        ariaLabel="数据集列表"
        description="查看可用字段、隐私口径与协作者。实际数据范围以执行时的权限为准。"
        data={filteredItems}
        getRowId={(row) => row.id}
        isLoading={query.isLoading}
        isFetching={query.isFetching}
        errorMessage={query.isError ? '数据集加载失败' : null}
        emptyState={
          hasFilters ? (
            <div className="flex flex-col items-center gap-2 py-8 text-center">
              <p className="text-sm font-medium text-foreground">没有匹配的数据集</p>
              <p className="text-xs text-muted">请调整隐私口径筛选或清空搜索关键词。</p>
              <Button
                size="sm"
                variant="outline"
                onPress={() => {
                  setSearchInput('')
                  setSearchQuery('')
                  setPrivacyFilter('all')
                }}
              >
                重置筛选
              </Button>
            </div>
          ) : undefined
        }
        onRefresh={() => void query.refetch()}
        primaryActions={
          (data?.can_manage || canOpenStandaloneGovernance) && (
            <div className="flex flex-wrap items-center gap-2">
              {canOpenStandaloneGovernance && (
                <Button
                  variant="outline"
                  data-testid="open-standalone-governance-btn"
                  onPress={() => {
                    show({ mode: '独立资产治理' })
                  }}
                >
                  <Shield size={16} aria-hidden />
                  独立资产治理
                </Button>
              )}
              {data?.can_manage && (
                <>
                  <Button
                    variant="outline"
                    onPress={() => {
                      show({ mode: '手工建表' })
                    }}
                  >
                    <Table2 size={16} aria-hidden />
                    手工建表 / 粘贴
                  </Button>
                  <Button
                    variant="outline"
                    onPress={() => {
                      show({ mode: '保存文件' })
                    }}
                  >
                    <FileSpreadsheet size={16} aria-hidden />
                    保存文件数据集
                  </Button>
                  <Button
                    onPress={() => {
                      show({ mode: '新建' })
                    }}
                  >
                    <Plus size={16} aria-hidden />
                    新建数据集
                  </Button>
                </>
              )}
            </div>
          )
        }
        columns={[
          { id: 'name', header: '数据集名称', isRowHeader: true, cell: (r) => r.name },
          {
            id: 'source',
            header: '来源',
            cell: (r) => (
              <div className="flex flex-wrap items-center gap-1.5">
                <span>{labels[r.kind]}</span>
                {r.kind === 'file' && r.input_version != null && (
                  <Chip size="sm" variant="soft" color="accent" className="tabular-nums">
                    v{formatNumber(r.input_version)} · {formatNumber(r.batch_count ?? 0)} 批
                  </Chip>
                )}
                {r.kind === 'derived' && (
                  <Chip size="sm" variant="soft" color="success" className="tabular-nums">
                    v{formatNumber(r.version)}
                    {r.total_rows != null ? ` · ${formatNumber(r.total_rows)} 行` : ''}
                  </Chip>
                )}
                {r.kind === 'external' && r.has_department_mapping === false && (
                  <Chip size="sm" variant="soft">
                    无部门列
                  </Chip>
                )}
                {r.project_id && (
                  <Chip size="sm" variant="soft" color="accent">
                    项目：{projectNameById.get(r.project_id) ?? r.project_id.slice(0, 8)}
                  </Chip>
                )}
                {r.scope_migration_status === 'pending_manual_review' && (
                  <Chip size="sm" variant="soft" color="danger">
                    待人工核对
                  </Chip>
                )}
              </div>
            ),
          },
          {
            id: 'privacy',
            header: '隐私口径',
            cell: (r) =>
              r.person_related ? (
                <Chip size="sm" variant="soft" color="warning">
                  <ShieldAlert className="me-1 inline size-3" aria-hidden="true" />
                  涉人保护
                </Chip>
              ) : (
                <Chip size="sm" variant="soft" color="default">
                  非涉人
                </Chip>
              ),
          },
          { id: 'columns', header: '字段数', cell: (r) => formatNumber(Object.keys(r.columns).length) },
          {
            id: 'grants',
            header: '协作者',
            cell: (r) => (r.management ? formatNumber(r.management.grants?.length ?? 0) : '—'),
          },
          {
            id: 'actions',
            fixed: 'right',
            header: '操作',
            cell: (item) => (
              <div className="flex flex-nowrap whitespace-nowrap">
                {canManageCanvas && onAnalyzeInCanvas && (
                  <Button
                    size="sm"
                    variant="ghost"
                    onPress={() => {
                      onAnalyzeInCanvas(item.id)
                    }}
                  >
                    <GitBranch size={14} aria-hidden />
                    在画布中分析
                  </Button>
                )}
                {canReadCanvas && (
                  <Button
                    size="sm"
                    variant="ghost"
                    onPress={() => {
                      show({ mode: '引用画布', item })
                    }}
                  >
                    引用画布
                  </Button>
                )}
                {item.kind === 'file' && (
                  <Button
                    size="sm"
                    variant="ghost"
                    onPress={() => {
                      show({ mode: '批次管理', item })
                    }}
                  >
                    <Layers size={14} aria-hidden />
                    批次
                  </Button>
                )}
                {item.kind === 'derived' && (
                  <>
                    <Button
                      size="sm"
                      variant="ghost"
                      onPress={() => {
                        show({ mode: '血缘与影响', item })
                      }}
                    >
                      <Network size={14} aria-hidden />
                      查看血缘
                    </Button>
                    {canReadCanvas && canExecuteCanvas && item.can_edit && (
                      <Button
                        size="sm"
                        variant="ghost"
                        isDisabled={refreshingId === item.id}
                        onPress={() => {
                          void handleQuickRefreshDerived(item)
                        }}
                      >
                        <RefreshCw size={14} className={refreshingId === item.id ? 'animate-spin' : ''} aria-hidden />
                        刷新快照
                      </Button>
                    )}
                  </>
                )}
                {item.kind !== 'derived' && (
                  <Button
                    size="sm"
                    variant="ghost"
                    onPress={() => {
                      show({ mode: '血缘与影响', item })
                    }}
                  >
                    <Network size={14} aria-hidden />
                    血缘
                  </Button>
                )}
                {Boolean(item.can_manage_policies) && (item.kind !== 'external' || canManageDataSource) && (
                  <Button
                    size="sm"
                    variant="ghost"
                    onPress={() => {
                      show({ mode: '五级授权', item })
                    }}
                  >
                    <Shield size={14} aria-hidden />
                    五级授权
                  </Button>
                )}
                <Button
                  size="sm"
                  variant="ghost"
                  onPress={() => {
                    show({ mode: '查看结构', item })
                  }}
                >
                  结构
                </Button>
                {item.can_edit && (
                  <Button
                    variant="ghost"
                    size="sm"
                    onPress={() => {
                      show({ mode: item.management ? '编辑' : '重命名', item })
                    }}
                  >
                    {item.management ? '编辑' : '重命名'}
                  </Button>
                )}
                {Boolean(item.can_delete) && (
                  <Button
                    size="sm"
                    variant="ghost"
                    className="text-danger"
                    onPress={() => {
                      show({ mode: '删除', item })
                    }}
                  >
                    删除
                  </Button>
                )}
              </div>
            ),
          },
        ]}
      />
      {activeDialog &&
        (activeDialog.mode === '引用画布' ? (
          <ReferencingCanvasesModal
            tenant={tenant}
            dataset={activeDialog.item}
            canAnalyze={canManageCanvas}
            onAnalyzeInCanvas={onAnalyzeInCanvas}
            onOpenCanvas={onOpenCanvas}
            close={closeDialog}
          />
        ) : activeDialog.mode === '保存文件' ? (
          <CreateFileDatasetModal
            projects={projects}
            close={closeDialog}
            done={() => {
              closeDialog()
              void query.refetch()
            }}
          />
        ) : activeDialog.mode === '手工建表' ? (
          <ManualTableBuilderModal
            key={tenant}
            open
            scopeKey={tenant}
            allowTemp={false}
            allowPersistent={Boolean(data?.can_manage)}
            defaultDestination="persistent"
            projects={projects}
            onClose={closeDialog}
            onCreatedDataset={() => {
              closeDialog()
              void query.refetch()
            }}
          />
        ) : activeDialog.mode === '独立资产治理' ? (
          <StandaloneAssetGovernanceModal
            isOpen
            tenant={tenant}
            canManageDatasets={canManageDatasets}
            canManageCanvases={canManageCanvas}
            initialTab={canManageDatasets ? 'datasets' : 'assets'}
            onClose={closeDialog}
            onTransferred={(msg) => {
              setRefreshFeedback({ tone: 'success', text: msg })
              void query.refetch()
            }}
          />
        ) : activeDialog.mode === '批次管理' ? (
          <FileBatchesModal
            tenant={tenant}
            dataset={activeDialog.item}
            canManage={activeDialog.item.can_edit}
            close={closeDialog}
            onChanged={() => {
              void query.refetch()
            }}
          />
        ) : activeDialog.mode === '五级授权' ? (
          <DatasetPoliciesModal
            tenant={tenant}
            dataset={activeDialog.item}
            projects={projects}
            close={closeDialog}
            onSaved={() => {
              closeDialog()
              void query.refetch()
            }}
          />
        ) : activeDialog.mode === '血缘与影响' ? (
          <LineageDrawer
            isOpen
            dataset={activeDialog.item}
            canRefresh={
              activeDialog.item.kind === 'derived' && canReadCanvas && canExecuteCanvas && activeDialog.item.can_edit
            }
            onOpenCanvas={onOpenCanvas}
            onRefreshed={() => {
              void query.refetch()
            }}
            onClose={closeDialog}
          />
        ) : (
          <Editor
            key={activeDialog.mode === '新建' ? `new:${activeDialog.initialSourceId ?? ''}` : activeDialog.item.id}
            dialog={activeDialog}
            projects={projects}
            close={closeDialog}
            done={() => {
              closeDialog()
              void query.refetch()
            }}
          />
        ))}
    </div>
  )
}
