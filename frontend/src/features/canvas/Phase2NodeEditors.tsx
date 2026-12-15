/**
 * 二期新增算子专属配置与查看器（P2-05 / #340，ADR 0024 Q23/Q28）：
 * - StandardizeNodeEditor：支持从版本化规则库（listAnalysisRuleSets）选择规则集并自动回填规则版本与条目，
 *   亦支持编辑目标列、输出列与内联标准化规则。
 * - SubflowNodeInspectorEditor：展示已绑定子流程版本信息，支持展开查看内部步骤拓扑与对外输入/输出端口，
 *   并编辑输入列映射（input_column_map）与参数值（parameter_values）。
 */

import { Button, Chip, Input } from '@heroui/react'
import { BookCheck, ChevronDown, ChevronRight, Plus, Trash2, Workflow } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'

import type {
  RuleSetItem,
  StandardizationRuleEntry,
  StandardizationRuleItem,
  StandardizationRuleItemOperationsItem,
  StandardizeConfig,
  SubflowConfig,
  SubflowItem,
} from '@/api/generated/model'
import { getAnalysisSubflow, listAnalysisRuleSets } from '@/api/generated/react-query/analysis/analysis'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProSelect } from '@/components/common/ProSelect'
import { formatNumber } from '@/lib/format'
import type { Structure } from './model'
import type { Catalogue } from './schema'

const RULE_KIND_LABELS: Record<StandardizationRuleItem['kind'], string> = {
  exact_map: '精确映射',
  normalize: '文本归一化',
  regex_replace: '正则替换',
  fuzzy_synonym: '模糊同义词',
}

const NORMALIZE_OP_LABELS: Record<StandardizationRuleItemOperationsItem, string> = {
  strip: '去首尾空白',
  lower: '转小写',
  upper: '转大写',
  collapse_space: '合并连续空格',
}

/** 将版本化规则集中的 StandardizationRuleEntry 列表转换为 StandardizeNode 可执行的 StandardizationRuleItem 列表。 */
export function convertRuleEntriesToItems(
  entries: readonly StandardizationRuleEntry[],
  fallbackKind?: RuleSetItem['rule_kind'],
): StandardizationRuleItem[] {
  const result: StandardizationRuleItem[] = []
  const exactMapEntries: Record<string, string> = {}
  let exactCaseSensitive = true
  let exactRuleId: string | null = null
  let exactDesc: string | null = null

  for (const entry of entries) {
    const kind = entry.kind ?? (fallbackKind && fallbackKind !== 'composite' ? fallbackKind : 'value_mapping')
    if (kind === 'value_mapping') {
      const target = entry.target?.trim()
      if (!target) continue
      const sources = [...(entry.sources ?? []), ...(entry.source ? [entry.source] : [])].filter((s) => s.length > 0)
      for (const src of sources) {
        exactMapEntries[src] = target
      }
      if (entry.case_sensitive === false) exactCaseSensitive = false
      if (!exactRuleId && entry.rule_id) exactRuleId = entry.rule_id
      if (!exactDesc && entry.note) exactDesc = entry.note
    } else if (kind === 'regex_replace' && entry.pattern) {
      result.push({
        rule_id: entry.rule_id ?? null,
        kind: 'regex_replace',
        pattern: entry.pattern,
        replacement: entry.replacement ?? '',
        description: entry.note ?? null,
      })
    } else if (kind === 'normalize' && entry.operation) {
      const mappedOp: StandardizationRuleItemOperationsItem =
        entry.operation === 'lower'
          ? 'lower'
          : entry.operation === 'upper'
            ? 'upper'
            : entry.operation === 'collapse_spaces'
              ? 'collapse_space'
              : 'strip'
      result.push({
        rule_id: entry.rule_id ?? null,
        kind: 'normalize',
        operations: [mappedOp],
        description: entry.note ?? null,
      })
    }
  }

  if (Object.keys(exactMapEntries).length > 0) {
    result.unshift({
      rule_id: exactRuleId,
      kind: 'exact_map',
      mapping: exactMapEntries,
      case_sensitive: exactCaseSensitive,
      description: exactDesc,
    })
  }

  if (result.length === 0) {
    result.push({ kind: 'normalize', operations: ['strip'] })
  }
  return result
}

