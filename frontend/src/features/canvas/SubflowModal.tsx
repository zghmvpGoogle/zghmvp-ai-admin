/**
 * 可复用参数化子流程管理与插入弹窗（P2-05 / #340，#413 / BL-011，ADR 0024 Q23）。
 *
 * 对接 listAnalysisSubflows / getAnalysisSubflow / createAnalysisSubflow / deleteAnalysisSubflow：
 * - 浏览、搜索并查看租户/项目内可复用子流程的端口、参数与内部步骤拓扑；
 * - 插入前支持配置声明参数取值（自动带出 default_value）与输入列映射，生成绑定该参数的 SubflowNode；
 * - 支持从当前画布选取非数据源处理步骤并声明参数定义（名称/类型/默认值，自动探测步骤引用的 $参数）保存为可复用子流程；
 * - 支持对可编辑子流程执行带确认步骤的删除。
 */

import { Alert, Button, Chip, Input, InputGroup, Modal, Spinner, Tabs, TextArea } from '@heroui/react'
import { CheckCircle2, Plus, RefreshCw, Search, Trash2, Workflow, X } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'

import {
  ErrorCode,
  type DeleteAnalysisSubflowParams,
  type ListAnalysisSubflowsParams,
  type Parameter,
  type Plan,
  type Scalar,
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
import { ProSelect } from '@/components/common/ProSelect'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import { isSource, keyPattern, nodeDisplayName, parameterLabels, type Step } from './model'
import type { Catalogue } from './schema'

export interface SubflowInsertOptions {
  parameter_values?: Record<string, Scalar>
  input_column_map?: Record<string, string>
}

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

/**
 * 将服务端 SubflowItem 转换为画布 SubflowNode 所需的标准 SubflowConfig：
 * - 当调用方传入 options.parameter_values（含全部绑定画布上游参数时的空对象 `{}`）时，严格按已解析实参落盘，绝不回填默认值覆盖上游；
 * - 仅当未传 options.parameter_values 时，才自动带出声明参数的 default_value。
 */
export function buildSubflowConfigFromItem(item: SubflowItem, options?: SubflowInsertOptions): SubflowConfig {
  const resolvedParameterValues: Record<string, Scalar> =
    options?.parameter_values !== undefined
      ? { ...options.parameter_values }
      : Object.fromEntries(
          item.parameters
            .filter((param) => param.default_value !== null && param.default_value !== undefined)
            .map((param) => [param.name, param.default_value as Scalar]),
        )
  return {
    subflow_id: item.id,
    subflow_version: item.version,
    subflow_name: item.name,
    input_column_map: { ...(options?.input_column_map ?? {}) },
    parameter_values: resolvedParameterValues,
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

interface DraftSubflowParamRow {
  id: string
  name: string
  kind: Parameter['kind']
  defaultRaw: string
}

function parseParameterScalar(kind: Parameter['kind'], raw: string): { value?: Scalar; error?: string } {
  const trimmed = raw.trim()
  if (!trimmed) return { value: undefined }
  if (kind === 'number') {
    const num = Number(trimmed)
    if (!Number.isFinite(num)) {
      return { error: `数值参数必须填写合法数字（当前输入：${trimmed}）` }
    }
    return { value: num }
  }
  return { value: trimmed }
}

function inferInitialCreateParams(
  candidateSteps: readonly Step[],
  planParameters?: readonly Parameter[],
): DraftSubflowParamRow[] {
  const seen = new Set<string>()
  const rows: DraftSubflowParamRow[] = []
  const byName = new Map((planParameters ?? []).map((p) => [p.name, p]))
  for (const step of candidateSteps) {
    if ('parameter' in step.config && typeof step.config.parameter === 'string' && step.config.parameter) {
      const pname = step.config.parameter
      if (seen.has(pname)) continue
      seen.add(pname)
      const known = byName.get(pname)
      rows.push({
        id: `init-${pname}`,
        name: pname,
        kind: known?.kind ?? 'dimension',
        defaultRaw: known?.default_value != null ? String(known.default_value) : '',
      })
    }
  }
  return rows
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
        return '子流程定义或参数校验未通过（例如存在循环嵌套、参数名重复/默认值类型不符、临时 Excel 节点或端口未绑定），请检查后重试。'
      case ErrorCode.NOT_FOUND:
        return '目标子流程不存在或已被删除。'
      default:
        return '子流程操作失败，请稍后重试。'
    }
  }
  return '网络异常，操作未能完成，请重试。'
}

const PARAM_KIND_OPTIONS = (Object.entries(parameterLabels) as Array<[Parameter['kind'], string]>).map(
  ([value, label]) => ({ value, label }),
)

export interface SubflowModalProps {
  isOpen: boolean
  onClose: () => void
  projectId?: string | null
  plan?: Plan
  planParameters?: readonly Parameter[]
  specs?: Catalogue
  canInsert?: boolean
  insertButtonLabel?: string
  api?: SubflowModalApi
  onInsertSubflow: (item: SubflowItem, options?: SubflowInsertOptions) => void
}

export function SubflowModal(props: SubflowModalProps) {
  if (!props.isOpen) return null
  return <SubflowModalContent key={`${props.projectId ?? 'standalone'}:${props.insertButtonLabel ?? ''}`} {...props} />
}

function SubflowModalContent({
  onClose,
  projectId,
  plan,
  planParameters,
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

  // 插入期参数取值与列映射状态（按 detail.id:detail.version 隔离，避免跨子流程残留）
  const [insertConfigScope, setInsertConfigScope] = useState('')
  const [insertParamRaw, setInsertParamRaw] = useState<Record<string, string>>({})
  const [bindUpstreamParams, setBindUpstreamParams] = useState<Record<string, boolean>>({})
  const [insertColMap, setInsertColMap] = useState<Record<string, string>>({})
  const [newMapSrc, setNewMapSrc] = useState('')
  const [newMapDst, setNewMapDst] = useState('')

  // 创建子流程表单状态
  const candidateSteps = useMemo<Step[]>(() => (plan?.nodes ?? []).filter((node) => !isSource(node)), [plan?.nodes])
  const [createName, setCreateName] = useState('')
  const [createDesc, setCreateDesc] = useState('')
  const [pickedNodeIds, setPickedNodeIds] = useState<string[]>(() => candidateSteps.map((n) => n.id))
  const [createParams, setCreateParams] = useState<DraftSubflowParamRow[]>(() =>
    inferInitialCreateParams(candidateSteps, planParameters),
  )
  const [creating, setCreating] = useState(false)

  const loadingList = loadedListTick !== listTick
  const loadingDetail = Boolean(selectedId) && detailState?.id !== selectedId
  const detail = selectedId
    ? detailState?.id === selectedId
      ? (detailState.item ?? items.find((i) => i.id === selectedId) ?? null)
      : (items.find((i) => i.id === selectedId) ?? null)
    : null

  const detailScope = detail ? `${detail.id}:${String(detail.version)}` : ''
  if (detail && detailScope !== insertConfigScope) {
    setInsertConfigScope(detailScope)
    const defaults: Record<string, string> = {}
    for (const p of detail.parameters) {
      defaults[p.name] = p.default_value != null ? String(p.default_value) : ''
    }
    setInsertParamRaw(defaults)
    setBindUpstreamParams({})
    setInsertColMap({})
    setNewMapSrc('')
    setNewMapDst('')
  }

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

  const handleInsert = () => {
    if (!detail || busy) return
    setErrorMessage(null)
    const parsedValues: Record<string, Scalar> = {}
    const parentParamByName = new Map((planParameters ?? []).map((p) => [p.name, p]))
    for (const param of detail.parameters) {
      const explicitUpstreamBind = Boolean(bindUpstreamParams[param.name])
      const matchingParent = parentParamByName.get(param.name)
      if (explicitUpstreamBind) {
        if (!matchingParent || matchingParent.kind !== param.kind) {
          setErrorMessage(`参数「${param.name}」无法绑定画布上游参数：当前画布未声明同名且同类型的参数。`)
          return
        }
        // 显式选择继承画布同名参数时，刻意不写入 parameter_values
        continue
      }
      const raw = insertParamRaw[param.name] ?? ''
      if (!raw.trim()) {
        if (param.default_value == null) {
          setErrorMessage(
            `参数「${param.name}」无默认值且未显式绑定上游参数，请填写参数值后再插入（避免意外继承画布同名参数）。`,
          )
          return
        }
        setErrorMessage(
          `参数「${param.name}」取值不能为空，请填写参数值、保留默认值（${String(param.default_value)}）或显式勾选绑定上游参数。`,
        )
        return
      }
      const parsed = parseParameterScalar(param.kind, raw)
      if (parsed.error) {
        setErrorMessage(`参数「${param.name}」：${parsed.error}`)
        return
      }
      if (parsed.value !== undefined) {
        parsedValues[param.name] = parsed.value
      }
    }
    const dstValues = Object.values(insertColMap)
    if (new Set(dstValues).size !== dstValues.length) {
      setErrorMessage('输入列映射中存在重复的子流程目标列名，请修改后再插入。')
      return
    }
    const hasDeclaredParams = detail.parameters.length > 0
    const hasCustomCols = Object.keys(insertColMap).length > 0
    if (hasDeclaredParams || hasCustomCols) {
      onInsertSubflow(detail, {
        ...(hasDeclaredParams ? { parameter_values: parsedValues } : {}),
        ...(hasCustomCols ? { input_column_map: { ...insertColMap } } : {}),
      })
    } else {
      onInsertSubflow(detail)
    }
    onClose()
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

    // 校验并构建声明参数列表（含可选 default_value）
    const parsedParameters: Parameter[] = []
    const seenParamNames = new Set<string>()
    for (const row of createParams) {
      const name = row.name.trim()
      if (!name) {
        setErrorMessage('存在未填写名称的声明参数，请补充参数名或移除空行。')
        return
      }
      if (!keyPattern.test(name)) {
        setErrorMessage(`参数名「${name}」格式不合法：须以小写字母开头，仅含小写字母、数字和下划线。`)
        return
      }
      if (seenParamNames.has(name)) {
        setErrorMessage(`声明参数名称「${name}」重复，请去重后再保存。`)
        return
      }
      seenParamNames.add(name)
      const parsedDefault = parseParameterScalar(row.kind, row.defaultRaw)
      if (parsedDefault.error) {
        setErrorMessage(`参数「${name}」默认值错误：${parsedDefault.error}`)
        return
      }
      parsedParameters.push({
        name,
        kind: row.kind,
        ...(parsedDefault.value !== undefined ? { default_value: parsedDefault.value } : {}),
      })
    }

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
        parameters: parsedParameters,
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
      setCreateParams(inferInitialCreateParams(candidateSteps, planParameters))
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
                    浏览并复用已封装的标准化分析子流程，或将当前画布的处理步骤连同参数定义保存为可复用子流程（严格继承上游授权与隐私保护）。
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
                                  {formatNumber(item.definition.nodes.length)} 步
                                  {item.parameters.length > 0 ? ` · ${formatNumber(item.parameters.length)} 参` : ''} ·{' '}
                                  {formatDateTimeMinute(item.updated_at)}
                                </span>
                              </button>
                            </li>
                          )
                        })}
                      </ul>
                    )}
                  </div>

                  {/* 右侧：子流程详情、参数值配置与操作 */}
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
                                onPress={handleInsert}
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
                          <div
                            className="grid gap-2 rounded-md border border-separator bg-surface-secondary/40 p-2.5"
                            data-testid="subflow-insert-params-section"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-medium text-foreground">
                                声明参数取值（{formatNumber(detail.parameters.length)} 项）
                              </span>
                              <span className="text-[11px] text-muted">
                                无默认值参数须填写取值或显式绑定画布同名参数
                              </span>
                            </div>
                            <div className="grid gap-2">
                              {detail.parameters.map((param) => {
                                const matchingParent = (planParameters ?? []).find(
                                  (p) => p.name === param.name && p.kind === param.kind,
                                )
                                const boundUpstream = Boolean(bindUpstreamParams[param.name])
                                const isRequiredMissing =
                                  !boundUpstream &&
                                  param.default_value == null &&
                                  !(insertParamRaw[param.name] ?? '').trim()
                                return (
                                  <div key={param.name} className="grid gap-1">
                                    <label className="grid gap-1">
                                      <div className="flex flex-wrap items-center justify-between gap-2">
                                        <div className="flex items-center gap-1.5">
                                          <span className="font-mono font-medium text-foreground">${param.name}</span>
                                          {param.default_value == null && !boundUpstream && (
                                            <Chip size="sm" variant="soft" color="warning">
                                              必填
                                            </Chip>
                                          )}
                                        </div>
                                        <div className="flex items-center gap-1">
                                          <Chip size="sm" variant="soft">
                                            {parameterLabels[param.kind]}
                                          </Chip>
                                          {param.default_value != null && (
                                            <span className="text-[11px] text-muted">
                                              默认：{String(param.default_value)}
                                            </span>
                                          )}
                                        </div>
                                      </div>
                                      <Input
                                        aria-label={`子流程参数 ${param.name}`}
                                        data-testid={`subflow-insert-param-${param.name}`}
                                        disabled={!canInsert || busy || boundUpstream}
                                        placeholder={
                                          boundUpstream
                                            ? `已显式绑定画布上游参数 $${param.name}`
                                            : param.kind === 'number'
                                              ? '输入数值（例如 500）'
                                              : `输入${parameterLabels[param.kind]}值`
                                        }
                                        value={boundUpstream ? '' : (insertParamRaw[param.name] ?? '')}
                                        onChange={(e) => {
                                          setInsertParamRaw((prev) => ({ ...prev, [param.name]: e.target.value }))
                                        }}
                                      />
                                    </label>
                                    {matchingParent && canInsert && (
                                      <ProCheckbox
                                        data-testid={`subflow-bind-upstream-${param.name}`}
                                        label={`显式绑定当前画布同名参数 $${param.name}`}
                                        checked={boundUpstream}
                                        disabled={busy}
                                        onChange={(checked) => {
                                          setBindUpstreamParams((prev) => ({ ...prev, [param.name]: checked }))
                                        }}
                                      />
                                    )}
                                    {isRequiredMissing && (
                                      <span className="text-[11px] text-warning-soft-foreground">
                                        该参数无默认值，插入前必须填写取值
                                        {matchingParent ? '或显式勾选绑定画布同名参数' : ''}。
                                      </span>
                                    )}
                                  </div>
                                )
                              })}
                            </div>
                          </div>
                        )}

                        {canInsert && (
                          <div className="grid gap-2 rounded-md border border-separator bg-surface-secondary/30 p-2.5">
                            <span className="font-medium text-foreground">
                              可选输入列映射（上游列名 → 子流程内部期望列名）
                            </span>
                            {Object.entries(insertColMap).length > 0 && (
                              <ul className="grid gap-1">
                                {Object.entries(insertColMap).map(([src, dst]) => (
                                  <li
                                    key={src}
                                    className="flex items-center justify-between gap-2 rounded-sm border border-separator bg-surface px-2 py-1"
                                  >
                                    <span className="font-mono text-foreground">
                                      {src} → {dst}
                                    </span>
                                    <Button
                                      size="sm"
                                      variant="ghost"
                                      isIconOnly
                                      className="size-5 min-w-5 text-danger"
                                      aria-label={`移除插入列映射 ${src}`}
                                      onPress={() => {
                                        setInsertColMap((prev) =>
                                          Object.fromEntries(Object.entries(prev).filter(([k]) => k !== src)),
                                        )
                                      }}
                                    >
                                      <Trash2 className="size-3" aria-hidden="true" />
                                    </Button>
                                  </li>
                                ))}
                              </ul>
                            )}
                            <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto] sm:items-end">
                              <Input
                                aria-label="插入映射上游列名"
                                placeholder="上游列名（如 unit_price）"
                                value={newMapSrc}
                                onChange={(e) => {
                                  setNewMapSrc(e.target.value)
                                }}
                              />
                              <Input
                                aria-label="插入映射子流程列名"
                                placeholder="子流程内部列名（如 price）"
                                value={newMapDst}
                                onChange={(e) => {
                                  setNewMapDst(e.target.value)
                                }}
                              />
                              <Button
                                size="sm"
                                variant="outline"
                                data-testid="subflow-insert-add-colmap-btn"
                                isDisabled={!newMapSrc.trim() || !newMapDst.trim()}
                                onPress={() => {
                                  const src = newMapSrc.trim()
                                  const dst = newMapDst.trim()
                                  if (!src || !dst) return
                                  setInsertColMap((prev) => ({ ...prev, [src]: dst }))
                                  setNewMapSrc('')
                                  setNewMapDst('')
                                }}
                              >
                                添加映射
                              </Button>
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
                        <div className="grid max-h-40 gap-1.5 overflow-y-auto rounded-md border border-separator bg-surface-secondary/40 p-2.5">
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

                      {/* 声明可复用参数与默认值 */}
                      <div
                        className="grid gap-2 rounded-md border border-separator bg-surface-secondary/40 p-2.5"
                        data-testid="subflow-create-params-section"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-medium text-foreground">
                            声明可复用参数（{formatNumber(createParams.length)} 项，可选）
                          </span>
                          <Button
                            size="sm"
                            variant="outline"
                            className="h-6 gap-1 px-2 text-xs"
                            isDisabled={creating || createParams.length >= 32}
                            data-testid="subflow-add-param-btn"
                            onPress={() => {
                              setCreateParams((prev) => [
                                ...prev,
                                {
                                  id: `param-${String(Date.now())}-${String(prev.length)}`,
                                  name: '',
                                  kind: 'dimension',
                                  defaultRaw: '',
                                },
                              ])
                            }}
                          >
                            <Plus className="size-3" aria-hidden="true" />
                            添加参数
                          </Button>
                        </div>
                        {createParams.length === 0 ? (
                          <p className="text-[11px] text-muted">
                            未声明参数；若封装步骤包含参数化筛选/分流，可在此声明参数名、类型与默认值，供复用插入时填值。
                          </p>
                        ) : (
                          <div className="grid gap-2">
                            {createParams.map((row, idx) => (
                              <div
                                key={row.id}
                                className="grid grid-cols-1 gap-1.5 rounded-md border border-separator bg-surface p-2 sm:grid-cols-[minmax(0,1fr)_130px_minmax(0,1fr)_auto] sm:items-end"
                              >
                                <label className="grid gap-1">
                                  <span className="text-[11px] text-muted">参数名（如 min_price）</span>
                                  <Input
                                    aria-label={`声明参数 ${formatNumber(idx + 1)} 名称`}
                                    data-testid={`subflow-param-name-${String(idx)}`}
                                    maxLength={63}
                                    disabled={creating}
                                    placeholder="小写字母开头"
                                    value={row.name}
                                    onChange={(e) => {
                                      setCreateParams((prev) =>
                                        prev.map((item) =>
                                          item.id === row.id ? { ...item, name: e.target.value } : item,
                                        ),
                                      )
                                    }}
                                  />
                                </label>
                                <ProSelect
                                  label="参数类型"
                                  disabled={creating}
                                  value={row.kind}
                                  options={PARAM_KIND_OPTIONS}
                                  data-testid={`subflow-param-kind-${String(idx)}`}
                                  onChange={(val) => {
                                    setCreateParams((prev) =>
                                      prev.map((item) =>
                                        item.id === row.id ? { ...item, kind: val as Parameter['kind'] } : item,
                                      ),
                                    )
                                  }}
                                />
                                <label className="grid gap-1">
                                  <span className="text-[11px] text-muted">默认值（可选）</span>
                                  <Input
                                    aria-label={`声明参数 ${formatNumber(idx + 1)} 默认值`}
                                    data-testid={`subflow-param-default-${String(idx)}`}
                                    disabled={creating}
                                    placeholder={row.kind === 'number' ? '如 500' : '如 华东区'}
                                    value={row.defaultRaw}
                                    onChange={(e) => {
                                      setCreateParams((prev) =>
                                        prev.map((item) =>
                                          item.id === row.id ? { ...item, defaultRaw: e.target.value } : item,
                                        ),
                                      )
                                    }}
                                  />
                                </label>
                                <Button
                                  size="sm"
                                  variant="ghost"
                                  isIconOnly
                                  className="size-8 min-w-8 text-danger"
                                  isDisabled={creating}
                                  aria-label={`移除声明参数 ${formatNumber(idx + 1)}`}
                                  onPress={() => {
                                    setCreateParams((prev) => prev.filter((item) => item.id !== row.id))
                                  }}
                                >
                                  <Trash2 className="size-3.5" aria-hidden="true" />
                                </Button>
                              </div>
                            ))}
                          </div>
                        )}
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
