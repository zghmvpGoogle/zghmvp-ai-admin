import { Button, Card, Chip, Dropdown, InputGroup, Label, Skeleton, Tabs } from '@heroui/react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle,
  Copy,
  Database,
  Ellipsis,
  GitBranch,
  LayoutGrid,
  List,
  Lock,
  Play,
  Plus,
  Search,
  Shield,
  Sparkles,
  TableProperties,
  Trash2,
  Users,
  X,
} from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'
import type { CanvasItem, DatasetItem } from '@/api/generated/model'
import {
  deleteAnalysisCanvas,
  discardAnalysisDraft,
  getGetAnalysisDraftQueryKey,
  getListAnalysisCanvasesQueryKey,
  getListAnalysisDatasetsQueryKey,
  grantAnalysisCanvas,
  saveAnalysisCanvas,
  useGetAnalysisDraft,
  useListAnalysisCanvases,
  useListAnalysisDatasets,
} from '@/api/generated/react-query/analysis/analysis'
import { hasPermission } from '@/components/common/Can'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable } from '@/components/common/ProTable'
import { ApiError } from '@/lib/api-client'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import { CanvasThumbnail } from './CanvasThumbnail'
import { Dialog } from './Dialogs'
import { ShareDialog } from './Library'
import { savedPythonPending } from './model'

type ScopeFilter = 'all' | 'mine' | 'shared' | 'recipes'
type SortOrder = 'updated_desc' | 'name_asc'
type ViewMode = 'grid' | 'table'

type HubModal =
  | { type: 'delete'; item: CanvasItem }
  | { type: 'share'; item: CanvasItem }
  | { type: 'discard_draft'; revision: string }

export interface CanvasHubPageProps {
  onOpenCanvas?: (id: string, autoRun?: boolean) => void
  onNewCanvas?: () => void
  onGoToDatasets?: () => void
  onGoToDataSources?: () => void
}

interface CanvasSummaryMeta {
  item: CanvasItem
  nodeCount: number
  datasetNames: string[]
  hasPerson: boolean
  hasPython: boolean
  pythonPending: boolean
}

function summarizeCanvas(item: CanvasItem, datasetById: ReadonlyMap<string, DatasetItem>): CanvasSummaryMeta {
  const nodes = item.definition.nodes
  const datasetNames: string[] = []
  const seenDatasets = new Set<string>()
  let hasPerson = false
  let hasPython = false

  for (const node of nodes) {
    if (node.type === 'python') hasPython = true
    if (node.type === 'dataset' && node.config.dataset_id) {
      const ds = datasetById.get(node.config.dataset_id)
      if (ds) {
        if (ds.person_related) hasPerson = true
        if (!seenDatasets.has(ds.id)) {
          seenDatasets.add(ds.id)
          datasetNames.push(ds.name)
        }
      }
    } else if (node.type === 'excel' && !seenDatasets.has('__local_excel__')) {
      seenDatasets.add('__local_excel__')
      datasetNames.push('本地表格')
    }
  }

  return {
    item,
    nodeCount: nodes.length,
    datasetNames,
    hasPerson,
    hasPython,
    pythonPending: savedPythonPending(item),
  }
}

