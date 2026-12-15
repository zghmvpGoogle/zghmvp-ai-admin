import {
  AnalysisRuleKind,
  RuleEntryDiffItemChangeType,
  RuleImpactAssetRefAssetType,
  StandardizationRuleEntryKind,
  StandardizationRuleEntryOperation,
  type StandardizationRuleEntry,
} from '@/api/generated/model'
import type { ProChipColor } from '@/components/common/ProChip'
import type { ProSelectOption } from '@/components/common/ProSelect'

export const RULE_KIND_LABELS: Readonly<Record<AnalysisRuleKind, string>> = {
  [AnalysisRuleKind.value_mapping]: '值映射',
  [AnalysisRuleKind.regex_replace]: '正则替换',
  [AnalysisRuleKind.normalize]: '文本归一化',
  [AnalysisRuleKind.composite]: '复合规则',
}

export const RULE_KIND_TONES: Readonly<Record<AnalysisRuleKind, ProChipColor>> = {
  [AnalysisRuleKind.value_mapping]: 'accent',
  [AnalysisRuleKind.regex_replace]: 'warning',
  [AnalysisRuleKind.normalize]: 'success',
  [AnalysisRuleKind.composite]: 'default',
}

export const RULE_KIND_OPTIONS: readonly ProSelectOption[] = [
  { value: AnalysisRuleKind.value_mapping, label: '值映射（同义值归并标准值）' },
  { value: AnalysisRuleKind.regex_replace, label: '正则替换（模式匹配清洗）' },
  { value: AnalysisRuleKind.normalize, label: '文本归一化（空白/大小写/标点）' },
  { value: AnalysisRuleKind.composite, label: '复合规则（多类型按序组合）' },
]

export const ENTRY_KIND_OPTIONS: readonly ProSelectOption[] = [
  { value: StandardizationRuleEntryKind.value_mapping, label: '值映射' },
  { value: StandardizationRuleEntryKind.regex_replace, label: '正则替换' },
  { value: StandardizationRuleEntryKind.normalize, label: '文本归一化' },
]

export const NORMALIZE_OP_LABELS: Readonly<Record<NonNullable<StandardizationRuleEntryOperation>, string>> = {
  [StandardizationRuleEntryOperation.trim]: '去除首尾空白（trim）',
  [StandardizationRuleEntryOperation.lower]: '转为小写（lower）',
  [StandardizationRuleEntryOperation.upper]: '转为大写（upper）',
  [StandardizationRuleEntryOperation.collapse_spaces]: '合并连续空格（collapse_spaces）',
  [StandardizationRuleEntryOperation.fullwidth_to_halfwidth]: '全角转半角（fullwidth_to_halfwidth）',
  [StandardizationRuleEntryOperation.strip_punctuation]: '去除标点符号（strip_punctuation）',
  [StandardizationRuleEntryOperation.strip_quotes]: '去除引号（strip_quotes）',
}

export const NORMALIZE_OP_OPTIONS: readonly ProSelectOption[] = Object.entries(NORMALIZE_OP_LABELS).map(
  ([value, label]) => ({ value, label }),
)

export const DIFF_CHANGE_LABELS: Readonly<Record<RuleEntryDiffItemChangeType, string>> = {
  [RuleEntryDiffItemChangeType.added]: '新增',
  [RuleEntryDiffItemChangeType.removed]: '移除',
  [RuleEntryDiffItemChangeType.modified]: '修改',
}

export const DIFF_CHANGE_TONES: Readonly<Record<RuleEntryDiffItemChangeType, ProChipColor>> = {
  [RuleEntryDiffItemChangeType.added]: 'success',
  [RuleEntryDiffItemChangeType.removed]: 'danger',
  [RuleEntryDiffItemChangeType.modified]: 'warning',
}

export const IMPACT_ASSET_LABELS: Readonly<Record<RuleImpactAssetRefAssetType, string>> = {
  [RuleImpactAssetRefAssetType.canvas]: '分析画布',
  [RuleImpactAssetRefAssetType.subflow]: '复用子流程',
  [RuleImpactAssetRefAssetType.derived_dataset]: '派生数据集',
  [RuleImpactAssetRefAssetType.report]: '协作报告',
}

export interface DraftRuleEntry {
  localKey: string
  rule_id: string
  kind: NonNullable<StandardizationRuleEntryKind>
  sources: string[]
  target: string
  pattern: string
  replacement: string
  operation: NonNullable<StandardizationRuleEntryOperation>
  case_sensitive: boolean
  priority: number
  note: string
}

let draftCounter = 0
function nextDraftKey(): string {
  draftCounter += 1
  return `rule-draft-${String(draftCounter)}`
}

export function createEmptyDraftRuleEntry(ruleKind: AnalysisRuleKind): DraftRuleEntry {
  const defaultEntryKind: NonNullable<StandardizationRuleEntryKind> =
    ruleKind === AnalysisRuleKind.composite ? StandardizationRuleEntryKind.value_mapping : ruleKind
  return {
    localKey: nextDraftKey(),
    rule_id: '',
    kind: defaultEntryKind,
    sources: [],
    target: '',
    pattern: '',
    replacement: '',
    operation: StandardizationRuleEntryOperation.trim,
    case_sensitive: true,
    priority: 0,
    note: '',
  }
}

