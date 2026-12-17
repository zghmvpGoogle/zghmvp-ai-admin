import {
  AnalysisReportMode,
  ReportBlockBlockType,
  ReportBlockConclusionCategory,
  ReportExportFormat,
  type ReportBlock,
} from '@/api/generated/model'
import type { ProChipColor } from '@/components/common/ProChip'
import type { ProSelectOption } from '@/components/common/ProSelect'
import { extractPlainTextFromRichHtml } from '@/features/analysis-deliverables/components/ReportRichText'
import {
  isValidFieldName,
  isValidIdentifier,
  isValidWidgetId,
  sanitizeIdentifier,
} from '@/features/analysis-deliverables/utils/canvas-helpers'
import {
  DELIVERABLE_CHART_TYPE_LABELS,
  type DeliverableChartType,
} from '@/features/analysis-deliverables/utils/chart-builder'

export const REPORT_MODE_LABELS: Readonly<Record<AnalysisReportMode, string>> = {
  [AnalysisReportMode.dynamic]: '动态报告',
  [AnalysisReportMode.static]: '静态报告',
}

export const REPORT_MODE_OPTIONS: readonly ProSelectOption[] = [
  { value: AnalysisReportMode.dynamic, label: '动态报告（随来源画布与权限实时刷新）' },
  { value: AnalysisReportMode.static, label: '静态报告（封版冻结快照，源数据变更不漂移）' },
]

export const REPORT_BLOCK_TYPE_LABELS: Readonly<Record<ReportBlockBlockType, string>> = {
  [ReportBlockBlockType.text]: '富文本段落',
  [ReportBlockBlockType.canvas_chart]: '画布图表',
  [ReportBlockBlockType.canvas_table]: '画布数据表',
  [ReportBlockBlockType.canvas_metric]: '画布核心指标',
  [ReportBlockBlockType.ai_conclusion]: 'AI 结论与口径',
}

export type NonNullConclusionCategory = NonNullable<ReportBlockConclusionCategory>

export const CONCLUSION_CATEGORY_LABELS: Readonly<Record<NonNullConclusionCategory, string>> = {
  [ReportBlockConclusionCategory.fact]: '事实',
  [ReportBlockConclusionCategory.statistical_finding]: '统计发现',
  [ReportBlockConclusionCategory.hypothesis]: '假设',
  [ReportBlockConclusionCategory.recommendation]: '建议',
  [ReportBlockConclusionCategory.limitation]: '局限性',
}

export const CONCLUSION_CATEGORY_TONES: Readonly<Record<NonNullConclusionCategory, ProChipColor>> = {
  [ReportBlockConclusionCategory.fact]: 'accent',
  [ReportBlockConclusionCategory.statistical_finding]: 'success',
  [ReportBlockConclusionCategory.hypothesis]: 'warning',
  [ReportBlockConclusionCategory.recommendation]: 'accent',
  [ReportBlockConclusionCategory.limitation]: 'danger',
}

export const CONCLUSION_CATEGORY_OPTIONS: readonly ProSelectOption[] = [
  { value: ReportBlockConclusionCategory.fact, label: '事实（可直接验证的客观数据结果）' },
  { value: ReportBlockConclusionCategory.statistical_finding, label: '统计发现（相关性、趋势或显著性特征）' },
  { value: ReportBlockConclusionCategory.hypothesis, label: '假设（待进一步业务核实的推断）' },
  { value: ReportBlockConclusionCategory.recommendation, label: '建议（面向业务的决策行动建议）' },
  { value: ReportBlockConclusionCategory.limitation, label: '局限性（样本范围、口径边界或数据缺口）' },
]

export const REPORT_CHART_TYPE_OPTIONS: readonly ProSelectOption[] = (
  Object.entries(DELIVERABLE_CHART_TYPE_LABELS) as Array<[DeliverableChartType, string]>
).map(([value, label]) => ({ value, label }))

export const EXPORT_FORMAT_META: ReadonlyArray<{
  format: ReportExportFormat
  label: string
  extension: string
}> = [
  { format: ReportExportFormat.html, label: '导出 HTML', extension: 'html' },
  { format: ReportExportFormat.md, label: '导出 Markdown', extension: 'md' },
  { format: ReportExportFormat.json, label: '导出 JSON', extension: 'json' },
]

