import {
  AnalysisReportMode,
  ParameterKind,
  ReportBlockBlockType,
  ReportBlockConclusionCategory,
  ReportExportFormat,
  type CanvasItem,
  type Parameter,
  type ReportBlock,
} from '@/api/generated/model'
import type { ProChipColor } from '@/components/common/ProChip'
import type { ProSelectOption } from '@/components/common/ProSelect'
import {
  extractPlainTextFromRichHtml,
  hasRichTextInlineImage,
} from '@/features/analysis-deliverables/components/ReportRichText'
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
  [ReportBlockBlockType.image]: '受控图片',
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
  { format: ReportExportFormat.pdf, label: '导出 PDF', extension: 'pdf' },
  { format: ReportExportFormat.docx, label: '导出 Word', extension: 'docx' },
  { format: ReportExportFormat.pptx, label: '导出 PPT', extension: 'pptx' },
  { format: ReportExportFormat.html, label: '导出 HTML', extension: 'html' },
  { format: ReportExportFormat.md, label: '导出 Markdown', extension: 'md' },
  { format: ReportExportFormat.json, label: '导出 JSON', extension: 'json' },
]

export const PARAMETER_KIND_LABELS: Readonly<Record<ParameterKind, string>> = {
  [ParameterKind.department]: '部门',
  [ParameterKind.dimension]: '维度文本',
  [ParameterKind.number]: '数字',
}

const AI_CONCLUSION_BOUND_CATEGORIES: ReadonlySet<ReportBlockConclusionCategory> = new Set([
  ReportBlockConclusionCategory.fact,
  ReportBlockConclusionCategory.statistical_finding,
])

const AI_CONCLUSION_NUMERIC_RE =
  /(?:\d|[%‰]|百分之[零〇一二两三四五六七八九十百千万亿点]+|[一二两三四五六七八九十百千万亿]+(?:个?百分点|成|倍|元|万元|亿元|千元|百元|家|户|条|行|人|次|笔|台|件|套|单|天|周|月|年))/u

export function aiConclusionContainsNumericClaim(text: string | null | undefined): boolean {
  if (!text) return false
  return AI_CONCLUSION_NUMERIC_RE.test(text)
}

export function aiConclusionRequiresBinding(block: ReportBlock): boolean {
  if (block.block_type !== ReportBlockBlockType.ai_conclusion) {
    return false
  }
  if (!block.conclusion_category || AI_CONCLUSION_BOUND_CATEGORIES.has(block.conclusion_category)) {
    return true
  }
  return aiConclusionContainsNumericClaim(block.title) || aiConclusionContainsNumericClaim(block.content)
}

export type ParameterScalarValue = string | number

export function parseParameterScalarValue(
  raw: string,
  kind: ParameterKind,
): { ok: true; value: ParameterScalarValue } | { ok: false; error: string } {
  const trimmed = raw.trim()
  if (!trimmed) {
    return { ok: false, error: '参数取值不能为空' }
  }
  if (kind === ParameterKind.number) {
    const parsed = Number(trimmed)
    if (!Number.isFinite(parsed)) {
      return { ok: false, error: '请输入合法数字' }
    }
    return { ok: true, value: parsed }
  }
  return { ok: true, value: trimmed }
}

export function formatParameterScalarInput(val: unknown): string {
  if (typeof val === 'number' && Number.isFinite(val)) return String(val)
  if (typeof val === 'string') return val
  if (typeof val === 'boolean') return String(val)
  return ''
}

export interface SharedReportParameter {
  name: string
  kind: ParameterKind
  canvasNames: string[]
  allBlocksHaveDefault: boolean
}

export interface ConflictingReportParameter {
  name: string
  declarations: Array<{ canvasId: string; canvasName: string; kind: ParameterKind }>
}

export interface CollectedReportParameters {
  sharedParams: SharedReportParameter[]
  conflictingParams: ConflictingReportParameter[]
  conflictingNames: Set<string>
}