export function entryToDraft(entry: StandardizationRuleEntry, ruleKind: AnalysisRuleKind): DraftRuleEntry {
  const effectiveKind: NonNullable<StandardizationRuleEntryKind> =
    entry.kind ?? (ruleKind === AnalysisRuleKind.composite ? StandardizationRuleEntryKind.value_mapping : ruleKind)
  const sources: string[] = []
  if (entry.source) {
    sources.push(entry.source)
  }
  if (entry.sources?.length) {
    for (const s of entry.sources) {
      if (!sources.includes(s)) {
        sources.push(s)
      }
    }
  }
  return {
    localKey: nextDraftKey(),
    rule_id: entry.rule_id ?? '',
    kind: effectiveKind,
    sources,
    target: entry.target ?? '',
    pattern: entry.pattern ?? '',
    replacement: entry.replacement ?? '',
    operation: entry.operation ?? StandardizationRuleEntryOperation.trim,
    case_sensitive: entry.case_sensitive ?? true,
    priority: entry.priority ?? 0,
    note: entry.note ?? '',
  }
}

export function serializeDraftRuleEntries(
  drafts: readonly DraftRuleEntry[],
  ruleKind: AnalysisRuleKind,
): { ok: true; entries: StandardizationRuleEntry[] } | { ok: false; error: string } {
  if (drafts.length === 0) {
    return { ok: false, error: '请至少添加一条有效规则条目' }
  }

  const seenIds = new Set<string>()
  const entries: StandardizationRuleEntry[] = []

  for (let i = 0; i < drafts.length; i += 1) {
    const draft = drafts[i]
    if (!draft) continue
    const indexLabel = `第 ${String(i + 1)} 条规则`
    const ruleId = draft.rule_id.trim() || null
    if (ruleId) {
      if (ruleId.length > 64) {
        return { ok: false, error: `${indexLabel}的规则标识长度不能超过 64 个字符` }
      }
      if (seenIds.has(ruleId)) {
        return { ok: false, error: `存在重复的规则标识：${ruleId}` }
      }
      seenIds.add(ruleId)
    }

    const effectiveKind = ruleKind === AnalysisRuleKind.composite ? draft.kind : ruleKind
    const priority = Math.max(0, Math.min(10000, Math.round(draft.priority)))
    const note = draft.note.trim() || null

    if (effectiveKind === StandardizationRuleEntryKind.value_mapping) {
      const cleanedSources = [...new Set(draft.sources.map((s) => s.trim()).filter(Boolean))]
      if (cleanedSources.length === 0) {
        return { ok: false, error: `${indexLabel}（值映射）至少需要添加一个原始来源取值` }
      }
      const target = draft.target.trim()
      if (!target) {
        return { ok: false, error: `${indexLabel}（值映射）必须填写目标标准值` }
      }
      entries.push({
        ...(ruleId ? { rule_id: ruleId } : {}),
        kind: StandardizationRuleEntryKind.value_mapping,
        ...(cleanedSources.length === 1 ? { source: cleanedSources[0] } : { sources: cleanedSources }),
        target,
        case_sensitive: draft.case_sensitive,
        priority,
        ...(note ? { note } : {}),
      })
      continue
    }

    if (effectiveKind === StandardizationRuleEntryKind.regex_replace) {
      const pattern = draft.pattern.trim()
      if (!pattern) {
        return { ok: false, error: `${indexLabel}（正则替换）必须填写正则表达式` }
      }
      try {
        // 仅用于前端即时校验语法合法性，真正执行在后端引擎内完成
        new RegExp(pattern)
      } catch {
        return { ok: false, error: `${indexLabel}的正则表达式语法无效` }
      }
      entries.push({
        ...(ruleId ? { rule_id: ruleId } : {}),
        kind: StandardizationRuleEntryKind.regex_replace,
        pattern,
        replacement: draft.replacement,
        case_sensitive: draft.case_sensitive,
        priority,
        ...(note ? { note } : {}),
      })
      continue
    }

    entries.push({
      ...(ruleId ? { rule_id: ruleId } : {}),
      kind: StandardizationRuleEntryKind.normalize,
      operation: draft.operation,
      case_sensitive: draft.case_sensitive,
      priority,
      ...(note ? { note } : {}),
    })
  }

  return { ok: true, entries }
}

export function describeRuleEntry(
  entry: StandardizationRuleEntry | null | undefined,
  fallbackKind?: AnalysisRuleKind,
): string {
  if (!entry) {
    return '—'
  }
  const effectiveKind =
    entry.kind ?? (fallbackKind && fallbackKind !== AnalysisRuleKind.composite ? fallbackKind : undefined)

  if (effectiveKind === StandardizationRuleEntryKind.regex_replace || entry.pattern) {
    return `正则 /${entry.pattern ?? ''}/ → "${entry.replacement ?? ''}"`
  }
  if (effectiveKind === StandardizationRuleEntryKind.normalize || entry.operation) {
    return entry.operation ? NORMALIZE_OP_LABELS[entry.operation] : '文本归一化'
  }
  const sources = [...(entry.source ? [entry.source] : []), ...(entry.sources ?? [])]
  return `${sources.join(' / ') || '（空来源）'} → ${entry.target ?? ''}`
}
