/**
 * 可复用参数化子流程管理与插入弹窗（P2-05 / #340，ADR 0024 Q23）。
 *
 * 对接 listAnalysisSubflows / getAnalysisSubflow / createAnalysisSubflow / deleteAnalysisSubflow：
 * - 浏览、搜索并查看租户/项目内可复用子流程的端口、参数与内部步骤拓扑
 * - 一键将选中子流程作为 SubflowNode 插入当前画布（或替换当前 SubflowNode 引用）
 * - 支持从当前画布选取非数据源处理步骤保存为新的参数化子流程（严格排除临时 Excel 节点）
 * - 支持对可编辑子流程执行带确认步骤的删除。
 */

import { Alert, Button, Chip, Input, InputGroup, Modal, Spinner, Tabs, TextArea } from '@heroui/react'
import { CheckCircle2, Plus, RefreshCw, Search, Trash2, Workflow, X } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'

import {
  ErrorCode,
  type DeleteAnalysisSubflowParams,
  type ListAnalysisSubflowsParams,
  type Plan,
  type SubflowChange,
  type SubflowConfig,
  type SubflowCreate,
  type SubflowItem,
  type SubflowList,
} from '@/api/generated/model'
import {
  createAnalysisSubflow as createAnalysisSubflowRaw,
  deleteAnalysisSubflow as deleteAnalysisSubflowRaw,
  getAnalysisSubflow as getAnalysisSubflowRaw,
  listAnalysisSubflows as listAnalysisSubflowsRaw,
} from '@/api/generated/react-query/analysis/analysis'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import { isSource, nodeDisplayName, type Step } from './model'
import type { Catalogue } from './schema'

export interface SubflowModalApi {
  listSubflows: (params?: ListAnalysisSubflowsParams, options?: { signal?: AbortSignal }) => Promise<SubflowList>
  getSubflow: (subflowId: string, options?: { signal?: AbortSignal }) => Promise<SubflowItem>
  createSubflow: (payload: SubflowCreate, options?: { signal?: AbortSignal }) => Promise<SubflowChange>
  deleteSubflow: (
    subflowId: string,
    params: DeleteAnalysisSubflowParams,
    options?: { signal?: AbortSignal },
  ) => Promise<void>
}

const DEFAULT_API: SubflowModalApi = {
  listSubflows: async (params, options) => {
    const res = await listAnalysisSubflowsRaw(params, { signal: options?.signal })
    if (res.status !== 200) throw new Error('加载子流程列表失败')
    return res.data
  },
  getSubflow: async (subflowId, options) => {
    const res = await getAnalysisSubflowRaw(subflowId, { signal: options?.signal })
    if (res.status !== 200) throw new Error('加载子流程详情失败')
    return res.data
  },
  createSubflow: async (payload, options) => {
    const res = await createAnalysisSubflowRaw(payload, { signal: options?.signal })
    if (res.status !== 200) throw new Error('创建子流程失败')
    return res.data
  },
  deleteSubflow: async (subflowId, params, options) => {
    const res = await deleteAnalysisSubflowRaw(subflowId, params, { signal: options?.signal })
    if (res.status !== 204) throw new Error('删除子流程失败')
  },
}

/** 将服务端 SubflowItem 转换为画布 SubflowNode 所需的标准 SubflowConfig。 */
export function buildSubflowConfigFromItem(item: SubflowItem): SubflowConfig {
  return {
    subflow_id: item.id,
    subflow_version: item.version,
    subflow_name: item.name,
    input_column_map: {},
    parameter_values: {},
    steps: item.definition.nodes.map((node) => ({
      id: node.id,
      type: node.type,
      config_version: node.config_version ?? 1,
      ...(node.label ? { label: node.label } : {}),
      config: node.config ?? {},
    })),
    edges: (item.definition.edges ?? []).map((edge) => ({
      source: edge.source,
      source_port: edge.source_port,
      target: edge.target,
      target_port: edge.target_port,
      ordinal: edge.ordinal,
    })),
  }
}