export function collectReportParameters(
  blocks: readonly ReportBlock[],
  canvases: readonly CanvasItem[],
): CollectedReportParameters {
  const canvasById = new Map(canvases.map((c) => [c.id, c]))
  const declsByName = new Map<string, Array<{ canvasId: string; canvasName: string; kind: ParameterKind }>>()
  const blocksByParam = new Map<string, ReportBlock[]>()

  for (const block of blocks) {
    if (!block.canvas_id) continue
    const canvas = canvasById.get(block.canvas_id)
    if (!canvas) continue
    const params: readonly Parameter[] = canvas.parameters ?? []
    for (const p of params) {
      const existing = declsByName.get(p.name) ?? []
      if (!existing.some((item) => item.canvasId === canvas.id)) {
        existing.push({ canvasId: canvas.id, canvasName: canvas.name, kind: p.kind })
        declsByName.set(p.name, existing)
      }
      const list = blocksByParam.get(p.name) ?? []
      list.push(block)
      blocksByParam.set(p.name, list)
    }
  }

  const sharedParams: SharedReportParameter[] = []
  const conflictingParams: ConflictingReportParameter[] = []
  const conflictingNames = new Set<string>()

  for (const [name, declarations] of declsByName.entries()) {
    const distinctKinds = new Set(declarations.map((d) => d.kind))
    if (distinctKinds.size > 1) {
      conflictingNames.add(name)
      conflictingParams.push({ name, declarations })
      continue
    }
    const kind = declarations[0]?.kind ?? ParameterKind.dimension
    const referencingBlocks = blocksByParam.get(name) ?? []
    const allBlocksHaveDefault =
      referencingBlocks.length > 0 &&
      referencingBlocks.every((blk) => formatParameterScalarInput(blk.parameters?.[name]).trim() !== '')
    sharedParams.push({
      name,
      kind,
      canvasNames: declarations.map((d) => d.canvasName),
      allBlocksHaveDefault,
    })
  }

  return { sharedParams, conflictingParams, conflictingNames }
}

export interface ParsedConclusionEvidence {
  authoringMode: string | null
  notice: string | null
  runId: string | null
  canvasVersion: number | null
  nodeId: string | null
  port: string | null
  parameterValues: Record<string, string | number | boolean>
  resultSha256: string | null
}

export function readConclusionEvidence(
  metricDefinition: Record<string, unknown> | undefined,
): ParsedConclusionEvidence | null {
  const raw = metricDefinition?.conclusion_evidence
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) {
    return null
  }
  const rec = raw as Record<string, unknown>
  const rawParams = rec.parameter_values
  const parameterValues: Record<string, string | number | boolean> = {}
  if (typeof rawParams === 'object' && rawParams !== null && !Array.isArray(rawParams)) {
    for (const [k, v] of Object.entries(rawParams as Record<string, unknown>)) {
      if (typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean') {
        parameterValues[k] = v
      }
    }
  }
  return {
    authoringMode: typeof rec.authoring_mode === 'string' ? rec.authoring_mode : null,
    notice: typeof rec.notice === 'string' ? rec.notice : null,
    runId: typeof rec.run_id === 'string' ? rec.run_id : null,
    canvasVersion: typeof rec.canvas_version === 'number' ? rec.canvas_version : null,
    nodeId: typeof rec.node_id === 'string' ? rec.node_id : null,
    port: typeof rec.port === 'string' ? rec.port : null,
    parameterValues,
    resultSha256: typeof rec.result_sha256 === 'string' ? rec.result_sha256 : null,
  }
}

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
  if (blockType === ReportBlockBlockType.image) {
    return {
      block_id: blockId,
      block_type: blockType,
      title: '分析配图',
      image_file_id: null,
      image_alt: '',
      image_caption: '',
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
      canvas_id: defaultCanvas?.id ?? null,
      node_id: defaultCanvas?.nodeId || null,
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
      const hasInlineImage = hasRichTextInlineImage(block.content)
      if (!plain && !cleanTitle && !hasInlineImage) {
        return { ok: false, error: `${idxLabel}（富文本块）请填写标题、正文内容或插入受控图片` }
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

    if (block.block_type === ReportBlockBlockType.image) {
      const cleanImageFileId = block.image_file_id?.trim() || null
      if (!cleanImageFileId) {
        return { ok: false, error: `${idxLabel}（受控图片块）请先上传受控图片` }
      }
      normalized.push({
        block_id: cleanId,
        block_type: block.block_type,
        title: cleanTitle,
        image_file_id: cleanImageFileId,
        image_alt: block.image_alt?.trim() || null,
        image_caption: block.image_caption?.trim() || null,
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
      const candidateBlock: ReportBlock = {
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
      }
      if (aiConclusionRequiresBinding(candidateBlock) && !candidateBlock.canvas_id) {
        return {
          ok: false,
          error: `${idxLabel}（AI 结论块）属于事实/统计发现或标题/正文含数值断言，必须绑定有效画布与节点运行依据；纯文字评注请改用富文本块`,
        }
      }
      normalized.push(candidateBlock)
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
