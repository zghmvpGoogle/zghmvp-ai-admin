/**
 * 二期新增算子专属配置与查看器（P2-05 / #340，ADR 0024 Q23/Q28）：
 * - StandardizeNodeEditor：支持从版本化规则库（listAnalysisRuleSets）选择规则集并自动回填规则版本与条目，
 *   亦支持编辑目标列、输出列与内联标准化规则。
 * - SubflowNodeInspectorEditor：展示已绑定子流程版本信息，支持展开查看内部步骤拓扑与对外输入/输出端口，
 *   并编辑输入列映射（input_column_map）与参数值（parameter_values）。
 */

import { Alert, Button, Chip, Input } from '@heroui/react'
import { AlertTriangle, BookCheck, ChevronDown, ChevronRight, Plus, Trash2, Workflow } from 'lucide-react'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'

import type {
  Parameter,
  RuleSetItem,
  Scalar,
  StandardizationRuleEntry,
  StandardizationRuleItem,
  StandardizationRuleItemOperationsItem,
  StandardizeConfig,
  SubflowConfig,
  SubflowItem,
} from '@/api/generated/model'
import {
  getAnalysisRuleSet,
  getAnalysisSubflow,
  listAnalysisRuleSets,
} from '@/api/generated/react-query/analysis/analysis'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProSelect } from '@/components/common/ProSelect'
import { formatNumber } from '@/lib/format'
import { keyPattern, parameterLabels, type Structure } from './model'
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

const SUPPORTED_NORMALIZE_ENTRY_OPS: Readonly<Record<string, StandardizationRuleItemOperationsItem>> = {
  trim: 'strip',
  lower: 'lower',
  upper: 'upper',
  collapse_spaces: 'collapse_space',
}

/** 严格转换版本化规则条目为 StandardizeNode 可执行规则列表，并显式报告不受支持的归一化算子。 */
export function convertRuleEntriesToItemsStrict(
  entries: readonly StandardizationRuleEntry[],
  fallbackKind?: RuleSetItem['rule_kind'],
): { items: StandardizationRuleItem[]; unsupportedOps: string[] } {
  const result: StandardizationRuleItem[] = []
  const unsupportedOps: string[] = []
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
      const mappedOp = SUPPORTED_NORMALIZE_ENTRY_OPS[entry.operation]
      if (!mappedOp) {
        unsupportedOps.push(entry.operation)
        continue
      }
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

  if (result.length === 0 && unsupportedOps.length === 0) {
    result.push({ kind: 'normalize', operations: ['strip'] })
  }
  return { items: result, unsupportedOps }
}

/** 将版本化规则集中的 StandardizationRuleEntry 列表转换为 StandardizeNode 可执行的 StandardizationRuleItem 列表。 */
export function convertRuleEntriesToItems(
  entries: readonly StandardizationRuleEntry[],
  fallbackKind?: RuleSetItem['rule_kind'],
): StandardizationRuleItem[] {
  return convertRuleEntriesToItemsStrict(entries, fallbackKind).items
}

/** 计算标准化规则列表的可执行语义规范签名（与后端一致，忽略 rule_id/description 展示元数据）。
 * 注意：相邻 exact_map 在引擎中逐步执行，覆盖与串联语义均依赖顺序，绝不可合并为单条字典。
 */