function resolveSubflowError(error: unknown, context: 'list' | 'get' | 'create' | 'delete'): string | null {
  if (isGloballyHandledClientError(error)) return null
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.PERMISSION_DENIED:
        return context === 'create' || context === 'delete'
          ? '当前账号缺少管理子流程的权限，请联系管理员核对授权。'
          : '当前账号无权查看该子流程。'
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        return '子流程版本已更新，请先刷新列表后再试。'
      case ErrorCode.VALIDATION_FAILED:
        return '子流程定义校验未通过（例如存在循环嵌套、临时 Excel 节点或端口未绑定），请检查后重试。'
      case ErrorCode.NOT_FOUND:
        return '目标子流程不存在或已被删除。'
      default:
        return '子流程操作失败，请稍后重试。'
    }
  }
  return '网络异常，操作未能完成，请重试。'
}

export interface SubflowModalProps {
  isOpen: boolean
  onClose: () => void
  projectId?: string | null
  plan?: Plan
  specs?: Catalogue
  canInsert?: boolean
  insertButtonLabel?: string
  api?: SubflowModalApi
  onInsertSubflow: (item: SubflowItem) => void
}

export function SubflowModal(props: SubflowModalProps) {
  if (!props.isOpen) return null
  return <SubflowModalContent key={`${props.projectId ?? 'standalone'}:${props.insertButtonLabel ?? ''}`} {...props} />
}