export function createEmptyReportBlock(
  blockType: ReportBlockBlockType,
  existingCount: number,
  defaultCanvas?: { id: string; nodeId: string },
): ReportBlock {
  const blockId = sanitizeIdentifier(`block_${String(existingCount + 1)}`, 'block')
  if (blockType === ReportBlockBlockType.text) {
    return {
      block_id: blockId,
      block_type: blockType,
      title: '分析说明',
      content: '<p>在此编写分析背景与口径说明。</p>',
      port: 'output',
      parameters: {},
      chart_config: {},
    }
  }
  if (blockType === ReportBlockBlockType.ai_conclusion) {
    return {
      block_id: blockId,
      block_type: blockType,
      title: '关键结论',
      content: '',
      conclusion_category: ReportBlockConclusionCategory.fact,
      evidence_note: '',
      canvas_id: null,
      node_id: null,
      port: 'output',
      parameters: {},
      chart_config: {},
    }
  }
  return {
    block_id: blockId,
    block_type: blockType,
    title: REPORT_BLOCK_TYPE_LABELS[blockType],
    canvas_id: defaultCanvas?.id ?? null,
    node_id: defaultCanvas?.nodeId || null,
    port: 'output',
    parameters: {},
    metric_column: null,
    chart_config: blockType === ReportBlockBlockType.canvas_chart ? { chart_type: 'bar' } : {},
  }
}

export function validateAndNormalizeReportBlocks(
  blocks: readonly ReportBlock[],
): { ok: true; blocks: ReportBlock[] } | { ok: false; error: string } {
  const seenIds = new Set<string>()
  const normalized: ReportBlock[] = []

  for (let i = 0; i < blocks.length; i += 1) {
    const block = blocks[i]
    if (!block) continue
    const idxLabel = `第 ${String(i + 1)} 个内容块`
    const cleanId = block.block_id.trim()
    if (!isValidWidgetId(cleanId)) {
      return { ok: false, error: `${idxLabel}的块标识无效（仅允许字母/数字/下划线/连字符）` }
    }
    if (seenIds.has(cleanId)) {
      return { ok: false, error: `报告块标识重复：${cleanId}` }
    }
    seenIds.add(cleanId)

    const cleanTitle = block.title?.trim() || null
    const cleanPort = (block.port ?? 'output').trim() || 'output'
    if (!isValidIdentifier(cleanPort)) {
      return { ok: false, error: `${idxLabel}的输出端口名称格式无效` }
    }

    if (block.block_type === ReportBlockBlockType.text) {
      const plain = extractPlainTextFromRichHtml(block.content)
      if (!plain && !cleanTitle) {
        return { ok: false, error: `${idxLabel}（富文本块）请填写标题或正文内容` }
      }
      normalized.push({
        block_id: cleanId,
        block_type: block.block_type,
        title: cleanTitle,
        content: block.content ?? '',
        port: 'output',
        parameters: {},
        chart_config: {},
      })
      continue
    }

    if (block.block_type === ReportBlockBlockType.ai_conclusion) {
      const cleanContent = block.content?.trim() ?? ''
      if (!block.conclusion_category) {
        return { ok: false, error: `${idxLabel}（AI 结论块）必须选择结论分类徽章` }
      }
      if (!cleanContent) {
        return { ok: false, error: `${idxLabel}（AI 结论块）必须填写结论正文` }
      }
      const hasCanvas = Boolean(block.canvas_id)
      const cleanNode = block.node_id?.trim() || null
      if (hasCanvas !== Boolean(cleanNode)) {
        return { ok: false, error: `${idxLabel}若绑定画布依据，画布与节点 ID 必须同时提供` }
      }
      if (cleanNode && !isValidIdentifier(cleanNode)) {
        return { ok: false, error: `${idxLabel}的依据节点 ID 格式无效` }
      }
      normalized.push({
        block_id: cleanId,
        block_type: block.block_type,
        title: cleanTitle,
        content: cleanContent,
        conclusion_category: block.conclusion_category,
        evidence_note: block.evidence_note?.trim() || null,
        canvas_id: block.canvas_id || null,
        node_id: cleanNode,
        port: cleanPort,
        parameters: block.parameters ?? {},
        chart_config: {},
      })
      continue
    }

    const cleanNode = block.node_id?.trim() || null
    if (!block.canvas_id || !cleanNode) {
      return { ok: false, error: `${idxLabel}（${REPORT_BLOCK_TYPE_LABELS[block.block_type]}）必须绑定画布与节点 ID` }
    }
    if (!isValidIdentifier(cleanNode)) {
      return { ok: false, error: `${idxLabel}的目标节点 ID 格式无效` }
    }
    const cleanMetric = block.metric_column?.trim() || null
    if (cleanMetric && !isValidFieldName(cleanMetric)) {
      return { ok: false, error: `${idxLabel}的指标列名格式无效` }
    }

    normalized.push({
      block_id: cleanId,
      block_type: block.block_type,
      title: cleanTitle,
      canvas_id: block.canvas_id,
      node_id: cleanNode,
      port: cleanPort,
      parameters: block.parameters ?? {},
      metric_column: block.block_type === ReportBlockBlockType.canvas_metric ? cleanMetric : null,
      chart_config:
        block.block_type === ReportBlockBlockType.canvas_chart ? (block.chart_config ?? { chart_type: 'bar' }) : {},
    })
  }

  return { ok: true, blocks: normalized }
}