export function canonicalizeRuleItemsSignature(rules: readonly StandardizationRuleItem[]): string {
  type CanonicalEntry =
    | {
        kind: 'exact_map'
        case_sensitive: true
        mapping: Array<[string, string]>
      }
    | {
        kind: 'exact_map'
        case_sensitive: false
        mapping: Array<[string, string]>
        canonical_targets: string[]
      }
    | { kind: 'regex_replace'; pattern: string; replacement: string }
    | { kind: 'normalize'; operations: StandardizationRuleItemOperationsItem[] }
    | { kind: 'fuzzy_synonym'; canonical_values: string[]; threshold: number; max_candidates: number }

  const cmpCodepoint = (a: string, b: string) => (a < b ? -1 : a > b ? 1 : 0)

  const out: CanonicalEntry[] = []
  for (const rule of rules) {
    if (rule.kind === 'exact_map') {
      const caseSensitive = rule.case_sensitive !== false
      const pairs = Object.entries(rule.mapping ?? {})
      if (caseSensitive) {
        out.push({
          kind: 'exact_map',
          case_sensitive: true,
          mapping: [...pairs].sort(([a], [b]) => cmpCodepoint(a, b)),
        })
      } else {
        const lowerMap = new Map<string, string>()
        const lowerTargets = new Set<string>()
        for (const [k, v] of pairs) {
          lowerMap.set(k.toLowerCase(), v)
          lowerTargets.add(v.toLowerCase())
        }
        out.push({
          kind: 'exact_map',
          case_sensitive: false,
          mapping: [...lowerMap.entries()].sort(([a], [b]) => cmpCodepoint(a, b)),
          canonical_targets: [...lowerTargets].sort(cmpCodepoint),
        })
      }
    } else if (rule.kind === 'regex_replace') {
      out.push({
        kind: 'regex_replace',
        pattern: rule.pattern ?? '',
        replacement: rule.replacement ?? '',
      })
    } else if (rule.kind === 'normalize') {
      const ops = [...(rule.operations ?? [])]
      const prev = out.at(-1)
      if (prev && prev.kind === 'normalize') {
        prev.operations = [...prev.operations, ...ops]
      } else {
        out.push({ kind: 'normalize', operations: ops })
      }
    } else {
      out.push({
        kind: 'fuzzy_synonym',
        canonical_values: [...(rule.canonical_values ?? [])],
        threshold: Number((rule.threshold ?? 0.8).toFixed(6)),
        max_candidates: rule.max_candidates ?? 3,
      })
    }
  }
  return JSON.stringify(out)
}

export function areRuleItemsEquivalent(
  actual: readonly StandardizationRuleItem[],
  expected: readonly StandardizationRuleItem[],
): boolean {
  return canonicalizeRuleItemsSignature(actual) === canonicalizeRuleItemsSignature(expected)
}

async function defaultFetchRuleSetDetail(ruleSetId: string): Promise<RuleSetItem> {
  const res = await getAnalysisRuleSet(ruleSetId)
  if (res.status !== 200) {
    throw new Error('加载规则集历史版本详情失败')
  }
  return res.data
}

export interface StandardizeNodeEditorProps {
  config: StandardizeConfig
  upstream: Structure
  projectId?: string | null
  readOnly: boolean
  initialRuleSets?: readonly RuleSetItem[]
  fetchRuleSetDetail?: (ruleSetId: string) => Promise<RuleSetItem>
  onChange: (next: StandardizeConfig) => void
}

