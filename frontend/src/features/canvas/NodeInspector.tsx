import { Button, Chip, Input, InputGroup, Tabs } from '@heroui/react'
import {
  AlertTriangle,
  Check,
  Clock,
  Copy,
  Database,
  Eye,
  FileSpreadsheet,
  Maximize2,
  MessageSquare,
  PanelRightClose,
  RefreshCw,
  Search,
  SlidersHorizontal,
  Sparkles,
  Trash2,
} from 'lucide-react'
import {
  createElement,
  type CSSProperties,
  type ReactNode,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react'
import type {
  CanvasItem,
  CanvasRunRecord,
  DatasetItem,
  FormulaFunctionSpec,
  Parameter,
  RuleSetItem,
} from '@/api/generated/model'
import { pivotIssue, pivotNeedsGrouping } from '@/components/charts/PivotTable'
import { ProSelect } from '@/components/common/ProSelect'
import { ProStatusDot } from '@/components/common/ProChip'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import type { CachedExcelBinding } from './ExcelPreflight'
import {
  address,
  canConnect,
  connect,
  describeIssue,
  disconnect,
  excelColumnsOf,
  incoming,
  isDatabaseInput,
  isDraftEqual,
  isSource,
  issueMessage,
  missingPorts,
  nodeDisplayName,
  parameterLabels,
  structure,
  toggleNodeGroupCollapsed,
  unconfigured,
  ungroupNodes,
  updateNode,
  type Draft,
  type Issue,
  type Results,
  type Step,
} from './model'
import { OrgMatchNotice } from './OrgMatchNotice'
import { StandardizeNodeEditor, SubflowNodeInspectorEditor } from './Phase2NodeEditors'
import { isPhase3MlNode, Phase3MlNodeEditor } from './Phase3NodeEditors'
import { SchemaForm } from './SchemaForm'
import {
  createNode,
  formatDataType,
  iconFor,
  incompatibleInputReason,
  isOrgMatchNode,
  specFor,
  type Catalogue,
} from './schema'

export type InspectorTab = 'props' | 'ai' | 'comments' | 'problems'

export interface ExcelDesignSession {
  cachedFiles: Record<string, CachedExcelBinding>
  onConfigure: (nodeId: string) => Promise<void>
  onOpenManualTable?: (nodeId: string) => void
  onClear: (nodeId: string) => void
  onPreview?: (nodeId: string) => void
}

export interface NodeInspectorProps {
  saved?: CanvasItem
  specs: Catalogue
  formulaFunctions?: readonly FormulaFunctionSpec[]
  draft: Draft
  datasets: DatasetItem[]
  schema: Results
  results: Results
  issues: Issue[]
  editable: boolean
  busy: boolean
  activeTab?: InspectorTab
  onTabChange?: (tab: InspectorTab) => void
  hidden?: boolean
  panelWidth?: number
  aiPanel?: ReactNode
  commentsPanel?: ReactNode
  unresolvedCommentCount?: number
  comparisonActive?: boolean
  runs?: CanvasRunRecord[]
  runsLoading?: boolean
  onRefreshRuns?: () => void
  excelSession?: ExcelDesignSession
  projectId?: string | null
  initialRuleSets?: readonly RuleSetItem[]
  onOpenSubflowPicker?: (nodeId: string) => void
  onCommit: (next: Draft, options?: { mergeHistory?: boolean }) => void
  onOpenModal: (node: Step) => void
  onLocateNode: (nodeId: string) => void
  onCollapse: () => void
  onToast?: (message: string) => void
}

function UpstreamFieldPills({
  columns,
  types,
  measures,
  onCopy,
}: {
  columns: string[]
  types?: Record<string, string>
  measures: string[]
  onCopy: (column: string) => void
}) {
  const [query, setQuery] = useState('')
  const [copied, setCopied] = useState('')
  const needle = query.trim().toLowerCase()
  const visible = needle ? columns.filter((c) => c.toLowerCase().includes(needle)) : columns

  return (
    <div className="grid gap-1.5 rounded-md border border-separator/80 bg-surface-secondary/40 p-2">
      <div className="flex items-center justify-between gap-2">
        <span className="text-[11px] font-medium text-muted">
          上游字段（{formatNumber(columns.length)} 列 · 点击复制）
        </span>
      </div>
      {columns.length >= 6 && (
        <InputGroup className="h-7">
          <InputGroup.Prefix className="border-e-0 pe-1 text-muted">
            <Search size={12} aria-hidden />
          </InputGroup.Prefix>
          <InputGroup.Input
            aria-label="搜索上游字段"
            placeholder="搜索上游字段…"
            className="min-w-0 flex-1 text-xs"
            value={query}
            onChange={(e) => {
              setQuery(e.target.value)
            }}
          />
        </InputGroup>
      )}
      <div className="flex max-h-28 flex-wrap gap-1 overflow-y-auto overscroll-contain">
        {visible.map((col) => {
          const isMeasure = measures.includes(col)
          const typeLabel = formatDataType(types?.[col])
          const isCopied = copied === col
          return (
            <button
              key={col}
              type="button"
              title={typeLabel ? `${col}（${typeLabel}）· 点击复制` : `${col} · 点击复制`}
              onClick={() => {
                onCopy(col)
                setCopied(col)
                window.setTimeout(() => {
                  setCopied((prev) => (prev === col ? '' : prev))
                }, 1200)
              }}
              className="inline-flex max-w-full items-center gap-1 rounded-sm border border-separator bg-surface px-1.5 py-0.5 text-[11px] text-foreground transition-colors hover:border-accent/60 hover:bg-surface-secondary motion-reduce:transition-none"
            >
              <span
                aria-hidden="true"
                className="size-1.5 shrink-0 rounded-full"
                style={{ background: isMeasure ? 'var(--chart-3)' : 'var(--chart-1)' }}
              />
              <span className="truncate font-mono">{col}</span>
              {isCopied ? (
                <Check size={10} className="shrink-0 text-success" aria-hidden />
              ) : (
                <Copy size={10} className="shrink-0 text-muted" aria-hidden />
              )}
            </button>
          )
        })}
        {visible.length === 0 && <span className="text-[11px] text-muted">无匹配字段</span>}
      </div>
    </div>
  )
}

function SelectedNodeBody({
  node,
  specs,
  formulaFunctions,
  draft,
  datasets,
  schema,
  results,
  issues,
  readOnly,
  excelSession,
  projectId,
  initialRuleSets,
  onOpenSubflowPicker,
  onCommit,
  onOpenModal,
  onToast,
}: {
  node: Step
  specs: Catalogue
  formulaFunctions?: readonly FormulaFunctionSpec[]
  draft: Draft
  datasets: DatasetItem[]
  schema: Results
  results: Results
  issues: Issue[]
  readOnly: boolean
  excelSession?: ExcelDesignSession
  projectId?: string | null
  initialRuleSets?: readonly RuleSetItem[]
  onOpenSubflowPicker?: (nodeId: string) => void
  onCommit: (next: Draft, options?: { mergeHistory?: boolean }) => void
  onOpenModal: (node: Step) => void
  onToast?: (message: string) => void
}) {
  const spec = specFor(specs, node.type)
  const displayName = nodeDisplayName(draft.plan, node.id, specs)
  const [prevNode, setPrevNode] = useState<Step>(node)
  const [localNode, setLocalNode] = useState<Step>(node)
  const [aliasInput, setAliasInput] = useState(typeof node.label === 'string' ? node.label : '')
  const [validationHint, setValidationHint] = useState('')
  const [editedKind, setEditedKind] = useState<Parameter['kind']>()
  const debounceRef = useRef<number | undefined>(undefined)
  const lastMergeRef = useRef<{ nodeId: string; at: number } | null>(null)
  const draftRef = useRef(draft)

  // 当外部撤销/重做/弹窗应用更新了同节点配置时同步局部状态
  if (prevNode !== node) {
    setPrevNode(node)
    setLocalNode(node)
    setAliasInput(typeof node.label === 'string' ? node.label : '')
  }

  useLayoutEffect(() => {
    draftRef.current = draft
  }, [draft])

  useEffect(() => {
    return () => {
      window.clearTimeout(debounceRef.current)
    }
  }, [])

  const edges = incoming(draft.plan, node.id)
  const first = edges[0]
  const parent = first ? address(first.source, first.source_port) : ''
  const upstream = (edge?: typeof first) =>
    edge
      ? structure(draft.plan, edge.source, datasets, schema, specs, edge.source_port)
      : structure(draft.plan, '', [], {}, specs)
  const s = upstream(first)
  const inputs = {
    main: s,
    ...Object.fromEntries(spec.inputs.map((p) => [p.name, upstream(edges.find((e) => e.target_port === p.name))])),
  }
  const missing = missingPorts(draft.plan, node.id, spec)
  const waitingReason = missing.length
    ? null
    : edges.reduce<string | null>((found, edge) => {
        if (found) return found
        const source = upstream(edge)
        if (!source.columns.length) return '上游结构待确定，请先检查上游节点配置。'
        return incompatibleInputReason(spec, source, edge.target_port)
      }, null)
  const waiting = Boolean(waitingReason)
  const ready = !missing.length && !waiting

  const selectedDataset =
    localNode.type === 'dataset' ? datasets.find((d) => d.id === localNode.config.dataset_id) : undefined

  const effectiveNode =
    ready && !isSource(node) && unconfigured(localNode) ? createNode(spec, node.id, selectedDataset, inputs) : localNode

  const hasOtherPerson = draft.plan.nodes.some(
    (step) =>
      step.id !== node.id &&
      step.type === 'dataset' &&
      datasets.some((d) => d.id === step.config.dataset_id && d.person_related),
  )

  const fields = spec.form.properties
  const hasCodeOrFormula = Object.values(fields).some((f) => f['x-widget'] === 'code' || f['x-widget'] === 'formula')
  const output = results[parent] ?? results[address(node.id, spec.primary)]
  const pivotWarning =
    spec.privacy !== 'display'
      ? undefined
      : !s.grouped
        ? pivotNeedsGrouping
        : output?.rows.length && !output.suppressed && !output.schema_only
          ? pivotIssue(output, s.grouped)
          : undefined

  const kind =
    editedKind ??
    draft.parameters.find((p) => 'parameter' in node.config && node.config.parameter === p.name)?.kind ??
    ('column' in effectiveNode.config && s.measures.includes(effectiveNode.config.column) ? 'number' : 'dimension')

  const commitNode = (candidate: Step, nextKind: Parameter['kind'], debounceMs: number) => {
    if (readOnly) return
    setValidationHint('')
    window.clearTimeout(debounceRef.current)
    const runCommit = () => {
      const latestDraft = draftRef.current
      if ('display' in candidate.config && candidate.config.display === 'pivot' && pivotWarning) {
        setValidationHint('请更改默认展示或调整上游分组。')
        return
      }
      const parameter =
        'parameter' in candidate.config && candidate.config.parameter
          ? { name: candidate.config.parameter, kind: nextKind }
          : undefined
      if (
        parameter &&
        latestDraft.parameters.some((p) => p.name === parameter.name && p.kind !== nextKind) &&
        latestDraft.plan.nodes.some(
          (x) => x.id !== candidate.id && 'parameter' in x.config && x.config.parameter === parameter.name,
        )
      ) {
        setValidationHint('同名参数的类型必须相同')
        return
      }
      const next = updateNode(latestDraft, candidate, parameter)
      if (
        isSource(candidate) &&
        latestDraft.plan.edges.some(
          (edge) =>
            edge.source === candidate.id &&
            !canConnect(
              next.plan,
              {
                source: candidate.id,
                sourceHandle: edge.source_port,
                target: edge.target,
                targetHandle: edge.target_port,
              },
              { specs, datasets, schema: {} },
              edge.id,
            ),
        )
      ) {
        setValidationHint('该数据集不符合下游节点的输入要求，请先断开相关连线。')
        return
      }
      if (isDraftEqual(next, latestDraft)) return
      const now = Date.now()
      const mergeHistory =
        debounceMs > 0 && lastMergeRef.current?.nodeId === candidate.id && now - lastMergeRef.current.at < 1500
      lastMergeRef.current = { nodeId: candidate.id, at: now }
      onCommit(next, { mergeHistory })
    }
    if (debounceMs > 0) {
      debounceRef.current = window.setTimeout(runCommit, debounceMs)
    } else {
      runCommit()
    }
  }

  const nodeIssues = issues.filter((i) => i.node_id === node.id)

  if (isDatabaseInput(node)) {
    return (
      <div className="grid gap-3">
        <p className="text-xs text-muted">
          数据库外表节点需在居中选表弹窗中浏览授权白名单表、查看非涉人样例并生成标准节点。
        </p>
        <Button
          size="sm"
          variant="primary"
          isDisabled={readOnly}
          onPress={() => {
            onOpenModal(node)
          }}
        >
          <Database size={14} aria-hidden />
          打开数据库选表
        </Button>
      </div>
    )
  }

  return (
    <div className="grid min-w-0 gap-3">
      {/* 节点头信息与快捷弹窗入口 */}
      <div className="flex items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-1.5">
          {createElement(iconFor(spec.icon, node.type), {
            size: 14,
            className: 'shrink-0 text-link',
            'aria-hidden': true,
          })}
          <span className="truncate text-xs font-semibold text-foreground" title={displayName}>
            {displayName}
          </span>
        </div>
        <Button
          size="sm"
          variant="ghost"
          className="h-6 shrink-0 gap-1 px-1.5 text-xs"
          onPress={() => {
            onOpenModal(localNode)
          }}
        >
          {hasCodeOrFormula ? <Maximize2 size={12} aria-hidden /> : <SlidersHorizontal size={12} aria-hidden />}
          {hasCodeOrFormula ? '代码工作室' : readOnly ? '弹窗查看' : '完整弹窗'}
        </Button>
      </div>

      {/* 自定义节点别名（Phase 3B） */}
      <label className="grid gap-1 text-xs">
        <span className="font-medium text-muted">节点别名（可选）</span>
        <Input
          aria-label="节点别名"
          placeholder={`默认：${spec.label}`}
          maxLength={40}
          disabled={readOnly}
          value={aliasInput}
          onChange={(e) => {
            const raw = e.target.value
            setAliasInput(raw)
            const trimmed = raw.trim()
            const nextNode: Step = trimmed ? { ...effectiveNode, label: trimmed } : { ...effectiveNode, label: null }
            setLocalNode(nextNode)
            commitNode(nextNode, kind, 400)
          }}
        />
      </label>

      {/* Excel 输入说明与设计期引导 */}
      {node.type === 'excel' && (
        <p className="rounded-md border border-separator/80 bg-surface-secondary/50 p-2 text-xs leading-relaxed text-muted">
          直接选择本地 .xlsx / .csv / .tsv
          文件，自动识别中英文字段名、多行表头与合并单元格，无需绑定模板或部门列。文件仅暂存于浏览器内存，服务端零落盘。
        </p>
      )}

      {isOrgMatchNode(node) && <OrgMatchNotice config={effectiveNode.config} />}

      {spec.deprecated && (
        <p
          role="status"
          className="rounded-md border border-warning/40 bg-warning-soft/40 p-2 text-xs text-warning-soft-foreground"
        >
          该节点已弃用。{spec.deprecated_message}
        </p>
      )}

      {missing.length > 0 && (
        <p role="status" className="rounded-md bg-surface-secondary/70 p-2 text-xs text-muted">
          {missing.some((p) => p.multiple)
            ? '请先连接至少两张追加表。'
            : `请先连接${missing.map((p) => `「${p.label}」`).join('、')}端口。`}
        </p>
      )}

      {waitingReason && (
        <p
          role="status"
          data-testid="inspector-upstream-waiting"
          className="rounded-md border border-warning/40 bg-warning-soft/40 p-2 text-xs text-warning-soft-foreground"
        >
          {waitingReason}
        </p>
      )}

      {validationHint && (
        <p role="alert" className="rounded-md border border-danger/40 bg-danger-soft/30 p-2 text-xs text-danger">
          {validationHint}
        </p>
      )}

      {nodeIssues
        .filter((i) => !['pending_config', 'required_input', 'union_inputs'].includes(i.code))
        .map((i) => (
          <p key={`${i.code}-${i.port ?? ''}-${i.field ?? ''}`} className="text-xs text-danger">
            {issueMessage(i)}
          </p>
        ))}

      {/* 上游端口连接管理 */}
      {spec.inputs.flatMap((port) => {
        const linked = edges.filter((e) => e.target_port === port.name)
        const slots = port.multiple ? [...linked, ...(readOnly ? [] : [undefined])] : [linked[0]]
        return slots.map((edge, index) => {
          const label = port.multiple
            ? `追加表 ${formatNumber(index + 1)}`
            : spec.inputs.length > 1
              ? port.label
              : '上游节点'
          const options = draft.plan.nodes.flatMap((step) => {
            const from = specFor(specs, step.type)
            const stepName = nodeDisplayName(draft.plan, step.id, specs)
            const dsName =
              step.type === 'dataset' ? datasets.find((d) => d.id === step.config.dataset_id)?.name : undefined
            const excelCount = step.type === 'excel' ? Object.keys(excelColumnsOf(step) ?? {}).length : 0
            const displayTitle =
              step.type === 'excel'
                ? excelCount > 0
                  ? `${stepName}（${formatNumber(excelCount)} 列）`
                  : `${stepName}（待选文件）`
                : isSource(step)
                  ? dsName
                    ? `${dsName}（${stepName}）`
                    : `${stepName}（未选）`
                  : stepName
            return from.outputs
              .filter(
                (p) =>
                  (edge?.source === step.id && edge.source_port === p.name) ||
                  canConnect(
                    draft.plan,
                    { source: step.id, sourceHandle: p.name, target: node.id, targetHandle: port.name },
                    { datasets, schema, specs },
                    edge?.id,
                  ),
              )
              .map((p) => ({
                value: address(step.id, p.name),
                label: `${displayTitle} · ${p.label}`,
              }))
          })
          if (port.multiple && !edge && linked.length >= 2 && !options.length) return null
          return (
            <ProSelect
              key={edge?.id ?? `${port.name}-${String(index)}`}
              label={label}
              searchable
              disabled={readOnly}
              placeholder="选择上游节点"
              value={edge ? address(edge.source, edge.source_port) : ''}
              options={edge ? [{ value: '', label: '断开连线' }, ...options] : options}
              onChange={(value) => {
                if (!value) {
                  if (edge) onCommit({ ...draft, plan: disconnect(draft.plan, edge.id) })
                  return
                }
                const [source, sourceHandle] = value.split(':')
                if (!source || !sourceHandle) return
                onCommit({
                  ...draft,
                  plan: connect(
                    draft.plan,
                    { source, sourceHandle, target: node.id, targetHandle: port.name },
                    edge?.id,
                  ),
                })
              }}
            />
          )
        })
      })}

      {/* 可搜索上游字段胶囊 */}
      {ready && parent && spec.inputs.length === 1 && s.columns.length > 0 && (
        <UpstreamFieldPills
          columns={s.columns}
          types={s.types}
          measures={s.measures}
          onCopy={(col) => {
            if (typeof navigator !== 'undefined' && typeof navigator.clipboard.writeText === 'function') {
              void navigator.clipboard.writeText(col).catch(() => undefined)
            }
            onToast?.(`已复制字段名「${col}」`)
          }}
        />
      )}

      {/* 核心配置表单（实时防抖落草稿，无弹窗打断）；子流程节点在连线前即可展开查看内部步骤与端口 */}
      {(ready || effectiveNode.type === 'subflow') && !(readOnly && unconfigured(node)) && (
        <div className="grid min-w-0 grid-cols-1 gap-3">
          {effectiveNode.type === 'standardize' ? (
            <StandardizeNodeEditor
              config={effectiveNode.config}
              upstream={s}
              projectId={projectId}
              readOnly={readOnly}
              initialRuleSets={initialRuleSets}
              onChange={(config) => {
                const nextNode = { ...effectiveNode, config } as Step
                setLocalNode(nextNode)
                commitNode(nextNode, kind, 250)
              }}
            />
          ) : effectiveNode.type === 'subflow' ? (
            <SubflowNodeInspectorEditor
              config={effectiveNode.config}
              upstream={s}
              specs={specs}
              readOnly={readOnly}
              onOpenSubflowPicker={
                onOpenSubflowPicker
                  ? () => {
                      onOpenSubflowPicker(effectiveNode.id)
                    }
                  : undefined
              }
              onChange={(config) => {
                const nextNode = { ...effectiveNode, config } as Step
                setLocalNode(nextNode)
                commitNode(nextNode, kind, 0)
              }}
            />
          ) : isPhase3MlNode(effectiveNode) ? (
            <Phase3MlNodeEditor
              node={effectiveNode}
              upstream={s}
              readOnly={readOnly}
              onChange={(nextNode) => {
                setLocalNode(nextNode)
                commitNode(nextNode, kind, 250)
              }}
            />
          ) : (
            <SchemaForm
              spec={spec}
              fields={fields}
              values={{ ...effectiveNode.config }}
              invalidFields={nodeIssues.flatMap((i) => (i.field ? [i.field] : []))}
              inputs={inputs}
              dataset={selectedDataset}
              datasetOptions={datasets.filter((d) => !d.person_related || (node.type !== 'excel' && !hasOtherPerson))}
              kind={kind}
              setKind={(nextKind) => {
                setEditedKind(nextKind)
                commitNode(effectiveNode, nextKind, 0)
              }}
              change={(config) => {
                const nextNode = { ...effectiveNode, config } as Step
                setLocalNode(nextNode)
                commitNode(nextNode, kind, 350)
              }}
              readOnly={readOnly}
              pivotWarning={pivotWarning}
              formulaFunctions={formulaFunctions}
              onExpandCode={
                hasCodeOrFormula
                  ? () => {
                      onOpenModal(effectiveNode)
                    }
                  : undefined
              }
            />
          )}
        </div>
      )}

      {readOnly && unconfigured(node) && <p className="text-xs text-muted">该节点尚未配置。</p>}
      {ready && pivotWarning && <p className="text-xs text-muted">{pivotWarning}</p>}

      {/* Excel 输入设计期本地测试文件（仅当前页内存，支持改下游后自动重检实时预览） */}
      {node.type === 'excel' && excelSession && (
        <section
          aria-label="本地测试文件"
          className="grid gap-2 rounded-md border border-separator bg-surface-secondary/40 p-2.5 text-xs"
        >
          <div className="flex items-center justify-between gap-2">
            <span className="flex items-center gap-1 font-medium text-foreground">
              <FileSpreadsheet size={13} className="shrink-0 text-link" aria-hidden />
              本地表格文件（仅本页内存）
            </span>
          </div>
          {(() => {
            const activeFile = excelSession.cachedFiles[node.id]
            if (!activeFile) {
              return (
                <>
                  <p className="text-[11px] leading-relaxed text-muted">
                    挂载本地 .xlsx / .csv / .tsv 文件后，自动写入列结构并支持修改下游节点后实时预览。
                  </p>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Button
                      size="sm"
                      variant="primary"
                      onPress={() => {
                        void excelSession.onConfigure(node.id)
                      }}
                    >
                      <FileSpreadsheet size={13} aria-hidden />
                      选择表格文件 (.xlsx / .csv)
                    </Button>
                    {excelSession.onOpenManualTable && (
                      <Button
                        size="sm"
                        variant="outline"
                        onPress={() => {
                          excelSession.onOpenManualTable?.(node.id)
                        }}
                      >
                        手工建表 / 粘贴
                      </Button>
                    )}
                  </div>
                </>
              )
            }
            const headerLabel =
              activeFile.headerEnd > activeFile.header
                ? `第 ${formatNumber(activeFile.header)}~${formatNumber(activeFile.headerEnd)} 行`
                : `第 ${formatNumber(activeFile.header)} 行`
            return (
              <>
                <div className="grid gap-0.5 rounded-sm border border-separator/80 bg-surface p-2">
                  <ProStatusDot tone="success" label="已挂载本页表格文件" />
                  <span className="truncate font-medium text-foreground" title={activeFile.file.name}>
                    {activeFile.file.name}
                  </span>
                  <span className="text-[11px] text-muted tabular-nums">
                    工作表「{activeFile.sheet}」· 表头{headerLabel} · 保留{' '}
                    {formatNumber(activeFile.selectedColumns.length)} 列
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  {excelSession.onPreview && (
                    <Button
                      size="sm"
                      variant="primary"
                      onPress={() => {
                        excelSession.onPreview?.(node.id)
                      }}
                    >
                      <Eye size={12} aria-hidden />
                      预览此节点
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant="outline"
                    onPress={() => {
                      void excelSession.onConfigure(node.id)
                    }}
                  >
                    更换 / 调表头
                  </Button>
                  {excelSession.onOpenManualTable && (
                    <Button
                      size="sm"
                      variant="outline"
                      onPress={() => {
                        excelSession.onOpenManualTable?.(node.id)
                      }}
                    >
                      手工建表 / 粘贴
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label="清除测试文件"
                    onPress={() => {
                      excelSession.onClear(node.id)
                    }}
                  >
                    <Trash2 size={12} aria-hidden />
                    清除
                  </Button>
                </div>
              </>
            )
          })()}
        </section>
      )}
    </div>
  )
}

export function NodeInspector({
  saved,
  specs,
  formulaFunctions,
  draft,
  datasets,
  schema,
  results,
  issues,
  editable,
  busy,
  activeTab,
  onTabChange,
  hidden = false,
  panelWidth,
  aiPanel,
  commentsPanel,
  unresolvedCommentCount = 0,
  comparisonActive = false,
  runs,
  runsLoading = false,
  onRefreshRuns,
  excelSession,
  projectId,
  initialRuleSets,
  onOpenSubflowPicker,
  onCommit,
  onOpenModal,
  onLocateNode,
  onCollapse,
  onToast,
}: NodeInspectorProps) {
  const [internalTab, setInternalTab] = useState<InspectorTab>('props')
  const tab = activeTab ?? internalTab
  const setTab = (next: InspectorTab) => {
    setInternalTab(next)
    onTabChange?.(next)
  }
  const selectedNode = useMemo(
    () => (draft.selected ? draft.plan.nodes.find((n) => n.id === draft.selected) : undefined),
    [draft.plan.nodes, draft.selected],
  )
  const sources = useMemo(() => draft.plan.nodes.filter(isSource), [draft.plan.nodes])

  return (
    <aside
      id="canvas-inspector"
      aria-label="节点属性面板"
      hidden={hidden}
      style={panelWidth != null ? ({ '--canvas-right-width': `${String(panelWidth)}px` } as CSSProperties) : undefined}
      className={`${hidden ? 'hidden' : 'flex'} max-h-[55dvh] min-h-0 w-full shrink-0 flex-col overflow-hidden border-t border-separator bg-surface @min-[640px]:max-h-none @min-[640px]:w-(--canvas-right-width,340px) @min-[640px]:border-s @min-[640px]:border-t-0`}
    >
      <div className="flex h-9 shrink-0 items-center justify-between gap-2 border-b border-separator px-2.5">
        <Tabs
          aria-label="属性面板页签"
          selectedKey={tab}
          onSelectionChange={(key) => {
            if (key === 'props' || key === 'ai' || key === 'comments' || key === 'problems') setTab(key)
          }}
        >
          <Tabs.ListContainer>
            <Tabs.List aria-label="右侧面板视图" className="w-fit">
              <Tabs.Tab id="props" className="h-7 px-2 text-xs whitespace-nowrap">
                属性
                <Tabs.Indicator />
              </Tabs.Tab>
              {aiPanel !== undefined && (
                <Tabs.Tab id="ai" className="h-7 gap-1 px-2 text-xs whitespace-nowrap">
                  <Sparkles size={12} className="text-link" aria-hidden />
                  AI
                  <Tabs.Indicator />
                </Tabs.Tab>
              )}
              {commentsPanel !== undefined && (
                <Tabs.Tab id="comments" className="h-7 gap-1 px-2 text-xs whitespace-nowrap">
                  <MessageSquare size={12} className="text-muted" aria-hidden />
                  评论
                  {unresolvedCommentCount > 0 && (
                    <Chip size="sm" variant="soft" color="warning" className="h-4 px-1 text-[10px] tabular-nums">
                      {formatNumber(unresolvedCommentCount)}
                    </Chip>
                  )}
                  <Tabs.Indicator />
                </Tabs.Tab>
              )}
              <Tabs.Tab id="problems" className="h-7 gap-1 px-2 text-xs whitespace-nowrap">
                问题
                {issues.length > 0 && (
                  <Chip size="sm" variant="soft" color="warning" className="h-4 px-1 text-[10px] tabular-nums">
                    {formatNumber(issues.length)}
                  </Chip>
                )}
                <Tabs.Indicator />
              </Tabs.Tab>
            </Tabs.List>
          </Tabs.ListContainer>
        </Tabs>

        <Button
          size="sm"
          variant="ghost"
          isIconOnly
          className="size-6 min-w-6"
          aria-label="收起属性面板"
          onPress={onCollapse}
        >
          <PanelRightClose size={14} aria-hidden />
        </Button>
      </div>

      {/* AI 页签保持挂载不丢失对话与提案状态，仅通过显示态切换 */}
      {aiPanel !== undefined && (
        <section
          aria-label="分析对话"
          className={tab === 'ai' ? 'flex min-h-0 flex-1 flex-col gap-2.5 overflow-hidden p-3' : 'hidden'}
        >
          {aiPanel}
        </section>
      )}

      {/* 评论页签保持挂载，便于实时更新未解决评论数徽标 */}
      {commentsPanel !== undefined && (
        <div className={tab === 'comments' ? 'flex min-h-0 flex-1 flex-col overflow-hidden p-3' : 'hidden'}>
          {commentsPanel}
        </div>
      )}

      {tab !== 'ai' && tab !== 'comments' && (
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain p-3">
          {tab === 'problems' ? (
            issues.length === 0 ? (
              <p className="py-6 text-center text-xs text-muted">当前画布暂无校验问题。</p>
            ) : (
              <ul className="grid gap-1.5" aria-label="画布校验问题列表">
                {issues.map((issue, idx) => (
                  <li key={`${issue.code}-${issue.node_id ?? ''}-${String(idx)}`}>
                    <button
                      type="button"
                      onClick={() => {
                        if (issue.node_id) {
                          onLocateNode(issue.node_id)
                          setTab('props')
                        }
                      }}
                      className="flex w-full items-start gap-2 rounded-md border border-warning/30 bg-warning-soft/20 p-2 text-start text-xs text-foreground transition-colors hover:bg-warning-soft/40 motion-reduce:transition-none"
                    >
                      <AlertTriangle size={13} className="mt-0.5 shrink-0 text-warning-soft-foreground" aria-hidden />
                      <span className="min-w-0 flex-1 break-words">{describeIssue(draft.plan, specs, issue)}</span>
                    </button>
                  </li>
                ))}
              </ul>
            )
          ) : comparisonActive ? (
            <div className="grid gap-2 py-6 text-center text-xs text-muted">
              <p>正在预览提案差异，返回草稿后可继续编辑节点属性。</p>
              {aiPanel !== undefined && (
                <div className="flex justify-center">
                  <Button
                    size="sm"
                    variant="outline"
                    onPress={() => {
                      setTab('ai')
                    }}
                  >
                    切至 AI 页签处理提案
                  </Button>
                </div>
              )}
            </div>
          ) : selectedNode ? (
            <SelectedNodeBody
              key={selectedNode.id}
              node={selectedNode}
              specs={specs}
              formulaFunctions={formulaFunctions}
              draft={draft}
              datasets={datasets}
              schema={schema}
              results={results}
              issues={issues}
              readOnly={!editable || busy}
              excelSession={excelSession}
              projectId={projectId ?? saved?.project_id}
              initialRuleSets={initialRuleSets}
              onOpenSubflowPicker={onOpenSubflowPicker}
              onCommit={onCommit}
              onOpenModal={onOpenModal}
              onToast={onToast}
            />
          ) : (
            <div className="grid gap-3 text-xs">
              <div className="grid gap-1">
                <h2 className="text-xs font-semibold text-foreground">{saved?.name ?? '未保存的新画布'}</h2>
                <p className="text-muted">单击画布上的任意节点即可在此直接编辑配置，无需弹窗打断画布视野。</p>
              </div>

              <div className="grid grid-cols-3 gap-2">
                <div className="rounded-md border border-separator bg-surface-secondary/40 p-2">
                  <div className="text-[11px] text-muted">节点</div>
                  <div className="mt-0.5 text-base font-semibold text-foreground tabular-nums">
                    {formatNumber(draft.plan.nodes.length)}
                  </div>
                </div>
                <div className="rounded-md border border-separator bg-surface-secondary/40 p-2">
                  <div className="text-[11px] text-muted">连线</div>
                  <div className="mt-0.5 text-base font-semibold text-foreground tabular-nums">
                    {formatNumber(draft.plan.edges.length)}
                  </div>
                </div>
                <div className="rounded-md border border-separator bg-surface-secondary/40 p-2">
                  <div className="text-[11px] text-muted">参数</div>
                  <div className="mt-0.5 text-base font-semibold text-foreground tabular-nums">
                    {formatNumber(draft.parameters.length)}
                  </div>
                </div>
              </div>

              {sources.length > 0 && (
                <div className="grid gap-1.5">
                  <h3 className="font-medium text-muted">数据来源</h3>
                  <div className="grid gap-1">
                    {sources.map((entry) => {
                      const ds =
                        entry.type === 'dataset' ? datasets.find((d) => d.id === entry.config.dataset_id) : undefined
                      const excelCount = entry.type === 'excel' ? Object.keys(excelColumnsOf(entry) ?? {}).length : 0
                      const sourceSummary =
                        entry.type === 'excel'
                          ? excelCount > 0
                            ? `本地表格 · ${formatNumber(excelCount)} 列`
                            : '待选文件'
                          : (ds?.name ?? '待选')
                      return (
                        <button
                          key={entry.id}
                          type="button"
                          onClick={() => {
                            onLocateNode(entry.id)
                          }}
                          className="flex items-center justify-between gap-2 rounded-md border border-separator px-2 py-1.5 text-start hover:bg-surface-secondary"
                        >
                          <span className="truncate font-medium text-foreground">
                            {nodeDisplayName(draft.plan, entry.id, specs)}
                          </span>
                          <span className="shrink-0 text-[11px] text-muted">{sourceSummary}</span>
                        </button>
                      )
                    })}
                  </div>
                </div>
              )}

              {draft.parameters.length > 0 && (
                <div className="grid gap-1.5">
                  <h3 className="font-medium text-muted">配方参数</h3>
                  <div className="flex flex-wrap gap-1.5">
                    {draft.parameters.map((param) => (
                      <Chip key={param.name} size="sm" variant="soft" color="default">
                        {param.name} · {parameterLabels[param.kind]}
                      </Chip>
                    ))}
                  </div>
                </div>
              )}

              {(draft.plan.groups?.length ?? 0) > 0 && (
                <div className="grid gap-1.5">
                  <h3 className="font-medium text-muted">
                    节点组（{formatNumber(draft.plan.groups?.length ?? 0)} 组）
                  </h3>
                  <ul className="grid gap-1">
                    {(draft.plan.groups ?? []).map((group) => (
                      <li
                        key={group.id}
                        className="flex items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary/30 px-2 py-1.5"
                      >
                        <div className="min-w-0">
                          <div className="truncate font-medium text-foreground">{group.label}</div>
                          <div className="text-[11px] text-muted tabular-nums">
                            {formatNumber(group.node_ids?.length ?? 0)} 个节点 · {group.collapsed ? '已折叠' : '已展开'}
                          </div>
                        </div>
                        {editable && !busy && (
                          <div className="flex shrink-0 items-center gap-1">
                            <Button
                              size="sm"
                              variant="ghost"
                              className="h-6 px-1.5 text-[11px]"
                              onPress={() => {
                                onCommit(toggleNodeGroupCollapsed(draft, group.id))
                              }}
                            >
                              {group.collapsed ? '展开' : '折叠'}
                            </Button>
                            <Button
                              size="sm"
                              variant="ghost"
                              className="h-6 px-1.5 text-[11px] text-danger"
                              onPress={() => {
                                onCommit(ungroupNodes(draft, group.id))
                              }}
                            >
                              解散
                            </Button>
                          </div>
                        )}
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              {saved && (
                <section aria-label="本人近期运行记录" className="grid gap-1.5 border-t border-separator pt-3">
                  <div className="flex items-center justify-between gap-2">
                    <h3 className="flex items-center gap-1 font-medium text-muted">
                      <Clock size={12} aria-hidden />
                      本人近期运行记录
                    </h3>
                    {onRefreshRuns && (
                      <Button
                        size="sm"
                        variant="ghost"
                        isIconOnly
                        className="size-6 min-w-6"
                        aria-label="刷新运行记录"
                        isDisabled={runsLoading}
                        onPress={onRefreshRuns}
                      >
                        <RefreshCw size={12} className={runsLoading ? 'animate-spin' : ''} aria-hidden />
                      </Button>
                    )}
                  </div>
                  {runsLoading && (!runs || runs.length === 0) ? (
                    <p className="text-[11px] text-muted">正在加载运行记录…</p>
                  ) : !runs || runs.length === 0 ? (
                    <p className="text-[11px] text-muted">暂无本人运行记录。执行正式画布后将在此显示耗时与状态。</p>
                  ) : (
                    <ul className="grid gap-1">
                      {runs.map((item) => {
                        const tone =
                          item.state === 'succeeded' ? 'success' : item.state === 'failed' ? 'danger' : 'warning'
                        const label = item.state === 'succeeded' ? '成功' : item.state === 'failed' ? '失败' : '已取消'
                        return (
                          <li
                            key={item.run_id}
                            className="flex flex-col gap-0.5 rounded-md border border-separator/80 bg-surface-secondary/30 px-2 py-1.5"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <ProStatusDot tone={tone} label={label} />
                              <span className="font-mono text-[11px] text-muted tabular-nums">
                                {formatNumber(item.duration_ms)} ms
                              </span>
                            </div>
                            <div className="flex items-center justify-between gap-2 text-[11px] text-muted">
                              <span className="tabular-nums">{formatDateTimeMinute(item.occurred_at)}</span>
                              {item.error_code ? (
                                <span className="truncate font-mono text-danger" title={item.error_code}>
                                  {item.error_code}
                                </span>
                              ) : item.is_recipe ? (
                                <span>配方</span>
                              ) : null}
                            </div>
                          </li>
                        )
                      })}
                    </ul>
                  )}
                </section>
              )}
            </div>
          )}
        </div>
      )}
    </aside>
  )
}