export function CanvasHubPage({ onOpenCanvas, onNewCanvas, onGoToDatasets, onGoToDataSources }: CanvasHubPageProps) {
  const session = useStore(sessionManager.store, (s) => s.session)
  const tenant = session?.tenant?.tenant_id ?? null
  const queryClient = useQueryClient()

  const can = (code: string) => hasPermission(session?.permissions, code)
  const canRead = can('analysis:canvas:read')
  const manage = can('analysis:canvas:manage')
  const execute = can('analysis:canvas:execute')
  const author = can('analysis:python:author')
  const canReadDatasets = can('analysis:dataset:read')
  const canReadDataSources = can('data_source:read')

  const [scope, setScope] = useState<ScopeFilter>('all')
  const [sortOrder, setSortOrder] = useState<SortOrder>('updated_desc')
  const [viewMode, setViewMode] = useState<ViewMode>('grid')
  const [query, setQuery] = useState('')
  const [composing, setComposing] = useState(false)
  const [modal, setModal] = useState<HubModal | null>(null)
  const [feedback, setFeedback] = useState('')

  const canvasesQueryKey = withTenantQueryKey(getListAnalysisCanvasesQueryKey(), tenant)
  const draftQueryKey = withTenantQueryKey(getGetAnalysisDraftQueryKey(), tenant)

  const canvasesQuery = useListAnalysisCanvases(undefined, {
    query: {
      queryKey: canvasesQueryKey,
      enabled: Boolean(tenant && canRead),
      refetchOnMount: 'always',
    },
  })

  const datasetsQuery = useListAnalysisDatasets(undefined, {
    query: {
      queryKey: withTenantQueryKey(getListAnalysisDatasetsQueryKey(), tenant),
      enabled: Boolean(tenant && canReadDatasets),
      refetchOnMount: 'always',
    },
  })

  const draftQuery = useGetAnalysisDraft(undefined, {
    query: {
      queryKey: draftQueryKey,
      enabled: Boolean(tenant && manage),
      refetchOnMount: 'always',
    },
  })

  const items = useMemo(
    () => (canvasesQuery.data?.status === 200 ? canvasesQuery.data.data.items : []),
    [canvasesQuery.data],
  )

  const datasets = useMemo(
    () => (datasetsQuery.data?.status === 200 ? datasetsQuery.data.data.items : []),
    [datasetsQuery.data],
  )

  const datasetById = useMemo(() => new Map(datasets.map((d) => [d.id, d])), [datasets])

  const summaries = useMemo(() => items.map((item) => summarizeCanvas(item, datasetById)), [items, datasetById])

  const stats = useMemo(() => {
    let mine = 0
    let shared = 0
    let recipes = 0
    let pendingPython = 0
    for (const meta of summaries) {
      if (meta.item.is_owner) mine += 1
      else shared += 1
      if (meta.item.is_recipe) recipes += 1
      if (meta.pythonPending) pendingPython += 1
    }
    return { total: summaries.length, mine, shared, recipes, pendingPython }
  }, [summaries])

  const keyword = composing ? '' : query.trim().toLowerCase()

  const filtered = useMemo(() => {
    const list = summaries.filter((meta) => {
      if (scope === 'mine' && !meta.item.is_owner) return false
      if (scope === 'shared' && meta.item.is_owner) return false
      if (scope === 'recipes' && !meta.item.is_recipe) return false
      if (!keyword) return true
      return (
        meta.item.name.toLowerCase().includes(keyword) ||
        meta.datasetNames.some((name) => name.toLowerCase().includes(keyword))
      )
    })
    return [...list].sort((a, b) => {
      if (sortOrder === 'name_asc') {
        return a.item.name.localeCompare(b.item.name, 'zh-CN')
      }
      return new Date(b.item.updated_at).getTime() - new Date(a.item.updated_at).getTime()
    })
  }, [summaries, scope, keyword, sortOrder])

  const unsavedDraft = useMemo(() => {
    if (draftQuery.data?.status !== 200) return null
    const payload = draftQuery.data.data
    if (payload.unavailable && payload.revision) {
      return {
        nodeCount: 0,
        revision: payload.revision,
        unavailable: true,
      }
    }
    const nodeCount = payload.draft?.definition.nodes.length ?? 0
    if (!payload.draft || nodeCount === 0) return null
    return {
      nodeCount,
      revision: payload.revision,
      unavailable: false,
    }
  }, [draftQuery.data])

  const action = useMutation({
    mutationFn: async (task: () => Promise<void>) => {
      await task()
    },
  })

  const closeModal = () => {
    setModal(null)
    action.reset()
  }

  const openCanvas = (id: string, autoRun = false) => {
    onOpenCanvas?.(id, autoRun)
  }

  const openNewCanvas = () => {
    onNewCanvas?.()
  }

  const duplicateCanvas = (meta: CanvasSummaryMeta) => {
    if (!manage || (meta.hasPython && !author)) return
    setFeedback('')
    action.mutate(async () => {
      const nextName = `${meta.item.name.slice(0, 74)}（副本）`
      const response = await saveAnalysisCanvas({
        name: nextName,
        is_recipe: meta.item.is_recipe,
        parameters: meta.item.parameters,
        definition: meta.item.definition,
      })
      if (response.status !== 200) throw new Error('复制画布失败')
      await queryClient.invalidateQueries({ queryKey: canvasesQueryKey })
      setFeedback(`已创建副本「${nextName}」`)
    })
  }

  const errorMessage =
    action.error instanceof ApiError
      ? action.error.message
      : action.error instanceof Error
        ? action.error.message
        : undefined

  return (
    <div className="flex min-w-0 flex-col gap-3">
      {/* 顶部 4 列统计条 */}
      <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
        <Card className="rounded-lg border border-separator bg-surface p-3.5 shadow-none">
          <p className="text-xs text-muted">全部画布与配方</p>
          <p className="mt-1 text-2xl font-semibold text-foreground tabular-nums">{formatNumber(stats.total)}</p>
        </Card>
        <Card className="rounded-lg border border-separator bg-surface p-3.5 shadow-none">
          <p className="text-xs text-muted">我创建的</p>
          <p className="mt-1 text-2xl font-semibold text-foreground tabular-nums">{formatNumber(stats.mine)}</p>
        </Card>
        <Card className="rounded-lg border border-separator bg-surface p-3.5 shadow-none">
          <p className="text-xs text-muted">共享给我</p>
          <p className="mt-1 text-2xl font-semibold text-foreground tabular-nums">{formatNumber(stats.shared)}</p>
        </Card>
        <Card className="rounded-lg border border-separator bg-surface p-3.5 shadow-none">
          <div className="flex items-center justify-between gap-2">
            <p className="text-xs text-muted">分析配方</p>
            {stats.pendingPython > 0 && (
              <Chip size="sm" variant="soft" color="warning">
                待确认 Python {formatNumber(stats.pendingPython)}
              </Chip>
            )}
          </div>
          <p className="mt-1 text-2xl font-semibold text-foreground tabular-nums">{formatNumber(stats.recipes)}</p>
        </Card>
      </div>

      {/* 未保存新建草稿恢复提示条 */}
      {unsavedDraft && (
        <div
          role="status"
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-accent-border bg-accent-soft px-3.5 py-2 text-xs text-accent-soft-foreground"
        >
          <div className="flex items-center gap-2">
            <Sparkles size={14} className="shrink-0" aria-hidden />
            <span>
              {unsavedDraft.unavailable
                ? '检测到一份已失效的新建画布个人草稿，丢弃后可重新开始。'
                : `您有一份未保存的新建画布草稿（包含 ${formatNumber(unsavedDraft.nodeCount)} 个节点）。`}
            </span>
          </div>
          <div className="flex items-center gap-1.5">
            {!unsavedDraft.unavailable && (
              <Button size="sm" variant="primary" onPress={openNewCanvas}>
                继续编辑
              </Button>
            )}
            <Button
              size="sm"
              variant="ghost"
              isDisabled={action.isPending || !unsavedDraft.revision}
              onPress={() => {
                if (unsavedDraft.revision) {
                  setModal({ type: 'discard_draft', revision: unsavedDraft.revision })
                }
              }}
            >
              丢弃草稿
            </Button>
          </div>
        </div>
      )}

      {feedback && (
        <div
          role="status"
          className="flex items-center justify-between gap-2 rounded-md border border-separator bg-surface px-3 py-2 text-xs text-foreground"
        >
          <span>{feedback}</span>
          <Button
            size="sm"
            variant="ghost"
            isIconOnly
            className="size-6 min-w-6"
            aria-label="关闭提示"
            onPress={() => {
              setFeedback('')
            }}
          >
            <X size={13} aria-hidden />
          </Button>
        </div>
      )}

      {errorMessage && !modal && (
        <div role="alert" className="rounded-md bg-danger-soft px-3 py-2 text-xs text-danger-soft-foreground">
          {errorMessage}
        </div>
      )}

      {/* 单行筛选与视图工具白卡 */}
      <Card className="rounded-lg border border-separator bg-surface p-3 shadow-none">
        <div className="flex flex-wrap items-center justify-between gap-2.5">
          <div className="flex flex-wrap items-center gap-2">
            <Tabs
              aria-label="筛选画布范围"
              selectedKey={scope}
              onSelectionChange={(key) => {
                setScope(String(key) as ScopeFilter)
              }}
            >
              <Tabs.ListContainer>
                <Tabs.List aria-label="画布分类">
                  <Tabs.Tab id="all" className="text-xs whitespace-nowrap">
                    全部
                    <Tabs.Indicator />
                  </Tabs.Tab>
                  <Tabs.Tab id="mine" className="text-xs whitespace-nowrap">
                    我创建的
                    <Tabs.Indicator />
                  </Tabs.Tab>
                  <Tabs.Tab id="shared" className="text-xs whitespace-nowrap">
                    共享给我
                    <Tabs.Indicator />
                  </Tabs.Tab>
                  <Tabs.Tab id="recipes" className="text-xs whitespace-nowrap">
                    分析配方
                    <Tabs.Indicator />
                  </Tabs.Tab>
                </Tabs.List>
              </Tabs.ListContainer>
            </Tabs>

            <InputGroup className="h-8 w-full min-w-[200px] sm:w-64">
              <InputGroup.Prefix className="border-e-0 pe-1 text-muted">
                <Search size={14} aria-hidden />
              </InputGroup.Prefix>
              <InputGroup.Input
                aria-label="搜索画布或数据集"
                placeholder="搜索画布、配方或数据集…"
                className="min-w-0 flex-1 text-xs"
                value={query}
                onCompositionStart={() => {
                  setComposing(true)
                }}
                onCompositionEnd={(e) => {
                  setComposing(false)
                  setQuery(e.currentTarget.value)
                }}
                onChange={(e) => {
                  setQuery(e.target.value)
                }}
              />
              {query && (
                <InputGroup.Suffix className="border-s-0 ps-0">
                  <Button
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    className="size-6 min-w-6"
                    aria-label="清空搜索"
                    onPress={() => {
                      setQuery('')
                    }}
                  >
                    <X size={12} aria-hidden />
                  </Button>
                </InputGroup.Suffix>
              )}
            </InputGroup>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <ProSelect
              aria-label="排序方式"
              className="w-32 shrink-0"
              fullWidth={false}
              searchable={false}
              value={sortOrder}
              options={[
                { value: 'updated_desc', label: '最近更新' },
                { value: 'name_asc', label: '名称排序' },
              ]}
              onChange={(val) => {
                if (val === 'updated_desc' || val === 'name_asc') setSortOrder(val)
              }}
            />

            <div className="flex items-center rounded-md border border-separator bg-surface-secondary/50 p-0.5">
              <Button
                size="sm"
                variant={viewMode === 'grid' ? 'secondary' : 'ghost'}
                isIconOnly
                className="size-7 min-w-7"
                aria-label="卡片视图"
                aria-pressed={viewMode === 'grid'}
                onPress={() => {
                  setViewMode('grid')
                }}
              >
                <LayoutGrid size={14} aria-hidden />
              </Button>
              <Button
                size="sm"
                variant={viewMode === 'table' ? 'secondary' : 'ghost'}
                isIconOnly
                className="size-7 min-w-7"
                aria-label="列表视图"
                aria-pressed={viewMode === 'table'}
                onPress={() => {
                  setViewMode('table')
                }}
              >
                <List size={14} aria-hidden />
              </Button>
            </div>

            {manage && (
              <Button variant="primary" onPress={openNewCanvas}>
                <Plus size={15} aria-hidden />
                新建画布
              </Button>
            )}
          </div>
        </div>
      </Card>

      {/* 主内容区：加载态 / 错误态 / 空态 / 卡片网格 / ProTable 列表 */}
      {canvasesQuery.isLoading ? (
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
          {[0, 1, 2].map((i) => (
            <Card key={i} className="overflow-hidden rounded-lg border border-separator bg-surface p-0 shadow-none">
              <Skeleton className="h-24 w-full rounded-none" />
              <div className="grid gap-2 p-3.5">
                <Skeleton className="h-4 w-2/3 rounded-sm" />
                <Skeleton className="h-3 w-full rounded-sm" />
                <Skeleton className="h-7 w-full rounded-sm" />
              </div>
            </Card>
          ))}
        </div>
      ) : canvasesQuery.isError ? (
        <Card role="alert" className="rounded-lg border border-separator bg-surface p-8 text-center shadow-none">
          <p className="text-sm font-semibold text-foreground">画布列表加载失败</p>
          <p className="mt-1 text-xs text-muted">请检查网络连接或稍后重试。</p>
          <div className="mt-4 flex justify-center">
            <Button
              size="sm"
              variant="outline"
              onPress={() => {
                void canvasesQuery.refetch()
              }}
            >
              重新加载
            </Button>
          </div>
        </Card>
      ) : filtered.length === 0 ? (
        <Card className="rounded-lg border border-separator bg-surface p-10 text-center shadow-none">
          <div className="mx-auto flex max-w-md flex-col items-center gap-3">
            <span className="flex size-11 items-center justify-center rounded-md bg-accent-soft text-link">
              <GitBranch size={22} aria-hidden />
            </span>
            <h2 className="text-base font-semibold text-foreground">
              {items.length === 0 ? '还没有保存的分析画布' : '没有匹配的画布或配方'}
            </h2>
            <p className="text-xs text-muted">
              {items.length === 0
                ? '新建一个空白画布开始探索数据，或先在数据集/数据源页面准备分析数据。'
                : '可以清空搜索关键字或切换全部分类查看。'}
            </p>
            <div className="mt-1 flex flex-wrap justify-center gap-2">
              {items.length > 0 ? (
                <Button
                  size="sm"
                  variant="outline"
                  onPress={() => {
                    setQuery('')
                    setScope('all')
                  }}
                >
                  重置筛选
                </Button>
              ) : (
                <>
                  {manage && (
                    <Button variant="primary" onPress={openNewCanvas}>
                      <Plus size={15} aria-hidden />
                      创建第一张画布
                    </Button>
                  )}
                  {canReadDatasets && onGoToDatasets && (
                    <Button variant="outline" onPress={onGoToDatasets}>
                      <TableProperties size={14} aria-hidden />
                      管理数据集
                    </Button>
                  )}
                  {canReadDataSources && onGoToDataSources && (
                    <Button variant="ghost" onPress={onGoToDataSources}>
                      <Database size={14} aria-hidden />
                      接入数据源
                    </Button>
                  )}
                </>
              )}
            </div>
          </div>
        </Card>
      ) : viewMode === 'grid' ? (
        <div aria-label="分析画布卡片列表" className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
          {filtered.map((meta) => {
            const { item, nodeCount, datasetNames, hasPerson, hasPython, pythonPending } = meta
            const canDuplicate = manage && (!hasPython || author)
            const canRun = execute && !pythonPending
            const paramCount = item.parameters?.length ?? 0
            return (
              <Card
                key={item.id}
                className="flex flex-col overflow-hidden rounded-lg border border-separator bg-surface p-0 shadow-none transition-colors hover:border-accent/60 motion-reduce:transition-none"
              >
                <button
                  type="button"
                  aria-label={`打开画布：${item.name}`}
                  onClick={() => {
                    openCanvas(item.id, false)
                  }}
                  className="block w-full border-b border-separator/70 text-start focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent"
                >
                  <CanvasThumbnail plan={item.definition} />
                </button>

                <div className="flex flex-1 flex-col gap-2.5 p-3.5">
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5">
                        <h3 className="truncate text-sm font-semibold text-foreground" title={item.name}>
                          {item.name}
                        </h3>
                        <Chip
                          size="sm"
                          variant="soft"
                          color={item.is_recipe ? 'accent' : 'default'}
                          className="shrink-0"
                        >
                          {item.is_recipe ? '配方' : '画布'}
                        </Chip>
                      </div>
                      <p className="mt-1 truncate text-xs text-muted tabular-nums">
                        {formatNumber(nodeCount)} 节点 · 版本 {formatNumber(item.version)}
                        {paramCount > 0 ? ` · ${formatNumber(paramCount)} 个参数` : ''}
                        {item.grants.length > 0 ? ` · ${formatNumber(item.grants.length)} 项授权` : ''}
                      </p>
                    </div>

                    {(item.is_owner || canDuplicate) && (
                      <Dropdown>
                        <Button
                          size="sm"
                          variant="ghost"
                          isIconOnly
                          className="size-7 min-w-7 shrink-0"
                          aria-label={`更多操作：${item.name}`}
                        >
                          <Ellipsis size={15} aria-hidden />
                        </Button>
                        <Dropdown.Popover placement="bottom end" className="min-w-[144px]">
                          <Dropdown.Menu
                            aria-label="画布操作菜单"
                            onAction={(key) => {
                              if (key === 'share') setModal({ type: 'share', item })
                              else if (key === 'duplicate') duplicateCanvas(meta)
                              else if (key === 'delete') setModal({ type: 'delete', item })
                            }}
                          >
                            {manage && item.is_owner ? (
                              <Dropdown.Item id="share" textValue="设置协作者">
                                <Users size={14} className="shrink-0 text-muted" aria-hidden />
                                <Label>设置协作者</Label>
                              </Dropdown.Item>
                            ) : null}
                            {canDuplicate ? (
                              <Dropdown.Item id="duplicate" textValue="复制为新画布">
                                <Copy size={14} className="shrink-0 text-muted" aria-hidden />
                                <Label>复制为新画布</Label>
                              </Dropdown.Item>
                            ) : null}
                            {manage && item.is_owner ? (
                              <Dropdown.Item id="delete" textValue="删除画布" variant="danger">
                                <Trash2 size={14} className="shrink-0" aria-hidden />
                                <Label>删除画布</Label>
                              </Dropdown.Item>
                            ) : null}
                          </Dropdown.Menu>
                        </Dropdown.Popover>
                      </Dropdown>
                    )}
                  </div>

                  <div className="flex flex-wrap items-center gap-1.5">
                    {hasPerson && (
                      <Chip size="sm" variant="soft" color="warning">
                        <Shield size={11} className="me-1 inline" aria-hidden />
                        含涉人保护
                      </Chip>
                    )}
                    {pythonPending && (
                      <Chip size="sm" variant="soft" color="danger">
                        <AlertTriangle size={11} className="me-1 inline" aria-hidden />
                        Python 待确认
                      </Chip>
                    )}
                    {!item.can_edit && (
                      <Chip size="sm" variant="soft" color="default">
                        <Lock size={11} className="me-1 inline" aria-hidden />
                        只读
                      </Chip>
                    )}
                    {datasetNames.length > 0 && (
                      <span className="truncate text-xs text-muted" title={`数据来源：${datasetNames.join('、')}`}>
                        数据：{datasetNames.join('、')}
                      </span>
                    )}
                  </div>

                  <div className="mt-auto flex items-center justify-between gap-2 border-t border-separator/70 pt-2.5">
                    <span className="text-xs text-muted tabular-nums">
                      更新于 {formatDateTimeMinute(item.updated_at)}
                    </span>
                    <div className="flex shrink-0 items-center gap-1">
                      <Button
                        size="sm"
                        variant="outline"
                        onPress={() => {
                          openCanvas(item.id, false)
                        }}
                      >
                        {item.can_edit ? '打开编辑' : '查看'}
                      </Button>
                      {execute && (
                        <Button
                          size="sm"
                          variant="primary"
                          isDisabled={!canRun}
                          onPress={() => {
                            openCanvas(item.id, true)
                          }}
                        >
                          <Play size={13} aria-hidden />
                          {paramCount > 0 ? '填参运行' : '运行'}
                        </Button>
                      )}
                    </div>
                  </div>
                </div>
              </Card>
            )
          })}
        </div>
      ) : (
        <ProTable<CanvasSummaryMeta>
          title="分析画布与配方"
          ariaLabel="画布列表"
          data={filtered}
          getRowId={(r) => r.item.id}
          isLoading={canvasesQuery.isLoading}
          isFetching={canvasesQuery.isFetching}
          onRefresh={() => {
            void canvasesQuery.refetch()
          }}
          columns={[
            {
              id: 'name',
              header: '名称',
              isRowHeader: true,
              cell: ({ item, hasPerson, pythonPending }) => (
                <div className="flex min-w-0 items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => {
                      openCanvas(item.id, false)
                    }}
                    className="max-w-56 truncate font-medium text-link hover:underline"
                    title={item.name}
                  >
                    {item.name}
                  </button>
                  {hasPerson && (
                    <Chip size="sm" variant="soft" color="warning">
                      涉人
                    </Chip>
                  )}
                  {pythonPending && (
                    <Chip size="sm" variant="soft" color="danger">
                      Python 待确认
                    </Chip>
                  )}
                </div>
              ),
            },
            {
              id: 'type',
              header: '类型',
              cell: ({ item }) => (
                <Chip size="sm" variant="soft" color={item.is_recipe ? 'accent' : 'default'}>
                  {item.is_recipe ? '配方' : '画布'}
                </Chip>
              ),
            },
            {
              id: 'datasets',
              header: '数据来源',
              cell: ({ datasetNames }) => (
                <span className="block max-w-44 truncate text-muted" title={datasetNames.join('、') || '—'}>
                  {datasetNames.join('、') || '—'}
                </span>
              ),
            },
            {
              id: 'nodes',
              header: '节点数',
              cellClassName: 'tabular-nums whitespace-nowrap',
              cell: ({ nodeCount }) => formatNumber(nodeCount),
            },
            {
              id: 'version',
              header: '版本',
              cellClassName: 'tabular-nums whitespace-nowrap',
              cell: ({ item }) => `v${formatNumber(item.version)}`,
            },
            {
              id: 'updated',
              header: '更新于',
              cellClassName: 'tabular-nums whitespace-nowrap',
              cell: ({ item }) => formatDateTimeMinute(item.updated_at),
            },
            {
              id: 'actions',
              header: '操作',
              fixed: 'right',
              cell: (meta) => {
                const { item, hasPython, pythonPending } = meta
                const canDuplicate = manage && (!hasPython || author)
                return (
                  <div className="inline-flex flex-nowrap items-center gap-1 whitespace-nowrap">
                    <Button
                      size="sm"
                      variant="ghost"
                      className="text-link"
                      onPress={() => {
                        openCanvas(item.id, false)
                      }}
                    >
                      打开
                    </Button>
                    {execute && (
                      <Button
                        size="sm"
                        variant="ghost"
                        className="text-link"
                        isDisabled={pythonPending}
                        onPress={() => {
                          openCanvas(item.id, true)
                        }}
                      >
                        运行
                      </Button>
                    )}
                    {manage && item.is_owner && (
                      <Button
                        size="sm"
                        variant="ghost"
                        onPress={() => {
                          setModal({ type: 'share', item })
                        }}
                      >
                        协作
                      </Button>
                    )}
                    {canDuplicate && (
                      <Button
                        size="sm"
                        variant="ghost"
                        isDisabled={action.isPending}
                        onPress={() => {
                          duplicateCanvas(meta)
                        }}
                      >
                        复制
                      </Button>
                    )}
                    {manage && item.is_owner && (
                      <Button
                        size="sm"
                        variant="ghost"
                        className="text-danger"
                        onPress={() => {
                          setModal({ type: 'delete', item })
                        }}
                      >
                        删除
                      </Button>
                    )}
                  </div>
                )
              },
            },
          ]}
        />
      )}

      {modal?.type === 'share' && (
        <ShareDialog
          close={closeModal}
          busy={action.isPending}
          error={errorMessage}
          item={modal.item}
          submit={(grants) => {
            action.mutate(async () => {
              const res = await grantAnalysisCanvas(modal.item.id, { version: modal.item.version, grants })
              if (res.status !== 200) throw new Error('授权保存失败')
              await queryClient.invalidateQueries({ queryKey: canvasesQueryKey })
              closeModal()
            })
          }}
        />
      )}

      {modal?.type === 'delete' && (
        <Dialog
          title="删除画布"
          action="确认删除"
          danger
          close={closeModal}
          busy={action.isPending}
          error={errorMessage}
          submit={() => {
            action.mutate(async () => {
              await deleteAnalysisCanvas(modal.item.id, { version: modal.item.version })
              await queryClient.invalidateQueries({ queryKey: canvasesQueryKey })
              setFeedback(`已删除「${modal.item.name}」`)
              closeModal()
            })
          }}
        >
          删除「{modal.item.name}」和协作者授权？此操作无法撤销。
        </Dialog>
      )}

      {modal?.type === 'discard_draft' && (
        <Dialog
          title="丢弃未保存的新建画布草稿？"
          action="丢弃草稿"
          danger
          close={closeModal}
          busy={action.isPending}
          error={errorMessage}
          submit={() => {
            action.mutate(async () => {
              await discardAnalysisDraft({ revision: modal.revision })
              await queryClient.invalidateQueries({ queryKey: draftQueryKey })
              setFeedback('已丢弃未保存的新建画布草稿')
              closeModal()
            })
          }}
        >
          未正式保存的新建画布修改将被永久删除，无法撤销。
        </Dialog>
      )}
    </div>
  )
}