function SubflowModalContent({
  onClose,
  projectId,
  plan,
  specs,
  canInsert = true,
  insertButtonLabel = '插入画布',
  api = DEFAULT_API,
  onInsertSubflow,
}: SubflowModalProps) {
  const [tab, setTab] = useState<'browse' | 'create'>('browse')
  const [items, setItems] = useState<SubflowItem[]>([])
  const [canCreate, setCanCreate] = useState(false)
  const [listTick, setListTick] = useState(0)
  const [loadedListTick, setLoadedListTick] = useState(-1)
  const [query, setQuery] = useState('')
  const [selectedId, setSelectedId] = useState<string>('')
  const [detailState, setDetailState] = useState<{ id: string; item: SubflowItem | null } | null>(null)
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [successMessage, setSuccessMessage] = useState<string | null>(null)

  // 创建子流程表单状态
  const candidateSteps = useMemo<Step[]>(() => (plan?.nodes ?? []).filter((node) => !isSource(node)), [plan?.nodes])
  const [createName, setCreateName] = useState('')
  const [createDesc, setCreateDesc] = useState('')
  const [pickedNodeIds, setPickedNodeIds] = useState<string[]>(() => candidateSteps.map((n) => n.id))
  const [creating, setCreating] = useState(false)

  const loadingList = loadedListTick !== listTick
  const loadingDetail = Boolean(selectedId) && detailState?.id !== selectedId
  const detail = selectedId
    ? detailState?.id === selectedId
      ? (detailState.item ?? items.find((i) => i.id === selectedId) ?? null)
      : (items.find((i) => i.id === selectedId) ?? null)
    : null

  useEffect(() => {
    let cancelled = false
    void api
      .listSubflows(projectId ? { project_id: projectId } : undefined)
      .then((response) => {
        if (cancelled) return
        setItems(response.items)
        setCanCreate(response.can_create)
        setErrorMessage(null)
        setSelectedId((prev) => {
          if (prev && response.items.some((item) => item.id === prev)) return prev
          return response.items[0]?.id ?? ''
        })
      })
      .catch((error: unknown) => {
        if (cancelled) return
        const msg = resolveSubflowError(error, 'list')
        if (msg) setErrorMessage(msg)
      })
      .finally(() => {
        if (!cancelled) setLoadedListTick(listTick)
      })
    return () => {
      cancelled = true
    }
  }, [api, projectId, listTick])

  useEffect(() => {
    if (!selectedId) {
      return
    }
    let cancelled = false
    void api
      .getSubflow(selectedId)
      .then((loaded) => {
        if (!cancelled) setDetailState({ id: selectedId, item: loaded })
      })
      .catch((error: unknown) => {
        if (cancelled) return
        setDetailState({ id: selectedId, item: null })
        const msg = resolveSubflowError(error, 'get')
        if (msg) setErrorMessage(msg)
      })
    return () => {
      cancelled = true
    }
  }, [api, selectedId])

  const filteredItems = useMemo(() => {
    const needle = query.trim().toLowerCase()
    if (!needle) return items
    return items.filter(
      (item) => item.name.toLowerCase().includes(needle) || (item.description ?? '').toLowerCase().includes(needle),
    )
  }, [items, query])

  const handleDelete = async (target: SubflowItem) => {
    if (deleting) return
    setDeleting(true)
    setErrorMessage(null)
    setSuccessMessage(null)
    try {
      await api.deleteSubflow(target.id, { expected_version: target.version })
      setConfirmDeleteId(null)
      setSuccessMessage(`已删除子流程「${target.name}」`)
      setListTick((n) => n + 1)
    } catch (error) {
      const msg = resolveSubflowError(error, 'delete')
      if (msg) setErrorMessage(msg)
    } finally {
      setDeleting(false)
    }
  }

  const handleCreate = async () => {
    if (creating || !createName.trim() || pickedNodeIds.length === 0 || !plan) return
    const selectedSet = new Set(pickedNodeIds)
    const selectedNodes = candidateSteps.filter((n) => selectedSet.has(n.id))
    if (selectedNodes.length === 0) return
    const internalEdges = plan.edges.filter((e) => selectedSet.has(e.source) && selectedSet.has(e.target))
    const entryNode = selectedNodes.find((n) => !internalEdges.some((e) => e.target === n.id)) ?? selectedNodes[0]
    const exitNode =
      [...selectedNodes].reverse().find((n) => !internalEdges.some((e) => e.source === n.id)) ??
      selectedNodes[selectedNodes.length - 1]
    if (!entryNode || !exitNode) return

    setCreating(true)
    setErrorMessage(null)
    setSuccessMessage(null)
    try {
      const created = await api.createSubflow({
        name: createName.trim(),
        description: createDesc.trim() || null,
        project_id: projectId ?? null,
        input_ports: [{ name: 'main', label: '主输入', node_id: entryNode.id, port: 'main', required: true }],
        output_ports: [{ name: 'output', label: '主输出', node_id: exitNode.id, port: 'output', required: false }],
        parameters: [],
        definition: {
          schema_version: 2,
          nodes: selectedNodes.map((n) => ({
            id: n.id,
            type: n.type,
            config_version: n.config_version,
            label: n.label ?? null,
            config: { ...n.config },
          })),
          edges: internalEdges,
        },
      })
      setCreateName('')
      setCreateDesc('')
      setSuccessMessage(`已创建子流程（版本 v${formatNumber(created.version)}）`)
      setTab('browse')
      setSelectedId(created.id)
      setDetailState(null)
      setListTick((n) => n + 1)
    } catch (error) {
      const msg = resolveSubflowError(error, 'create')
      if (msg) setErrorMessage(msg)
    } finally {
      setCreating(false)
    }
  }

  const busy = creating || deleting

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !busy) onClose()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog
          // React Flow 约定类名（isInputDOMNode），防止底层画布拦截弹窗内键盘事件
          // eslint-disable-next-line better-tailwindcss/no-unknown-classes
          className="nokey flex max-h-[min(85dvh,840px)] w-full max-w-[880px] flex-col overflow-hidden rounded-lg"
        >
          <Modal.CloseTrigger isDisabled={busy} />
          <Modal.Header className="shrink-0">
            <div className="flex items-center justify-between gap-2 pe-6">
              <div className="flex min-w-0 items-center gap-2.5">
                <Workflow className="size-5 shrink-0 text-accent" aria-hidden="true" />
                <div className="min-w-0">
                  <Modal.Heading>参数化子流程管理</Modal.Heading>
                  <p className="mt-0.5 text-xs text-muted">
                    浏览并复用已封装的标准化分析子流程，或将当前画布的处理步骤保存为可复用子流程（严格继承上游授权与隐私保护）。
                  </p>
                </div>
              </div>
              <Button
                size="sm"
                variant="ghost"
                isDisabled={loadingList || busy}
                onPress={() => {
                  setListTick((n) => n + 1)
                }}
              >
                <RefreshCw className="size-3.5" aria-hidden="true" />
                刷新
              </Button>
            </div>
          </Modal.Header>

          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-sm">
            <div className="grid min-w-0 gap-3">
              <Tabs
                selectedKey={tab}
                onSelectionChange={(key) => {
                  if (key === 'browse' || key === 'create') {
                    setTab(key)
                    setErrorMessage(null)
                  }
                }}
              >
                <Tabs.ListContainer>
                  <Tabs.List aria-label="子流程操作模式" className="w-fit">
                    <Tabs.Tab id="browse" className="text-xs whitespace-nowrap">
                      子流程库（{formatNumber(items.length)}）
                      <Tabs.Indicator />
                    </Tabs.Tab>
                    <Tabs.Tab id="create" className="text-xs whitespace-nowrap">
                      从当前画布保存为子流程
                      <Tabs.Indicator />
                    </Tabs.Tab>
                  </Tabs.List>
                </Tabs.ListContainer>
              </Tabs>

              {errorMessage && (
                <Alert status="danger" role="alert" data-testid="subflow-error-alert">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>操作未完成</Alert.Title>
                    <Alert.Description>{errorMessage}</Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {successMessage && (
                <Alert status="success" data-testid="subflow-success-alert">
                  <Alert.Indicator>
                    <CheckCircle2 className="size-4" aria-hidden="true" />
                  </Alert.Indicator>
                  <Alert.Content>
                    <Alert.Title>{successMessage}</Alert.Title>
                  </Alert.Content>
                </Alert>
              )}

              {tab === 'browse' ? (
                <div className="grid grid-cols-1 gap-3 lg:grid-cols-[260px_minmax(0,1fr)]">
                  {/* 左侧：子流程列表 */}
                  <div className="flex flex-col gap-2 rounded-lg border border-separator bg-surface-secondary/40 p-2.5">
                    <InputGroup className="h-8">
                      <InputGroup.Prefix className="border-e-0 pe-1 text-muted">
                        <Search className="size-3.5" aria-hidden="true" />
                      </InputGroup.Prefix>
                      <InputGroup.Input
                        aria-label="搜索子流程"
                        placeholder="搜索子流程名称…"
                        className="min-w-0 flex-1 text-xs"
                        value={query}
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
                            className="size-5 min-w-5"
                            aria-label="清空搜索"
                            onPress={() => {
                              setQuery('')
                            }}
                          >
                            <X className="size-3" aria-hidden="true" />
                          </Button>
                        </InputGroup.Suffix>
                      )}
                    </InputGroup>

                    {loadingList ? (
                      <div className="flex items-center gap-2 py-4 text-xs text-muted">
                        <Spinner size="sm" />
                        <span>加载中…</span>
                      </div>
                    ) : filteredItems.length === 0 ? (
                      <p className="py-6 text-center text-xs text-muted">暂无可用的可复用子流程。</p>
                    ) : (
                      <ul className="grid max-h-80 gap-1 overflow-y-auto overscroll-contain" data-testid="subflow-list">
                        {filteredItems.map((item) => {
                          const active = item.id === selectedId
                          return (
                            <li key={item.id}>
                              <button
                                type="button"
                                onClick={() => {
                                  setSelectedId(item.id)
                                  setConfirmDeleteId(null)
                                }}
                                aria-pressed={active}
                                className={`flex w-full flex-col gap-0.5 rounded-md border px-2.5 py-2 text-start text-xs transition-colors ${
                                  active
                                    ? 'border-accent bg-accent-soft text-accent-soft-foreground'
                                    : 'border-separator bg-surface text-foreground hover:bg-surface-secondary'
                                }`}
                              >
                                <div className="flex items-center justify-between gap-1.5">
                                  <span className="truncate font-medium">{item.name}</span>
                                  <Chip size="sm" variant="soft" className="shrink-0 tabular-nums">
                                    v{formatNumber(item.version)}
                                  </Chip>
                                </div>
                                <span className="truncate text-[11px] text-muted tabular-nums">
                                  {formatNumber(item.definition.nodes.length)} 步 ·{' '}
                                  {formatDateTimeMinute(item.updated_at)}
                                </span>
                              </button>
                            </li>
                          )
                        })}
                      </ul>
                    )}
                  </div>

                  {/* 右侧：子流程详情与操作 */}
                  <div
                    className="flex min-w-0 flex-col gap-3 rounded-lg border border-separator bg-surface p-3.5 text-xs"
                    data-testid="subflow-detail-panel"
                  >
                    {loadingDetail ? (
                      <div className="flex items-center gap-2 py-8 text-muted">
                        <Spinner size="sm" />
                        <span>正在加载子流程详情…</span>
                      </div>
                    ) : !detail ? (
                      <p className="py-8 text-center text-muted">请从左侧选择一个子流程查看其内部步骤与端口。</p>
                    ) : (
                      <>
                        <div className="flex flex-wrap items-start justify-between gap-2">
                          <div className="min-w-0">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <h3 className="text-sm font-semibold text-foreground">{detail.name}</h3>
                              <Chip size="sm" variant="soft" color="accent">
                                v{formatNumber(detail.version)}
                              </Chip>
                            </div>
                            {detail.description && <p className="mt-1 text-muted">{detail.description}</p>}
                          </div>
                          <div className="flex shrink-0 items-center gap-1.5">
                            {canInsert && (
                              <Button
                                size="sm"
                                variant="primary"
                                isDisabled={busy}
                                data-testid="insert-subflow-btn"
                                onPress={() => {
                                  onInsertSubflow(detail)
                                  onClose()
                                }}
                              >
                                <Plus className="size-3.5" aria-hidden="true" />
                                {insertButtonLabel}
                              </Button>
                            )}
                            {detail.can_edit && (
                              <Button
                                size="sm"
                                variant="danger-soft"
                                isDisabled={busy}
                                data-testid="delete-subflow-trigger"
                                onPress={() => {
                                  setConfirmDeleteId(detail.id)
                                }}
                              >
                                <Trash2 className="size-3.5" aria-hidden="true" />
                                删除
                              </Button>
                            )}
                          </div>
                        </div>

                        {confirmDeleteId === detail.id && (
                          <div
                            className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-danger-border bg-danger-soft p-2.5 text-danger-soft-foreground"
                            data-testid="delete-subflow-confirm"
                          >
                            <span>确认删除子流程「{detail.name}」？此操作无法撤销。</span>
                            <div className="flex items-center gap-1.5">
                              <Button
                                size="sm"
                                variant="ghost"
                                isDisabled={deleting}
                                onPress={() => {
                                  setConfirmDeleteId(null)
                                }}
                              >
                                取消
                              </Button>
                              <Button
                                size="sm"
                                variant="danger"
                                isPending={deleting}
                                data-testid="confirm-delete-subflow-btn"
                                onPress={() => {
                                  void handleDelete(detail)
                                }}
                              >
                                确认删除
                              </Button>
                            </div>
                          </div>
                        )}

                        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                          <div className="rounded-md border border-separator bg-surface-secondary/50 p-2.5">
                            <div className="mb-1 font-medium text-muted">
                              输入端口（{formatNumber(detail.input_ports.length)}）
                            </div>
                            <ul className="grid gap-1">
                              {detail.input_ports.map((port) => (
                                <li key={port.name} className="flex items-center justify-between gap-2">
                                  <span className="font-medium text-foreground">{port.label}</span>
                                  <span className="font-mono text-[11px] text-muted">
                                    {port.name} → {port.node_id}
                                  </span>
                                </li>
                              ))}
                            </ul>
                          </div>
                          <div className="rounded-md border border-separator bg-surface-secondary/50 p-2.5">
                            <div className="mb-1 font-medium text-muted">
                              输出端口（{formatNumber(detail.output_ports.length)}）
                            </div>
                            <ul className="grid gap-1">
                              {detail.output_ports.map((port) => (
                                <li key={port.name} className="flex items-center justify-between gap-2">
                                  <span className="font-medium text-foreground">{port.label}</span>
                                  <span className="font-mono text-[11px] text-muted">
                                    {port.node_id} → {port.name}
                                  </span>
                                </li>
                              ))}
                            </ul>
                          </div>
                        </div>

                        <div className="grid gap-1.5">
                          <div className="font-medium text-muted">
                            内部步骤拓扑（{formatNumber(detail.definition.nodes.length)} 步）
                          </div>
                          <ol className="grid gap-1">
                            {detail.definition.nodes.map((step, idx) => (
                              <li
                                key={step.id}
                                className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary/40 px-2.5 py-1.5"
                              >
                                <div className="flex items-center gap-2">
                                  <span className="text-[11px] text-muted tabular-nums">{formatNumber(idx + 1)}.</span>
                                  <span className="font-medium text-foreground">
                                    {step.label || specs?.[step.type]?.label || step.type}
                                  </span>
                                  <Chip size="sm" variant="soft">
                                    {specs?.[step.type]?.label ?? step.type}
                                  </Chip>
                                </div>
                                <span className="font-mono text-[11px] text-muted">{step.id}</span>
                              </li>
                            ))}
                          </ol>
                        </div>

                        {detail.parameters.length > 0 && (
                          <div className="grid gap-1">
                            <div className="font-medium text-muted">声明参数</div>
                            <div className="flex flex-wrap gap-1">
                              {detail.parameters.map((param) => (
                                <Chip key={param.name} size="sm" variant="soft">
                                  {param.name} · {param.kind}
                                </Chip>
                              ))}
                            </div>
                          </div>
                        )}
                      </>
                    )}
                  </div>
                </div>
              ) : (
                <div className="grid gap-3 rounded-lg border border-separator bg-surface p-3.5 text-xs">
                  {!canCreate ? (
                    <Alert status="warning">
                      <Alert.Indicator />
                      <Alert.Content>
                        <Alert.Title>当前账号暂无创建子流程权限</Alert.Title>
                        <Alert.Description>需要画布管理或项目分析师及以上权限才能封装新的子流程。</Alert.Description>
                      </Alert.Content>
                    </Alert>
                  ) : candidateSteps.length === 0 ? (
                    <Alert status="warning">
                      <Alert.Indicator />
                      <Alert.Content>
                        <Alert.Title>当前画布暂无可封装的处理步骤</Alert.Title>
                        <Alert.Description>
                          子流程仅封装数据处理、清洗、标准化、汇总与统计节点（不包含数据源或临时 Excel 输入节点）。
                        </Alert.Description>
                      </Alert.Content>
                    </Alert>
                  ) : (
                    <>
                      <label className="grid gap-1">
                        <span className="font-medium text-foreground">子流程名称</span>
                        <Input
                          aria-label="子流程名称"
                          maxLength={80}
                          disabled={creating}
                          placeholder="例如：门店字段清洗与标准化"
                          value={createName}
                          onChange={(e) => {
                            setCreateName(e.target.value)
                          }}
                        />
                      </label>
                      <label className="grid gap-1">
                        <span className="font-medium text-foreground">说明（可选）</span>
                        <TextArea
                          aria-label="子流程说明"
                          maxLength={255}
                          rows={2}
                          readOnly={creating}
                          placeholder="简要说明适用场景、期望输入列与输出口径"
                          value={createDesc}
                          onChange={(e) => {
                            setCreateDesc(e.target.value)
                          }}
                        />
                      </label>
                      <div className="grid gap-1.5">
                        <span className="font-medium text-foreground">
                          选择要封装的处理步骤（已选 {formatNumber(pickedNodeIds.length)} /{' '}
                          {formatNumber(candidateSteps.length)}）
                        </span>
                        <div className="grid max-h-48 gap-1.5 overflow-y-auto rounded-md border border-separator bg-surface-secondary/40 p-2.5">
                          {candidateSteps.map((step) => (
                            <ProCheckbox
                              key={step.id}
                              label={`${plan ? nodeDisplayName(plan, step.id, specs) : step.id}（${step.id}）`}
                              checked={pickedNodeIds.includes(step.id)}
                              disabled={creating}
                              onChange={(checked) => {
                                setPickedNodeIds((prev) =>
                                  checked ? [...prev, step.id] : prev.filter((id) => id !== step.id),
                                )
                              }}
                            />
                          ))}
                        </div>
                      </div>
                      <div className="flex justify-end">
                        <Button
                          size="sm"
                          variant="primary"
                          isPending={creating}
                          isDisabled={creating || !createName.trim() || pickedNodeIds.length === 0}
                          data-testid="submit-create-subflow-btn"
                          onPress={() => {
                            void handleCreate()
                          }}
                        >
                          <Plus className="size-3.5" aria-hidden="true" />
                          {creating ? '保存中…' : '保存为可复用子流程'}
                        </Button>
                      </div>
                    </>
                  )}
                </div>
              )}
            </div>
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button variant="ghost" isDisabled={busy} onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