export function StandardizeNodeEditor({
  config,
  upstream,
  projectId,
  readOnly,
  initialRuleSets,
  fetchRuleSetDetail = defaultFetchRuleSetDetail,
  onChange,
}: StandardizeNodeEditorProps) {
  const [fetchedRuleSets, setFetchedRuleSets] = useState<RuleSetItem[]>([])
  const [loadedKey, setLoadedKey] = useState<string | null>(null)
  const [failedKey, setFailedKey] = useState<string | null>(null)
  const [ruleSetDetails, setRuleSetDetails] = useState<Record<string, RuleSetItem>>({})
  const [manualLoadingDetailId, setManualLoadingDetailId] = useState<string | null>(null)
  const [detailErrors, setDetailErrors] = useState<Record<string, string>>({})
  const [actionError, setActionError] = useState<string | null>(null)
  const [detachNotice, setDetachNotice] = useState<string | null>(null)

  const configRef = useRef(config)
  const activeRuleSetIdRef = useRef<string | null | undefined>(config.rule_set_id)
  const detailSeqRef = useRef(0)
  const versionSelectSeqRef = useRef(0)

  useLayoutEffect(() => {
    configRef.current = config
    activeRuleSetIdRef.current = config.rule_set_id
  }, [config])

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

  const baseSelectedRuleSet = useMemo(
    () => (config.rule_set_id ? ruleSets.find((rs) => rs.id === config.rule_set_id) : undefined),
    [config.rule_set_id, ruleSets],
  )

  const selectedRuleSet = useMemo(() => {
    if (!config.rule_set_id) return undefined
    const cached = ruleSetDetails[config.rule_set_id]
    if (cached && (cached.versions?.length ?? 0) > 0) return cached
    return baseSelectedRuleSet
  }, [config.rule_set_id, ruleSetDetails, baseSelectedRuleSet])

  const loadRuleSetDetail = useCallback(
    async (ruleSetId: string): Promise<RuleSetItem> => {
      const existing = ruleSetDetails[ruleSetId] ?? ruleSets.find((rs) => rs.id === ruleSetId)
      if (existing?.versions && existing.versions.length > 0) {
        return existing
      }
      const seq = ++detailSeqRef.current
      setManualLoadingDetailId(ruleSetId)
      setDetailErrors((prev) => {
        if (!(ruleSetId in prev)) return prev
        return Object.fromEntries(Object.entries(prev).filter(([key]) => key !== ruleSetId))
      })
      try {
        const detail = await fetchRuleSetDetail(ruleSetId)
        if (detailSeqRef.current === seq) {
          setRuleSetDetails((prev) => ({ ...prev, [detail.id]: detail }))
          setManualLoadingDetailId((prev) => (prev === ruleSetId ? null : prev))
        }
        return detail
      } catch (err) {
        if (detailSeqRef.current === seq) {
          setManualLoadingDetailId((prev) => (prev === ruleSetId ? null : prev))
          setDetailErrors((prev) => ({ ...prev, [ruleSetId]: '加载规则集历史版本详情失败，请重试后切换版本。' }))
        }
        throw err
      }
    },
    [fetchRuleSetDetail, ruleSetDetails, ruleSets],
  )

  const activeRuleSetId = config.rule_set_id ?? null
  const needsDetailFetch = Boolean(
    activeRuleSetId && !(ruleSetDetails[activeRuleSetId]?.versions?.length || baseSelectedRuleSet?.versions?.length),
  )
  const detailError = actionError ?? (activeRuleSetId ? (detailErrors[activeRuleSetId] ?? null) : null)

  // 当已选规则集来自列表接口（versions=[]）时，自动拉取完整详情以获取全部历史不可变版本及规则条目。
  useEffect(() => {
    const ruleSetId = activeRuleSetId
    if (!ruleSetId || !needsDetailFetch) return
    let cancelled = false
    const seq = ++detailSeqRef.current
    void fetchRuleSetDetail(ruleSetId)
      .then((detail) => {
        if (cancelled || detailSeqRef.current !== seq || activeRuleSetIdRef.current !== ruleSetId) return
        setRuleSetDetails((prev) => ({ ...prev, [detail.id]: detail }))
        setDetailErrors((prev) => {
          if (!(ruleSetId in prev)) return prev
          return Object.fromEntries(Object.entries(prev).filter(([key]) => key !== ruleSetId))
        })
      })
      .catch(() => {
        if (cancelled || detailSeqRef.current !== seq || activeRuleSetIdRef.current !== ruleSetId) return
        setDetailErrors((prev) => ({ ...prev, [ruleSetId]: '加载规则集历史版本详情失败，暂不可切换历史版本。' }))
      })
    return () => {
      cancelled = true
    }
  }, [activeRuleSetId, fetchRuleSetDetail, needsDetailFetch])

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

  const loadedVersions = useMemo(() => selectedRuleSet?.versions ?? [], [selectedRuleSet])
  const isDetailLoading = Boolean(
    activeRuleSetId && (manualLoadingDetailId === activeRuleSetId || (needsDetailFetch && !detailError)),
  )

  const versionOptions = useMemo(() => {
    if (!selectedRuleSet) return []
    if (loadedVersions.length > 0) {
      return loadedVersions.map((v) => ({
        value: String(v.version_no),
        label: `v${formatNumber(v.version_no)}${v.change_note ? ` · ${v.change_note}` : ''}`,
      }))
    }
    return [
      {
        value: String(config.rule_version ?? selectedRuleSet.latest_version),
        label: `v${formatNumber(config.rule_version ?? selectedRuleSet.latest_version)}（正在加载历史版本…）`,
      },
    ]
  }, [selectedRuleSet, loadedVersions, config.rule_version])

  // 核对当前节点 rules 与所声明 (rule_set_id, rule_version) 对应不可变快照是否一致；内容不符不得标注已绑定该版本。
  const boundVersionVerification = useMemo(() => {
    if (!config.rule_set_id || config.rule_version == null) {
      return { status: 'unbound' as const, expectedItems: null as StandardizationRuleItem[] | null }
    }
    if (!selectedRuleSet) {
      return { status: loadingRuleSets ? ('loading' as const) : ('unknown' as const), expectedItems: null }
    }
    const matchedVer = loadedVersions.find((v) => v.version_no === config.rule_version)
    const sourceEntries =
      matchedVer?.rules ??
      (config.rule_version === selectedRuleSet.latest_version ? selectedRuleSet.latest_rules : undefined)
    if (!sourceEntries) {
      return {
        status: isDetailLoading ? ('loading' as const) : ('unknown' as const),
        expectedItems: null,
      }
    }
    const converted = convertRuleEntriesToItemsStrict(sourceEntries, selectedRuleSet.rule_kind)
    if (converted.unsupportedOps.length > 0) {
      return { status: 'mismatch' as const, expectedItems: null }
    }
    const matched = areRuleItemsEquivalent(config.rules, converted.items)
    return {
      status: matched ? ('verified' as const) : ('mismatch' as const),
      expectedItems: converted.items,
    }
  }, [
    config.rule_set_id,
    config.rule_version,
    config.rules,
    selectedRuleSet,
    loadedVersions,
    isDetailLoading,
    loadingRuleSets,
  ])

  const updateInlineRules = (nextRules: StandardizationRuleItem[]) => {
    versionSelectSeqRef.current += 1
    if (config.rule_set_id || config.rule_version != null) {
      setDetachNotice('已手工修改规则条目，已自动解除规则集版本绑定并转为内联规则。')
      onChange({
        ...config,
        rule_set_id: null,
        rule_version: null,
        rule_set_name: null,
        rules: nextRules,
      })
      return
    }
    onChange({ ...config, rules: nextRules })
  }

  const handleSelectRuleSet = (ruleSetId: string) => {
    versionSelectSeqRef.current += 1
    detailSeqRef.current += 1
    setActionError(null)
    setDetachNotice(null)
    activeRuleSetIdRef.current = ruleSetId || null
    if (!ruleSetId) {
      setManualLoadingDetailId(null)
      onChange({
        ...config,
        rule_set_id: null,
        rule_version: null,
        rule_set_name: null,
      })
      return
    }
    const matched = ruleSetDetails[ruleSetId] ?? ruleSets.find((rs) => rs.id === ruleSetId)
    if (!matched) return
    const latestVerObj = matched.versions?.find((v) => v.version_no === matched.latest_version)
    const sourceEntries = latestVerObj?.rules ?? matched.latest_rules ?? []
    const converted = convertRuleEntriesToItemsStrict(sourceEntries, matched.rule_kind)
    if (converted.unsupportedOps.length > 0) {
      setActionError(
        `规则集最新版本包含当前节点暂不支持的归一化算子（${converted.unsupportedOps.join('、')}），无法绑定。`,
      )
      return
    }
    onChange({
      ...config,
      rule_set_id: matched.id,
      rule_version: matched.latest_version,
      rule_set_name: matched.name,
      rules: converted.items,
    })
  }

  const handleSelectRuleVersion = (versionText: string) => {
    const versionNo = Number(versionText)
    if (!Number.isInteger(versionNo) || versionNo < 1 || !selectedRuleSet) return
    const targetRuleSetId = selectedRuleSet.id
    const seq = ++versionSelectSeqRef.current
    setActionError(null)
    setDetachNotice(null)

    const applyVersionFromDetail = (detail: RuleSetItem) => {
      if (versionSelectSeqRef.current !== seq || activeRuleSetIdRef.current !== targetRuleSetId) {
        return
      }
      const matchedVersion = detail.versions?.find((v) => v.version_no === versionNo)
      if (!matchedVersion) {
        setActionError(`未找到规则集 v${formatNumber(versionNo)} 的版本条目，请刷新规则库后重试。`)
        return
      }
      const converted = convertRuleEntriesToItemsStrict(matchedVersion.rules, detail.rule_kind)
      if (converted.unsupportedOps.length > 0) {
        setActionError(
          `规则集 v${formatNumber(versionNo)} 包含当前节点暂不支持的归一化算子（${converted.unsupportedOps.join('、')}），不得绑定该版本。`,
        )
        return
      }
      onChange({
        ...configRef.current,
        rule_set_id: detail.id,
        rule_set_name: detail.name,
        rule_version: matchedVersion.version_no,
        rules: converted.items,
      })
    }

    if (selectedRuleSet.versions && selectedRuleSet.versions.length > 0) {
      applyVersionFromDetail(selectedRuleSet)
      return
    }

    void loadRuleSetDetail(targetRuleSetId)
      .then((detail) => {
        applyVersionFromDetail(detail)
      })
      .catch(() => {
        // 详情加载失败时严禁只改 rule_version 却保留旧版本规则条目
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
          {config.rule_set_id && config.rule_version != null && boundVersionVerification.status === 'verified' && (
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
          {config.rule_set_id && config.rule_version != null && boundVersionVerification.status === 'mismatch' && (
            <Chip size="sm" variant="soft" color="warning" className="tabular-nums">
              内容与 v{formatNumber(config.rule_version)} 不一致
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
            disabled={readOnly || isDetailLoading || loadedVersions.length === 0}
            value={config.rule_version != null ? String(config.rule_version) : String(selectedRuleSet.latest_version)}
            options={versionOptions}
            onChange={handleSelectRuleVersion}
            data-testid="standardize-rule-version-select"
          />
        )}
        {isDetailLoading && <p className="text-[11px] text-muted">正在加载规则集历史版本详情…</p>}
        {detailError && (
          <p role="alert" className="text-[11px] text-danger" data-testid="standardize-detail-error">
            {detailError}
          </p>
        )}
        {detachNotice && (
          <p role="status" className="text-[11px] text-muted" data-testid="standardize-detach-notice">
            {detachNotice}
          </p>
        )}
        {boundVersionVerification.status === 'mismatch' && config.rule_version != null && (
          <Alert status="warning" data-testid="standardize-version-mismatch">
            <Alert.Indicator>
              <AlertTriangle className="size-3.5" aria-hidden="true" />
            </Alert.Indicator>
            <Alert.Content>
              <Alert.Title className="text-xs">
                规则条目与规则集 v{formatNumber(config.rule_version)} 不一致
              </Alert.Title>
              <Alert.Description className="grid gap-1.5 text-[11px]">
                <span>当前计算规则与所引用版本快照不匹配，已移除版本绑定标识；后端也会拒绝保存或运行失真引用。</span>
                {!readOnly && (
                  <div className="flex flex-wrap gap-1.5">
                    {boundVersionVerification.expectedItems &&
                      (() => {
                        const expectedItems = boundVersionVerification.expectedItems
                        return (
                          <Button
                            size="sm"
                            variant="outline"
                            className="h-6 px-2 text-[11px]"
                            onPress={() => {
                              onChange({
                                ...config,
                                rules: expectedItems,
                              })
                            }}
                          >
                            重新载入 v{formatNumber(config.rule_version)} 规则
                          </Button>
                        )
                      })()}
                    <Button
                      size="sm"
                      variant="ghost"
                      className="h-6 px-2 text-[11px]"
                      onPress={() => {
                        onChange({
                          ...config,
                          rule_set_id: null,
                          rule_version: null,
                          rule_set_name: null,
                        })
                      }}
                    >
                      解除绑定转为内联规则
                    </Button>
                  </div>
                )}
              </Alert.Description>
            </Alert.Content>
          </Alert>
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
                updateInlineRules([...rules, { kind: 'normalize', operations: ['strip'] }])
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
                      updateInlineRules(rules.filter((_, i) => i !== idx))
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
                  updateInlineRules(rules.map((r, i) => (i === idx ? replacement : r)))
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
                          updateInlineRules(rules.map((r, i) => (i === idx ? { ...r, operations: nextOps } : r)))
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
                        updateInlineRules(rules.map((r, i) => (i === idx ? { ...r, pattern: e.target.value } : r)))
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
                        updateInlineRules(rules.map((r, i) => (i === idx ? { ...r, replacement: e.target.value } : r)))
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
                      updateInlineRules(rules.map((r, i) => (i === idx ? { ...r, canonical_values: vals } : r)))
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
  const [newParamName, setNewParamName] = useState('')
  const [newParamVal, setNewParamVal] = useState('')
  const [paramError, setParamError] = useState<string | null>(null)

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
  const paramValues: Record<string, Scalar> = Object.fromEntries(
    Object.entries(boundConfig.parameter_values ?? {}).filter(
      (entry): entry is [string, Scalar] =>
        typeof entry[1] === 'string' || typeof entry[1] === 'number' || typeof entry[1] === 'boolean',
    ),
  )
  const firstStepId = typeof steps[0]?.id === 'string' ? steps[0].id : 'step_1'
  const lastStep = steps[steps.length - 1]
  const lastStepId = typeof lastStep?.id === 'string' ? lastStep.id : 'step_1'
  const inputPorts = detail?.input_ports ?? [{ name: 'main', label: '主输入', node_id: firstStepId }]
  const outputPorts = detail?.output_ports ?? [{ name: 'output', label: '主输出', node_id: lastStepId }]

  // 合并子流程声明参数、步骤引用的 $参数 与当前节点已存 parameter_values 键
  const declaredParams: Parameter[] = (() => {
    const byName = new Map<string, Parameter>()
    for (const p of detail?.parameters ?? []) {
      byName.set(p.name, p)
    }
    for (const rawStep of steps) {
      const cfg = (rawStep as { config?: unknown }).config
      if (cfg && typeof cfg === 'object' && 'parameter' in cfg) {
        const pname = (cfg as { parameter?: unknown }).parameter
        if (typeof pname === 'string' && pname && !byName.has(pname)) {
          byName.set(pname, { name: pname, kind: 'dimension' })
        }
      }
    }
    for (const [k, v] of Object.entries(paramValues)) {
      if (!byName.has(k)) {
        byName.set(k, { name: k, kind: typeof v === 'number' ? 'number' : 'dimension' })
      }
    }
    return [...byName.values()]
  })()

  const handleUpdateParamValue = (param: Parameter, raw: string) => {
    setParamError(null)
    const trimmed = raw.trim()
    if (!trimmed) {
      const next = Object.fromEntries(Object.entries(paramValues).filter(([k]) => k !== param.name))
      onChange({ ...boundConfig, parameter_values: next })
      return
    }
    if (param.kind === 'number') {
      const parsed = Number(trimmed)
      if (!Number.isFinite(parsed)) {
        setParamError(`参数「${param.name}」为数值类型，请输入合法数字。`)
        return
      }
      onChange({ ...boundConfig, parameter_values: { ...paramValues, [param.name]: parsed } })
      return
    }
    onChange({ ...boundConfig, parameter_values: { ...paramValues, [param.name]: trimmed } })
  }

  const handleAddExtraParam = () => {
    const name = newParamName.trim()
    const val = newParamVal.trim()
    if (!name || !val) return
    if (!keyPattern.test(name)) {
      setParamError(`参数名「${name}」格式不合法：须以小写字母开头，仅含小写字母、数字和下划线。`)
      return
    }
    setParamError(null)
    onChange({ ...boundConfig, parameter_values: { ...paramValues, [name]: val } })
    setNewParamName('')
    setNewParamVal('')
  }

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

      {/* 子流程参数取值编辑器 */}
      <div
        className="grid gap-2 rounded-md border border-separator bg-surface-secondary/30 p-2.5"
        data-testid="subflow-inspector-params"
      >
        <span className="font-medium text-foreground">子流程参数取值（parameter_values）</span>
        {paramError && (
          <p role="alert" className="text-[11px] text-danger">
            {paramError}
          </p>
        )}
        {declaredParams.length === 0 ? (
          <p className="text-[11px] text-muted">该子流程未声明运行参数。</p>
        ) : (
          <div className="grid gap-2">
            {declaredParams.map((param) => {
              const currentVal = paramValues[param.name]
              const displayVal = currentVal !== undefined ? String(currentVal) : ''
              return (
                <label key={param.name} className="grid gap-1">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono font-medium text-foreground">${param.name}</span>
                    <div className="flex items-center gap-1">
                      <Chip size="sm" variant="soft">
                        {parameterLabels[param.kind]}
                      </Chip>
                      {param.default_value != null && (
                        <span className="text-[11px] text-muted">默认：{String(param.default_value)}</span>
                      )}
                    </div>
                  </div>
                  <Input
                    aria-label={`编辑子流程参数 ${param.name}`}
                    data-testid={`subflow-inspector-param-${param.name}`}
                    disabled={readOnly}
                    placeholder={
                      param.default_value != null
                        ? `默认 ${String(param.default_value)}`
                        : param.kind === 'number'
                          ? '输入数值'
                          : '输入参数值'
                    }
                    value={displayVal}
                    onChange={(e) => {
                      handleUpdateParamValue(param, e.target.value)
                    }}
                  />
                </label>
              )
            })}
          </div>
        )}
        {!readOnly && declaredParams.length === 0 && (
          <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto] sm:items-end">
            <Input
              aria-label="新增参数名"
              placeholder="参数名（如 region）"
              value={newParamName}
              onChange={(e) => {
                setNewParamName(e.target.value)
              }}
            />
            <Input
              aria-label="新增参数值"
              placeholder="参数值"
              value={newParamVal}
              onChange={(e) => {
                setNewParamVal(e.target.value)
              }}
            />
            <Button
              size="sm"
              variant="outline"
              isDisabled={!newParamName.trim() || !newParamVal.trim()}
              onPress={handleAddExtraParam}
            >
              添加
            </Button>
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
