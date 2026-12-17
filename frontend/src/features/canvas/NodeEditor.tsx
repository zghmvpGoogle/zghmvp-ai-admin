import { lazy, Suspense, useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { AssistantProps } from '@/features/ai/components/AnalysisChatPanel'
import { ProposalReceiptRejectedError, type PendingNodeProposal } from '@/features/ai/components/ProposalCard'
import { Button, Input } from '@heroui/react'
import { useController, useForm } from 'react-hook-form'
import { formatNumber } from '@/lib/format'
import { DiagnosticErrorCode, type DatasetItem, type FormulaFunctionSpec, type Parameter } from '@/api/generated/model'
import { pivotIssue, pivotNeedsGrouping } from '@/components/charts/PivotTable'
import { ProSelect } from '@/components/common/ProSelect'
import { DatabaseInput, DatabaseFields } from './DatabaseInput'
import { Dialog } from './Dialogs'
import { OrgMatchNotice } from './OrgMatchNotice'
import { StandardizeNodeEditor, SubflowNodeInspectorEditor } from './Phase2NodeEditors'
import { isPhase3MlNode, Phase3MlNodeEditor } from './Phase3NodeEditors'
import { SchemaForm } from './SchemaForm'
import {
  createNode,
  databaseInput,
  formatDataType,
  incompatibleInputReason,
  isOrgMatchNode,
  specFor,
  type Catalogue,
} from './schema'
import {
  canConnect,
  isDraftEqual,
  isSource,
  connect,
  issueMessage,
  nodeDisplayName,
  address,
  disconnect,
  incoming,
  missingPorts,
  unconfigured,
  type Issue,
  structure,
  updateNode,
  type Draft,
  type Step,
  type Results,
} from './model'

const NodeAssistant = lazy(async () => ({
  default: (await import('@/features/ai/components/AnalysisChatPanel')).NodeAssistant,
}))

interface Props {
  assistant?: AssistantProps
  specs: Catalogue
  draft: Draft
  initial: Step
  dataset?: DatasetItem
  datasets: DatasetItem[]
  schema: Results
  results: Results
  isStale?: boolean
  close: () => void
  apply: (next: Draft, proposal?: string, options?: { keepOpen?: boolean }) => void
  readOnly: boolean
  pending: boolean
  issues: Issue[]
  formulaFunctions?: readonly FormulaFunctionSpec[]
}

function inferDiagnosticCode(kind: 'sql' | 'python' | 'formula', issues: readonly Issue[]): DiagnosticErrorCode {
  for (const item of issues) {
    if (item.code === 'person_needs_aggregate') {
      if (kind === 'sql') return DiagnosticErrorCode.sql_person_reduction_required
      if (kind === 'python') return DiagnosticErrorCode.python_person_reduction_required
    }
    if (item.code === 'unknown_column') {
      if (kind === 'sql') return DiagnosticErrorCode.sql_unknown_column
      if (kind === 'formula') return DiagnosticErrorCode.formula_unknown_column
    }
    if (item.code === 'type_mismatch' && kind === 'formula') {
      return DiagnosticErrorCode.formula_type_error
    }
  }
  if (kind === 'sql') return DiagnosticErrorCode.sql_syntax_error
  if (kind === 'python') return DiagnosticErrorCode.python_syntax_error
  return DiagnosticErrorCode.formula_syntax_error
}
export function NodeEditor(props: Props) {
  const displayName = nodeDisplayName(props.draft.plan, props.initial.id, props.specs)
  if (props.readOnly && unconfigured(props.initial)) {
    return (
      <Dialog title={`查看 ${displayName}`} close={props.close}>
        <p role="status">该节点尚未配置。</p>
      </Dialog>
    )
  }
  if (specFor(props.specs, props.initial.type).type === databaseInput) return <DatabaseInput {...props} />
  return <NodeForm {...props} />
}

function NodeForm({
  assistant,
  specs,
  draft,
  initial,
  dataset,
  datasets,
  schema,
  results,
  isStale = false,
  apply,
  close,
  readOnly,
  pending,
  issues,
  formulaFunctions,
}: Props) {
  const original = incoming(draft.plan, initial.id)[0]
  const spec = specFor(specs, initial.type)
  const displayName = nodeDisplayName(draft.plan, initial.id, specs)
  const [plan, setPlan] = useState(draft.plan)
  const missing = missingPorts(plan, initial.id, spec)
  const edges = incoming(plan, initial.id)
  const first = edges[0]
  const parent = first ? address(first.source, first.source_port) : ''
  const upstream = (edge?: typeof first) =>
    edge ? structure(plan, edge.source, datasets, schema, specs, edge.source_port) : structure(plan, '', [], {}, specs)
  const s = upstream(first)
  const inputs = {
    main: s,
    ...Object.fromEntries(spec.inputs.map((p) => [p.name, upstream(edges.find((e) => e.target_port === p.name))])),
  }
  const { control } = useForm<{ node: Step }>({ defaultValues: { node: initial } })
  const { field } = useController({ control, name: 'node' })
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
  // 首次配置按当前端口推导默认值。手动编辑后保留输入，不让异步结构更新覆盖它。
  const n =
    ready && !isSource(initial) && unconfigured(field.value)
      ? createNode(spec, initial.id, dataset, inputs)
      : field.value
  const selectedDataset = n.type === 'dataset' ? datasets.find((d) => d.id === n.config.dataset_id) : dataset
  const hasOtherPerson = plan.nodes.some(
    (step) =>
      step.id !== n.id &&
      step.type === 'dataset' &&
      datasets.some((d) => d.id === step.config.dataset_id && d.person_related),
  )
  const fields = spec.form.properties
  const code = Object.values(fields).some((f) => f['x-widget'] === 'code')
  const output =
    results[parent] ??
    (original && parent === address(original.source, original.source_port)
      ? results[address(n.id, spec.primary)]
      : undefined)
  const hasFreshUpstreamOutput = Boolean(
    output && !isStale && output.rows.length > 0 && !output.suppressed && !output.schema_only,
  )
  const pivotWarning =
    spec.privacy !== 'display'
      ? undefined
      : !s.grouped
        ? pivotNeedsGrouping
        : hasFreshUpstreamOutput && output
          ? pivotIssue(output, s.grouped)
          : undefined
  const pivotStaleHint =
    spec.privacy === 'display' &&
    s.grouped &&
    !pivotWarning &&
    !hasFreshUpstreamOutput &&
    ('display' in n.config ? n.config.display === 'pivot' : false)
      ? '上游结果尚未运行或已过期，透视表重复键核验将在重新运行后执行。'
      : undefined
  const [editedKind, setKind] = useState<Parameter['kind']>()
  const kind =
    editedKind ??
    draft.parameters.find((p) => 'parameter' in initial.config && initial.config.parameter === p.name)?.kind ??
    ('column' in n.config && s.measures.includes(n.config.column) ? 'number' : 'dimension')
  const [error, fail] = useState('')
  const [assisting, assist] = useState(false)
  const [proposalId, setProposalId] = useState<string>()
  const [pendingProposal, setPendingProposal] = useState<PendingNodeProposal>()
  const [receiptFailed, setReceiptFailed] = useState(false)
  const [confirmingReceipt, setConfirmingReceipt] = useState(false)
  const pendingProposalRef = useRef<PendingNodeProposal | undefined>(undefined)
  const committedProposalRef = useRef(false)
  const appliedRevisionRef = useRef<string | undefined>(undefined)
  const mountedRef = useRef(true)
  const verifyAbortRef = useRef<AbortController | undefined>(undefined)
  const latestStoreRef = useRef(assistant?.editor.store)
  useLayoutEffect(() => {
    pendingProposalRef.current = pendingProposal
    latestStoreRef.current = assistant?.editor.store
  }, [pendingProposal, assistant?.editor.store])

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      verifyAbortRef.current?.abort()
      verifyAbortRef.current = undefined
      if (pendingProposalRef.current && !committedProposalRef.current) {
        void pendingProposalRef.current.cancel().catch(() => undefined)
      }
    }
  }, [])

  const handleClose = () => {
    verifyAbortRef.current?.abort()
    verifyAbortRef.current = undefined
    const active = pendingProposalRef.current
    if (active && !committedProposalRef.current) {
      pendingProposalRef.current = undefined
      setPendingProposal(undefined)
      void active.cancel().catch(() => undefined)
    }
    close()
  }

  const snapshot = (parameter?: Parameter) => {
    const next = updateNode(draft, n, parameter)
    next.plan.edges = plan.edges
    return next
  }

  const sendProposalReceipt = async (proposal: PendingNodeProposal) => {
    setConfirmingReceipt(true)
    setReceiptFailed(false)
    fail('')
    try {
      await proposal.confirm()
      pendingProposalRef.current = undefined
      appliedRevisionRef.current = undefined
      setPendingProposal(undefined)
      close()
    } catch (caught) {
      if (caught instanceof ProposalReceiptRejectedError) {
        const store = assistant?.editor.store
        if (store) {
          const state = store.getState()
          if (
            appliedRevisionRef.current &&
            state.proposalId === proposal.proposalId &&
            state.revision === appliedRevisionRef.current &&
            !state.comparison
          ) {
            state.undo()
            store.setState({ future: [] })
          } else if (state.proposalId === proposal.proposalId) {
            store.setState({ proposalId: undefined })
          }
        }
        pendingProposalRef.current = undefined
        appliedRevisionRef.current = undefined
        committedProposalRef.current = false
        setPendingProposal(undefined)
        setProposalId(undefined)
        setReceiptFailed(false)
        fail(caught.message)
      } else {
        setReceiptFailed(true)
        fail('配置已写入草稿，但确认回执发送失败，请点击「补交回执」重试。')
      }
    } finally {
      setConfirmingReceipt(false)
    }
  }

  const submit = () => {
    if (receiptFailed && pendingProposal) {
      void sendProposalReceipt(pendingProposal)
      return
    }
    if ('display' in n.config && n.config.display === 'pivot' && pivotWarning) {
      fail('请更改默认展示或调整上游分组。')
      return
    }
    const parameter = 'parameter' in n.config && n.config.parameter ? { name: n.config.parameter, kind } : undefined
    if (
      parameter &&
      draft.parameters.some((p) => p.name === parameter.name && p.kind !== kind) &&
      draft.plan.nodes.some((x) => x.id !== n.id && 'parameter' in x.config && x.config.parameter === parameter.name)
    ) {
      fail('同名参数的类型必须相同')
      return
    }
    const next = snapshot(parameter)
    if (
      isSource(n) &&
      plan.edges.some(
        (edge) =>
          edge.source === n.id &&
          !canConnect(
            next.plan,
            {
              source: n.id,
              sourceHandle: edge.source_port,
              target: edge.target,
              targetHandle: edge.target_port,
            },
            { specs, datasets, schema: {} },
            edge.id,
          ),
      )
    ) {
      fail('该数据集不符合下游节点的输入要求，请先断开相关连线。')
      return
    }
    // 无任何配置或连线变更时直接关闭，不写入位置、不产生假脏状态与多余撤销记录。
    if (!pendingProposal && !proposalId && isDraftEqual(next, draft)) {
      close()
      return
    }
    if (pendingProposal) {
      const activeProposal = pendingProposal
      const commitAndSendReceipt = () => {
        committedProposalRef.current = true
        apply(next, proposalId, { keepOpen: true })
        appliedRevisionRef.current = assistant?.editor.store.getState().revision
        void sendProposalReceipt(activeProposal)
      }
      const verifyProposal = activeProposal.verify
      if (verifyProposal) {
        verifyAbortRef.current?.abort()
        const verifyController = new AbortController()
        verifyAbortRef.current = verifyController
        const preVerifyStore = latestStoreRef.current
        const preVerifyRevision = preVerifyStore?.getState().revision
        void (async () => {
          setConfirmingReceipt(true)
          fail('')
          let check: { valid: boolean; reason?: string }
          try {
            check = await verifyProposal(verifyController.signal)
          } catch {
            if (
              !mountedRef.current ||
              verifyController.signal.aborted ||
              pendingProposalRef.current !== activeProposal
            ) {
              return
            }
            setConfirmingReceipt(false)
            fail('应用前复核提案状态失败，请稍后重试。')
            return
          }
          if (verifyAbortRef.current === verifyController) {
            verifyAbortRef.current = undefined
          }
          if (!mountedRef.current || verifyController.signal.aborted || pendingProposalRef.current !== activeProposal) {
            return
          }
          const liveStore = latestStoreRef.current
          if (preVerifyStore && liveStore !== preVerifyStore) {
            pendingProposalRef.current = undefined
            appliedRevisionRef.current = undefined
            committedProposalRef.current = false
            setPendingProposal(undefined)
            setProposalId(undefined)
            setReceiptFailed(false)
            setConfirmingReceipt(false)
            fail('当前画布已切换，已阻止迟到的旧提案写入。')
            return
          }
          if (
            preVerifyStore &&
            preVerifyRevision !== undefined &&
            preVerifyStore.getState().revision !== preVerifyRevision
          ) {
            pendingProposalRef.current = undefined
            appliedRevisionRef.current = undefined
            committedProposalRef.current = false
            setPendingProposal(undefined)
            setProposalId(undefined)
            setReceiptFailed(false)
            setConfirmingReceipt(false)
            fail('等待核验期间画布草稿已发生新编辑，已阻止旧提案覆盖后来编辑，请重新核对。')
            return
          }
          if (!check.valid) {
            pendingProposalRef.current = undefined
            appliedRevisionRef.current = undefined
            committedProposalRef.current = false
            setPendingProposal(undefined)
            setProposalId(undefined)
            setReceiptFailed(false)
            setConfirmingReceipt(false)
            fail(check.reason ?? '原 AI 提案已失效或授权已变更，未应用为有效确认，请重新起草。')
            return
          }
          setConfirmingReceipt(false)
          commitAndSendReceipt()
        })()
        return
      }
      commitAndSendReceipt()
      return
    }
    apply(next, proposalId)
  }
  return (
    <Dialog
      title={`${readOnly ? '查看' : '配置'} ${displayName}`}
      disabled={
        confirmingReceipt ||
        (n.type === 'dataset'
          ? !selectedDataset
          : n.type === 'excel'
            ? unconfigured(n)
            : !ready && unconfigured(initial))
      }
      busy={confirmingReceipt}
      close={handleClose}
      submit={submit}
      error={error}
      action={readOnly ? undefined : receiptFailed ? '补交回执' : '应用'}
      large={
        code || (n.type === 'dataset' && (selectedDataset?.kind === 'external' || selectedDataset?.kind === 'file'))
      }
    >
      {spec.deprecated && (
        <p
          role="status"
          className="rounded-md border border-warning/40 bg-warning-soft/40 p-3 text-warning-soft-foreground"
        >
          该节点已弃用。{spec.deprecated_message}
        </p>
      )}
      <label className="grid gap-1 text-xs">
        <span className="font-medium text-muted">节点别名（可选，最多 40 字）</span>
        <Input
          aria-label="节点别名"
          placeholder={`默认：${spec.label}`}
          maxLength={40}
          disabled={readOnly}
          value={typeof n.label === 'string' ? n.label : ''}
          onChange={(e) => {
            const raw = e.target.value
            field.onChange({ ...n, label: raw || null })
          }}
        />
      </label>
      {n.type === 'excel' && (
        <p className="text-xs text-muted">
          请在右侧属性面板点击「选择表格文件 (.xlsx /
          .csv)」挂载本地文件并确认列结构；文件仅暂存于当前页内存，服务端零落盘。
        </p>
      )}
      {missing.length > 0 && (
        <p role="status" className="text-sm text-muted">
          {missing.some((p) => p.multiple)
            ? '请先连接至少两张追加表。'
            : `请先连接${missing.map((p) => `「${p.label}」`).join('、')}端口。`}
          可在下方选择上游节点，或返回画布连线。
        </p>
      )}
      {waitingReason && (
        <p
          role="status"
          className="rounded-md border border-warning/40 bg-warning-soft/40 p-2 text-xs text-warning-soft-foreground"
        >
          {waitingReason}
        </p>
      )}
      {issues
        .filter((i) => !['pending_config', 'required_input', 'union_inputs'].includes(i.code))
        .map((i) => (
          <p key={`${i.code}-${i.port ?? ''}-${i.field ?? ''}`} className="text-sm text-danger">
            {issueMessage(i)}
          </p>
        ))}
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
            const datasetName =
              step.type === 'dataset' ? datasets.find((d) => d.id === step.config.dataset_id)?.name : undefined
            const displayTitle =
              step.type === 'excel'
                ? stepName
                : isSource(step)
                  ? datasetName
                    ? `${datasetName}（${stepName}）`
                    : `${stepName}（未选数据集）`
                  : stepName
            return from.outputs
              .filter(
                (p) =>
                  (edge?.source === step.id && edge.source_port === p.name) ||
                  canConnect(
                    plan,
                    { source: step.id, sourceHandle: p.name, target: n.id, targetHandle: port.name },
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
              key={edge?.id ?? port.name}
              label={label}
              searchable
              disabled={readOnly}
              placeholder="选择上游节点"
              value={edge ? address(edge.source, edge.source_port) : ''}
              options={edge ? [{ value: '', label: '断开连线' }, ...options] : options}
              onChange={(value) => {
                verifyAbortRef.current?.abort()
                verifyAbortRef.current = undefined
                if (pendingProposal && !receiptFailed) {
                  setPendingProposal(undefined)
                  void pendingProposal.cancel().catch(() => undefined)
                }
                assist(false)
                setProposalId(undefined)
                setReceiptFailed(false)
                if (!value) {
                  if (edge) setPlan(disconnect(plan, edge.id))
                  return
                }
                const [source, sourceHandle] = value.split(':')
                if (!source || !sourceHandle) return
                setPlan(connect(plan, { source, sourceHandle, target: n.id, targetHandle: port.name }, edge?.id))
                if (!unconfigured(field.value) && (n.type === 'join' || n.type === 'lookup')) {
                  const sourceInfo = structure(plan, source, datasets, schema, specs, sourceHandle)
                  const key = port.name === 'right' ? 'right_key' : 'left_key'
                  const columns = sourceInfo[fields[key]?.['x-role'] ?? 'columns']
                  field.onChange({
                    ...n,
                    config: { ...n.config, [key]: columns.includes(n.config[key]) ? n.config[key] : columns[0] },
                  })
                }
              }}
            />
          )
        })
      })}
      {(spec.privacy === 'combine' || spec.privacy === 'lookup') && (
        <p className="text-xs text-muted">{spec.description}</p>
      )}
      {isOrgMatchNode(n) && <OrgMatchNotice config={n.config} />}
      {ready && parent && spec.inputs.length === 1 && (
        <p className="text-xs wrap-anywhere text-muted">
          上游字段 ·{' '}
          {s.columns
            .map((k) => {
              const typeLabel = formatDataType(s.types?.[k])
              return typeLabel ? `${k}（${typeLabel}）` : k
            })
            .join('、') || '结构待确定，请检查上游配置'}
        </p>
      )}
      {(() => {
        if (!ready || !assistant || !parent) return null
        if (n.type !== 'python' && n.type !== 'sql' && !(n.type === 'formula' && !s.personal)) return null
        const hasExistingCode =
          n.type === 'sql'
            ? Boolean(typeof n.config.sql === 'string' && n.config.sql.trim())
            : n.type === 'python'
              ? Boolean(typeof n.config.code === 'string' && n.config.code.trim())
              : Boolean(typeof n.config.expression === 'string' && n.config.expression.trim())
        const canModifyCode = !readOnly && spec.can_add
        if (!canModifyCode && !hasExistingCode) return null
        return assisting ? (
          <Suspense fallback={<p role="status">正在加载节点助手…</p>}>
            <NodeAssistant
              {...assistant}
              target={{
                kind: n.type,
                snapshot,
                hasExistingCode,
                readOnly: !canModifyCode,
                defaultDiagnosticCode: inferDiagnosticCode(n.type, issues),
                apply: (node, id, staged) => {
                  verifyAbortRef.current?.abort()
                  verifyAbortRef.current = undefined
                  if (pendingProposalRef.current && pendingProposalRef.current.proposalId !== id) {
                    void pendingProposalRef.current.cancel().catch(() => undefined)
                  }
                  committedProposalRef.current = false
                  appliedRevisionRef.current = undefined
                  setReceiptFailed(false)
                  setPendingProposal(staged)
                  field.onChange(node)
                  setProposalId(id)
                },
                acknowledged: () => {
                  assist(false)
                },
              }}
            />
          </Suspense>
        ) : (
          <div className="flex flex-wrap items-center gap-2">
            {canModifyCode && (
              <Button
                size="sm"
                className="justify-self-start"
                variant="secondary"
                data-testid="open-node-assistant-btn"
                onPress={() => {
                  assist(true)
                }}
              >
                AI 起草
              </Button>
            )}
            {hasExistingCode && (
              <Button
                size="sm"
                className="justify-self-start"
                variant="outline"
                data-testid="open-node-explain-fix-btn"
                onPress={() => {
                  assist(true)
                }}
              >
                {canModifyCode ? '解释 / 修复代码' : 'AI 解释当前代码（只读）'}
              </Button>
            )}
          </div>
        )
      })()}
      {(pending || proposalId) && (
        <p className="rounded-md bg-warning-soft p-3 text-warning-soft-foreground">
          {proposalId && 'AI 起草·待确认。'}
          {n.type === 'python'
            ? '请在保存后由分析开发人员核对并确认代码。'
            : n.type === 'sql'
              ? '请在保存画布时确认 SQL。'
              : '核对后点击下方「应用」写入草稿。'}
        </p>
      )}
      {ready && (
        <div className="grid min-w-0 grid-cols-1 gap-4">
          {n.type === 'standardize' ? (
            <StandardizeNodeEditor
              config={n.config}
              upstream={s}
              readOnly={readOnly}
              onChange={(config) => {
                field.onChange({ ...n, config })
              }}
            />
          ) : n.type === 'subflow' ? (
            <SubflowNodeInspectorEditor
              config={n.config}
              upstream={s}
              specs={specs}
              readOnly={readOnly}
              onChange={(config) => {
                field.onChange({ ...n, config })
              }}
            />
          ) : isPhase3MlNode(n) ? (
            <Phase3MlNodeEditor
              node={n}
              upstream={s}
              readOnly={readOnly}
              onChange={(nextNode) => {
                field.onChange(nextNode)
              }}
            />
          ) : (
            <SchemaForm
              spec={spec}
              fields={fields}
              values={{ ...n.config }}
              invalidFields={issues.flatMap((i) => (i.field ? [i.field] : []))}
              inputs={inputs}
              dataset={selectedDataset}
              datasetOptions={datasets.filter((d) => !d.person_related || (n.type !== 'excel' && !hasOtherPerson))}
              kind={kind}
              setKind={setKind}
              change={(config) => {
                field.onChange({ ...n, config })
              }}
              readOnly={readOnly}
              pivotWarning={pivotWarning}
              formulaFunctions={formulaFunctions}
            />
          )}
        </div>
      )}
      {n.type === 'dataset' &&
        (selectedDataset?.kind === 'external' || selectedDataset?.kind === 'file') &&
        !readOnly && (
          <DatabaseFields key={`${selectedDataset.id}-${String(selectedDataset.version)}`} dataset={selectedDataset} />
        )}
      {ready && pivotWarning && <p className="text-sm text-muted">{pivotWarning}</p>}
      {ready && pivotStaleHint && (
        <p role="status" data-testid="pivot-stale-check-hint" className="text-xs text-muted">
          {pivotStaleHint}
        </p>
      )}
    </Dialog>
  )
}