export interface StandardizeNodeEditorProps {
  config: StandardizeConfig
  upstream: Structure
  projectId?: string | null
  readOnly: boolean
  initialRuleSets?: readonly RuleSetItem[]
  onChange: (next: StandardizeConfig) => void
}

export function StandardizeNodeEditor({
  config,
  upstream,
  projectId,
  readOnly,
  initialRuleSets,
  onChange,
}: StandardizeNodeEditorProps) {
  const [fetchedRuleSets, setFetchedRuleSets] = useState<RuleSetItem[]>([])
  const [loadedKey, setLoadedKey] = useState<string | null>(null)
  const [failedKey, setFailedKey] = useState<string | null>(null)

  const fetchKey = initialRuleSets ? null : (projectId ?? '__all__')
  const loadingRuleSets = fetchKey !== null && loadedKey !== fetchKey
  const loadFailed = fetchKey !== null && failedKey === fetchKey
  const ruleSets = useMemo(
    () => (initialRuleSets ? [...initialRuleSets] : fetchedRuleSets),
    [initialRuleSets, fetchedRuleSets],
  )

  useEffect(() => {
    if (!fetchKey) return
    let cancelled = false
    void listAnalysisRuleSets(projectId ? { project_id: projectId } : undefined)
      .then((res) => {
        if (!cancelled && res.status === 200) {
          setFetchedRuleSets(res.data.items)
          setFailedKey((prev) => (prev === fetchKey ? null : prev))
        }
      })
      .catch(() => {
        if (!cancelled) setFailedKey(fetchKey)
      })
      .finally(() => {
        if (!cancelled) setLoadedKey(fetchKey)
      })
    return () => {
      cancelled = true
    }
  }, [fetchKey, projectId])

  const selectedRuleSet = useMemo(
    () => (config.rule_set_id ? ruleSets.find((rs) => rs.id === config.rule_set_id) : undefined),
    [config.rule_set_id, ruleSets],
  )

  const columnOptions = useMemo(() => {
    const cols = upstream.dimensions.length > 0 ? upstream.dimensions : upstream.columns
    const options = cols.map((col) => ({ value: col, label: col }))
    if (config.column && !cols.includes(config.column)) {
      options.unshift({ value: config.column, label: `${config.column}（上游已移除）` })
    }
    return options
  }, [upstream.columns, upstream.dimensions, config.column])

  const ruleSetOptions = useMemo(
    () => [
      { value: '', label: '不绑定规则集（使用内联规则）' },
      ...ruleSets.map((rs) => ({
        value: rs.id,
        label: `${rs.name}（最新 v${formatNumber(rs.latest_version)}）`,
        description: rs.description ?? undefined,
      })),
    ],
    [ruleSets],
  )

  const versionOptions = useMemo(() => {
    if (!selectedRuleSet) return []
    const versions = selectedRuleSet.versions ?? []
    if (versions.length > 0) {
      return versions.map((v) => ({
        value: String(v.version_no),
        label: `v${formatNumber(v.version_no)}${v.change_note ? ` · ${v.change_note}` : ''}`,
      }))
    }
    return Array.from({ length: selectedRuleSet.latest_version }, (_, i) => {
      const vNo = selectedRuleSet.latest_version - i
      return { value: String(vNo), label: `v${formatNumber(vNo)}` }
    })
  }, [selectedRuleSet])

  const handleSelectRuleSet = (ruleSetId: string) => {
    if (!ruleSetId) {
      onChange({
        ...config,
        rule_set_id: null,
        rule_version: null,
        rule_set_name: null,
      })
      return
    }
    const matched = ruleSets.find((rs) => rs.id === ruleSetId)
    if (!matched) return
    const latestVerObj = matched.versions?.find((v) => v.version_no === matched.latest_version)
    const sourceEntries = latestVerObj?.rules ?? matched.latest_rules ?? []
    onChange({
      ...config,
      rule_set_id: matched.id,
      rule_version: matched.latest_version,
      rule_set_name: matched.name,
      rules: convertRuleEntriesToItems(sourceEntries, matched.rule_kind),
    })
  }

  const handleSelectRuleVersion = (versionText: string) => {
    const versionNo = Number(versionText)
    if (!Number.isInteger(versionNo) || versionNo < 1 || !selectedRuleSet) return
    const matchedVersion = selectedRuleSet.versions?.find((v) => v.version_no === versionNo)
    const nextRules = matchedVersion
      ? convertRuleEntriesToItems(matchedVersion.rules, selectedRuleSet.rule_kind)
      : config.rules
    onChange({
      ...config,
      rule_version: versionNo,
      rules: nextRules,
    })
  }

  const rules =
    config.rules.length > 0 ? config.rules : [{ kind: 'normalize' as const, operations: ['strip' as const] }]

  return (
    <div className="grid min-w-0 gap-3 text-xs" data-testid="standardize-node-editor">
      <ProSelect
        label="目标文本列"
        searchable
        disabled={readOnly}
        value={config.column}
        options={columnOptions}
        onChange={(column) => {
          onChange({ ...config, column })
        }}
      />

      {/* 版本化规则集选择（对接 listAnalysisRuleSets 并自动回填规则版本） */}
      <div className="grid gap-2 rounded-md border border-separator bg-surface-secondary/40 p-2.5">
        <div className="flex items-center justify-between gap-2">
          <span className="flex items-center gap-1 font-medium text-foreground">
            <BookCheck className="size-3.5 text-accent" aria-hidden="true" />
            版本化标准化规则库
          </span>
          {config.rule_set_id && config.rule_version != null && (
            <Chip
              size="sm"
              variant="soft"
              color="accent"
              className="tabular-nums"
              data-testid="standardize-bound-version"
            >
              已绑定 v{formatNumber(config.rule_version)}
            </Chip>
          )}
        </div>
        <ProSelect
          label="引用规则集（可选）"
          searchable
          disabled={readOnly || loadingRuleSets}
          placeholder={loadingRuleSets ? '正在加载规则库…' : '选择版本化规则集…'}
          value={config.rule_set_id ?? ''}
          options={ruleSetOptions}
          onChange={handleSelectRuleSet}
          data-testid="standardize-ruleset-select"
        />
        {loadFailed && <p className="text-[11px] text-muted">暂无法加载规则库，可继续使用下方内联规则。</p>}
        {selectedRuleSet && versionOptions.length > 0 && (
          <ProSelect
            label="锁定规则版本"
            disabled={readOnly}
            value={config.rule_version != null ? String(config.rule_version) : String(selectedRuleSet.latest_version)}
            options={versionOptions}
            onChange={handleSelectRuleVersion}
            data-testid="standardize-rule-version-select"
          />
        )}
      </div>

      <label className="grid gap-1">
        <span className="font-medium text-foreground">输出列名（可选，留空覆盖原列）</span>
        <Input
          aria-label="输出列名"
          maxLength={63}
          disabled={readOnly}
          placeholder="留空则直接覆盖目标列"
          value={config.output_column ?? ''}
          onChange={(e) => {
            const val = e.target.value.trim()
            onChange({ ...config, output_column: val || null })
          }}
        />
      </label>

      <ProCheckbox
        label="输出匹配置信度与候选列"
        disabled={readOnly}
        checked={Boolean(config.include_confidence)}
        onChange={(checked) => {
          onChange({ ...config, include_confidence: checked })
        }}
      />

      {/* 规则条目清单与轻量编辑 */}
      <div className="grid gap-2">
        <div className="flex items-center justify-between gap-2">
          <span className="font-medium text-foreground">标准化规则条目（{formatNumber(rules.length)} 条）</span>
          {!readOnly && rules.length < 64 && (
            <Button
              size="sm"
              variant="outline"
              className="h-6 gap-1 px-2 text-xs"
              onPress={() => {
                onChange({
                  ...config,
                  rules: [...rules, { kind: 'normalize', operations: ['strip'] }],
                })
              }}
            >
              <Plus className="size-3" aria-hidden="true" />
              添加规则
            </Button>
          )}
        </div>
        <div className="grid gap-2">
          {rules.map((rule, idx) => (
            <div key={String(idx)} className="grid gap-2 rounded-md border border-separator bg-surface p-2">
              <div className="flex items-center justify-between gap-2">
                <Chip size="sm" variant="soft">
                  规则 {formatNumber(idx + 1)} · {RULE_KIND_LABELS[rule.kind]}
                </Chip>
                {!readOnly && rules.length > 1 && (
                  <Button
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    className="size-6 min-w-6 text-danger"
                    aria-label={`移除第 ${formatNumber(idx + 1)} 条规则`}
                    onPress={() => {
                      onChange({ ...config, rules: rules.filter((_, i) => i !== idx) })
                    }}
                  >
                    <Trash2 className="size-3" aria-hidden="true" />
                  </Button>
                )}
              </div>
              <ProSelect
                label="规则类型"
                disabled={readOnly}
                value={rule.kind}
                options={Object.entries(RULE_KIND_LABELS).map(([value, label]) => ({ value, label }))}
                onChange={(nextKind) => {
                  const replacement: StandardizationRuleItem =
                    nextKind === 'exact_map'
                      ? { kind: 'exact_map', mapping: { 原始值: '标准值' }, case_sensitive: true }
                      : nextKind === 'regex_replace'
                        ? { kind: 'regex_replace', pattern: '\\s+', replacement: '' }
                        : nextKind === 'fuzzy_synonym'
                          ? { kind: 'fuzzy_synonym', canonical_values: ['标准值'], threshold: 0.8 }
                          : { kind: 'normalize', operations: ['strip'] }
                  onChange({ ...config, rules: rules.map((r, i) => (i === idx ? replacement : r)) })
                }}
              />
              {rule.kind === 'normalize' && (
                <div className="flex flex-wrap gap-2">
                  {(Object.keys(NORMALIZE_OP_LABELS) as StandardizationRuleItemOperationsItem[]).map((op) => {
                    const ops = rule.operations ?? []
                    return (
                      <ProCheckbox
                        key={op}
                        label={NORMALIZE_OP_LABELS[op]}
                        disabled={readOnly}
                        checked={ops.includes(op)}
                        onChange={(checked) => {
                          const nextOps = checked ? [...new Set([...ops, op])] : ops.filter((o) => o !== op)
                          if (nextOps.length === 0) return
                          onChange({
                            ...config,
                            rules: rules.map((r, i) => (i === idx ? { ...r, operations: nextOps } : r)),
                          })
                        }}
                      />
                    )
                  })}
                </div>
              )}
              {rule.kind === 'regex_replace' && (
                <div className="grid gap-1.5">
                  <label className="grid gap-1">
                    <span className="text-muted">安全正则表达式</span>
                    <Input
                      aria-label={`规则 ${formatNumber(idx + 1)} 正则表达式`}
                      disabled={readOnly}
                      value={rule.pattern ?? ''}
                      onChange={(e) => {
                        onChange({
                          ...config,
                          rules: rules.map((r, i) => (i === idx ? { ...r, pattern: e.target.value } : r)),
                        })
                      }}
                    />
                  </label>
                  <label className="grid gap-1">
                    <span className="text-muted">替换文本</span>
                    <Input
                      aria-label={`规则 ${formatNumber(idx + 1)} 替换文本`}
                      disabled={readOnly}
                      value={rule.replacement ?? ''}
                      onChange={(e) => {
                        onChange({
                          ...config,
                          rules: rules.map((r, i) => (i === idx ? { ...r, replacement: e.target.value } : r)),
                        })
                      }}
                    />
                  </label>
                </div>
              )}
              {rule.kind === 'exact_map' && (
                <div className="grid gap-1 text-[11px] text-muted">
                  <span>精确映射条目（{formatNumber(Object.keys(rule.mapping ?? {}).length)} 项）：</span>
                  <div className="flex flex-wrap gap-1">
                    {Object.entries(rule.mapping ?? {})
                      .slice(0, 8)
                      .map(([k, v]) => (
                        <Chip key={k} size="sm" variant="soft">
                          {k} → {v}
                        </Chip>
                      ))}
                    {Object.keys(rule.mapping ?? {}).length > 8 && (
                      <span>… 共 {formatNumber(Object.keys(rule.mapping ?? {}).length)} 项</span>
                    )}
                  </div>
                </div>
              )}
              {rule.kind === 'fuzzy_synonym' && (
                <label className="grid gap-1">
                  <span className="text-muted">标准词表（逗号分隔）</span>
                  <Input
                    aria-label={`规则 ${formatNumber(idx + 1)} 标准词表`}
                    disabled={readOnly}
                    value={(rule.canonical_values ?? []).join(', ')}
                    onChange={(e) => {
                      const vals = e.target.value
                        .split(/[,，]/)
                        .map((s) => s.trim())
                        .filter(Boolean)
                      onChange({
                        ...config,
                        rules: rules.map((r, i) => (i === idx ? { ...r, canonical_values: vals } : r)),
                      })
                    }}
                  />
                </label>
              )}
            </div>
          ))}
        </div>
      </div>
    </div>
  )
}