export interface ParsedSnapshotSource {
  datasetId: string
  datasetName: string
  datasetVersion: string
  canvasVersion: string | null
  inputVersion: string | null
}

export interface ParsedSnapshotCanvas {
  canvasId: string
  name: string
  version: string
}

export interface ParsedSnapshotRuleSet {
  ruleSetId: string
  name: string
  versionNo: string
}

export interface ParsedSnapshotEvidence {
  sources: ParsedSnapshotSource[]
  canvases: ParsedSnapshotCanvas[]
  ruleSets: ParsedSnapshotRuleSet[]
}

function isRecord(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null && !Array.isArray(val)
}

function readStr(obj: Record<string, unknown>, key: string): string {
  const val = obj[key]
  if (typeof val === 'string') return val
  if (typeof val === 'number') return String(val)
  return ''
}

export function parseSnapshotEvidence(evidence: Record<string, unknown> | undefined): ParsedSnapshotEvidence {
  const sources: ParsedSnapshotSource[] = []
  const canvases: ParsedSnapshotCanvas[] = []
  const ruleSets: ParsedSnapshotRuleSet[] = []

  if (!evidence) {
    return { sources, canvases, ruleSets }
  }

  if (Array.isArray(evidence.sources)) {
    for (const item of evidence.sources) {
      if (!isRecord(item)) continue
      const datasetId = readStr(item, 'dataset_id')
      if (!datasetId) continue
      sources.push({
        datasetId,
        datasetName: readStr(item, 'dataset_name') || readStr(item, 'name') || datasetId.slice(0, 8),
        datasetVersion: readStr(item, 'dataset_version') || readStr(item, 'version') || '1',
        canvasVersion: readStr(item, 'canvas_version') || null,
        inputVersion: readStr(item, 'input_version') || null,
      })
    }
  }

  if (isRecord(evidence.canvases)) {
    for (const [key, item] of Object.entries(evidence.canvases)) {
      if (!isRecord(item)) continue
      canvases.push({
        canvasId: readStr(item, 'canvas_id') || key,
        name: readStr(item, 'name') || key.slice(0, 8),
        version: readStr(item, 'version') || '1',
      })
    }
  }

  const ruleVersions = evidence.rule_versions
  if (isRecord(ruleVersions) && isRecord(ruleVersions.business_rule_sets)) {
    for (const [key, item] of Object.entries(ruleVersions.business_rule_sets)) {
      if (!isRecord(item)) continue
      const rawVersions = Array.isArray(item.versions)
        ? item.versions.filter((v): v is number => typeof v === 'number' && Number.isInteger(v) && v >= 1)
        : []
      ruleSets.push({
        ruleSetId: readStr(item, 'rule_set_id') || key,
        name: readStr(item, 'name') || key.slice(0, 8),
        versionNo: rawVersions.length > 0 ? rawVersions.join(' / ') : readStr(item, 'version_no') || '1',
      })
    }
  }

  return { sources, canvases, ruleSets }
}