export interface SubflowNodeInspectorEditorProps {
  config: Partial<SubflowConfig>
  upstream: Structure
  specs: Catalogue
  readOnly: boolean
  initialDetail?: SubflowItem | null
  onOpenSubflowPicker?: () => void
  onChange: (next: SubflowConfig) => void
}

export function SubflowNodeInspectorEditor({
  config,
  upstream,
  specs,
  readOnly,
  initialDetail,
  onOpenSubflowPicker,
  onChange,
}: SubflowNodeInspectorEditorProps) {
  const [expanded, setExpanded] = useState(true)
  const [fetchedDetail, setFetchedDetail] = useState<{ id: string; item: SubflowItem | null } | null>(null)
  const [newSrcCol, setNewSrcCol] = useState('')
  const [newDstCol, setNewDstCol] = useState('')

  const subflowId = typeof config.subflow_id === 'string' ? config.subflow_id : ''
  const detail =
    initialDetail !== undefined
      ? initialDetail
      : subflowId && fetchedDetail?.id === subflowId
        ? fetchedDetail.item
        : null

  useEffect(() => {
    if (initialDetail !== undefined || !subflowId) {
      return
    }
    let cancelled = false
    void getAnalysisSubflow(subflowId)
      .then((res) => {
        if (!cancelled && res.status === 200) {
          setFetchedDetail({ id: subflowId, item: res.data })
        }
      })
      .catch(() => {
        if (!cancelled) setFetchedDetail({ id: subflowId, item: null })
      })
    return () => {
      cancelled = true
    }
  }, [initialDetail, subflowId])

  if (!subflowId || !Array.isArray(config.steps) || config.steps.length === 0) {
    return (
      <div
        className="grid gap-2.5 rounded-md border border-separator bg-surface-secondary/50 p-3 text-xs"
        data-testid="subflow-unconfigured-panel"
      >
        <p className="text-muted">尚未绑定可复用子流程。请从子流程库中选择并插入一个已封装子流程。</p>
        {onOpenSubflowPicker && !readOnly && (
          <Button size="sm" variant="primary" onPress={onOpenSubflowPicker}>
            <Workflow className="size-3.5" aria-hidden="true" />
            选择子流程
          </Button>
        )}
      </div>
    )
  }

  const boundConfig = config as SubflowConfig
  const steps = boundConfig.steps
  const edges = boundConfig.edges ?? []
  const inputMap = boundConfig.input_column_map ?? {}
  const firstStepId = typeof steps[0]?.id === 'string' ? steps[0].id : 'step_1'
  const lastStep = steps[steps.length - 1]
  const lastStepId = typeof lastStep?.id === 'string' ? lastStep.id : 'step_1'
  const inputPorts = detail?.input_ports ?? [{ name: 'main', label: '主输入', node_id: firstStepId }]
  const outputPorts = detail?.output_ports ?? [{ name: 'output', label: '主输出', node_id: lastStepId }]

  const handleAddColumnMap = () => {
    const src = newSrcCol.trim()
    const dst = newDstCol.trim()
    if (!src || !dst) return
    onChange({
      ...boundConfig,
      input_column_map: { ...inputMap, [src]: dst },
    })
    setNewSrcCol('')
    setNewDstCol('')
  }

  return (
    <div className="grid min-w-0 gap-3 text-xs" data-testid="subflow-inspector-editor">
      {/* 子流程绑定头 */}
      <div className="grid gap-1.5 rounded-md border border-separator bg-surface-secondary/40 p-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-1.5">
            <Workflow className="size-3.5 shrink-0 text-accent" aria-hidden="true" />
            <span className="truncate font-semibold text-foreground">{boundConfig.subflow_name}</span>
            <Chip size="sm" variant="soft" color="accent" className="tabular-nums">
              v{formatNumber(boundConfig.subflow_version)}
            </Chip>
          </div>
          {onOpenSubflowPicker && !readOnly && (
            <Button size="sm" variant="outline" className="h-6 px-2 text-xs" onPress={onOpenSubflowPicker}>
              更换子流程
            </Button>
          )}
        </div>
        <span className="truncate font-mono text-[11px] text-muted" title={boundConfig.subflow_id}>
          标识：{boundConfig.subflow_id}
        </span>
      </div>

      {/* 可展开查看的内部步骤与端口 */}
      <div className="grid gap-2 rounded-md border border-separator bg-surface p-2.5">
        <Button
          size="sm"
          variant="ghost"
          className="h-6 w-full justify-start gap-1 px-1 text-xs font-medium text-foreground"
          aria-expanded={expanded}
          data-testid="toggle-subflow-steps-btn"
          onPress={() => {
            setExpanded((prev) => !prev)
          }}
        >
          {expanded ? (
            <ChevronDown className="size-3.5" aria-hidden="true" />
          ) : (
            <ChevronRight className="size-3.5" aria-hidden="true" />
          )}
          <span>内部步骤与端口（{formatNumber(steps.length)} 步）</span>
        </Button>

        {expanded && (
          <div className="grid gap-2.5 pt-1" data-testid="subflow-expanded-details">
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <div className="rounded-sm border border-separator/80 bg-surface-secondary/40 p-2">
                <div className="mb-1 text-[11px] font-medium text-muted">输入端口</div>
                <ul className="grid gap-1">
                  {inputPorts.map((p) => (
                    <li key={p.name} className="flex items-center justify-between gap-1 text-[11px]">
                      <span className="font-medium text-foreground">{p.label}</span>
                      <span className="font-mono text-muted">{p.name}</span>
                    </li>
                  ))}
                </ul>
              </div>
              <div className="rounded-sm border border-separator/80 bg-surface-secondary/40 p-2">
                <div className="mb-1 text-[11px] font-medium text-muted">输出端口</div>
                <ul className="grid gap-1">
                  {outputPorts.map((p) => (
                    <li key={p.name} className="flex items-center justify-between gap-1 text-[11px]">
                      <span className="font-medium text-foreground">{p.label}</span>
                      <span className="font-mono text-muted">{p.name}</span>
                    </li>
                  ))}
                </ul>
              </div>
            </div>

            <div className="grid gap-1">
              <span className="text-[11px] font-medium text-muted">内部执行步骤</span>
              <ol className="grid gap-1" data-testid="subflow-internal-steps-list">
                {steps.map((rawStep, idx) => {
                  const stepId = typeof rawStep.id === 'string' ? rawStep.id : `step_${String(idx + 1)}`
                  const stepType = typeof rawStep.type === 'string' ? rawStep.type : 'unknown'
                  const stepLabel = typeof rawStep.label === 'string' && rawStep.label ? rawStep.label : ''
                  const typeLabel = specs[stepType]?.label ?? stepType
                  return (
                    <li
                      key={stepId}
                      className="flex items-center justify-between gap-2 rounded-sm border border-separator/80 bg-surface-secondary/30 px-2 py-1"
                    >
                      <div className="flex min-w-0 items-center gap-1.5">
                        <span className="text-[11px] text-muted tabular-nums">{formatNumber(idx + 1)}.</span>
                        <span className="truncate font-medium text-foreground">{stepLabel || typeLabel}</span>
                        <Chip size="sm" variant="soft">
                          {typeLabel}
                        </Chip>
                      </div>
                      <span className="shrink-0 font-mono text-[11px] text-muted">{stepId}</span>
                    </li>
                  )
                })}
              </ol>
            </div>

            {edges.length > 0 && (
              <div className="grid gap-1">
                <span className="text-[11px] font-medium text-muted">内部连线（{formatNumber(edges.length)} 条）</span>
                <ul className="grid gap-0.5 font-mono text-[11px] text-muted">
                  {edges.map((edge, idx) => {
                    const src = typeof edge.source === 'string' ? edge.source : ''
                    const dst = typeof edge.target === 'string' ? edge.target : ''
                    return (
                      <li key={String(idx)}>
                        {src} → {dst}
                      </li>
                    )
                  })}
                </ul>
              </div>
            )}
          </div>
        )}
      </div>

      {/* 输入列映射编辑器 */}
      <div className="grid gap-2 rounded-md border border-separator bg-surface-secondary/30 p-2.5">
        <span className="font-medium text-foreground">输入列映射（上游列 → 子流程内部期望列）</span>
        {Object.entries(inputMap).length === 0 ? (
          <p className="text-[11px] text-muted">未配置列映射时将按上游原始列名直接传入子流程。</p>
        ) : (
          <ul className="grid gap-1">
            {Object.entries(inputMap).map(([src, dst]) => (
              <li
                key={src}
                className="flex items-center justify-between gap-2 rounded-sm border border-separator bg-surface px-2 py-1"
              >
                <span className="font-mono text-foreground">
                  {src} → {typeof dst === 'string' ? dst : ''}
                </span>
                {!readOnly && (
                  <Button
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    className="size-5 min-w-5 text-danger"
                    aria-label={`移除列映射 ${src}`}
                    onPress={() => {
                      const nextMap = Object.fromEntries(Object.entries(inputMap).filter(([k]) => k !== src))
                      onChange({ ...boundConfig, input_column_map: nextMap })
                    }}
                  >
                    <Trash2 className="size-3" aria-hidden="true" />
                  </Button>
                )}
              </li>
            ))}
          </ul>
        )}
        {!readOnly && (
          <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto] sm:items-end">
            <ProSelect
              label="上游列"
              searchable
              placeholder="选择上游列"
              value={newSrcCol}
              options={upstream.columns.map((col) => ({ value: col, label: col }))}
              onChange={setNewSrcCol}
            />
            <label className="grid gap-1">
              <span className="text-muted">子流程列名</span>
              <Input
                aria-label="子流程目标列名"
                maxLength={63}
                placeholder="例如 raw_name"
                value={newDstCol}
                onChange={(e) => {
                  setNewDstCol(e.target.value)
                }}
              />
            </label>
            <Button
              size="sm"
              variant="outline"
              isDisabled={!newSrcCol || !newDstCol.trim()}
              onPress={handleAddColumnMap}
            >
              添加
            </Button>
          </div>
        )}
      </div>
    </div>
  )
}
