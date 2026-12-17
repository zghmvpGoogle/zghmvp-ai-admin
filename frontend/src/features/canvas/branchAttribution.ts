/**
 * 双分支口径差异自动归因引擎（#413 / BL-014A，ADR 0024 Q23/Q45）。
 *
 * 严格区分两类信息：
 * 1. confirmedDiffs（已证实的结构与配置差异）：直接从画布真实有向 DAG 连通路径、节点类型与配置比对得出；
 * 2. unverifiedHypotheses（待验证的可能成因，非已证实因果）：基于已证实配置差异与结果数值差异给出的业务排查方向，
 *    明确提示需结合逐行差异核查验证，绝不将配置差异直接宣称为已证明的唯一因果。
 */

import type { AggregateNode, DatasetItem, Edge, Plan } from '@/api/generated/model'
import type { BranchComparisonReport } from './BranchCompareDrawer'
import { isSource, nodeDisplayName, safeAncestors, type Step } from './model'
import type { Catalogue } from './schema'

export type AttributionCategory =
  'source' | 'filter' | 'deduplicate' | 'aggregation' | 'standardize' | 'join' | 'cleaning' | 'transform'

export interface ConfirmedStructureDiff {
  id: string
  category: AttributionCategory
  title: string
  leftSummary: string
  rightSummary: string
  detail: string
}

export interface UnverifiedHypothesis {
  id: string
  title: string
  explanation: string
}

export interface BranchAttributionResult {
  /** 两条分支是否共享同一上游数据源集合。 */
  sharedSources: boolean
  /** 两条分支共用的上游祖先节点数量（含共享数据源）。 */
  commonAncestorCount: number
  /** 已证实的结构与配置差异（纯确定性拓扑与配置核对）。 */
  confirmedDiffs: ConfirmedStructureDiff[]
  /** 待验证的可能成因（明确标注为非已证实因果，需结合逐行差异或中间节点核查确认）。 */
  unverifiedHypotheses: UnverifiedHypothesis[]
  /** 归因局限与核查提示（如多处差异并存、样本截断、受保护隐藏等）。 */
  caveats: string[]
}

const OP_LABELS: Record<string, string> = {
  eq: '=',
  ne: '≠',
  gt: '>',
  ge: '≥',
  lt: '<',
  le: '≤',
}

function summarizeNodeConfig(node: Step, datasets?: readonly DatasetItem[]): string {
  switch (node.type) {
    case 'dataset': {
      const ds = datasets?.find((d) => d.id === node.config.dataset_id)
      return ds ? `数据集「${ds.name}」` : `数据集 ${node.config.dataset_id.slice(0, 8)}`
    }
    case 'excel':
      return `临时表格（${String(Object.keys(node.config.columns).length)} 列）`
    case 'filter':
    case 'split': {
      const rawOp = node.config.op ?? 'eq'
      const op = OP_LABELS[rawOp] ?? rawOp
      const rhs = node.config.parameter ? `参数 $${node.config.parameter}` : String(node.config.value ?? '')
      return `${node.config.column} ${op} ${rhs}`
    }
    case 'deduplicate':
      return `按 ${node.config.keys.join('、')} 去重（优先保留 ${node.config.order_by} ${node.config.descending ? '较大' : '较小'}值）`
    case 'aggregate': {
      const groups = (node.config.groups ?? []).length > 0 ? (node.config.groups ?? []).join('、') : '全表汇总'
      const measures = node.config.measures.map((m) => `${m.op}(${m.column ?? '*'})→${m.alias}`).join('，')
      return `分组[${groups}] · 聚合[${measures}]`
    }
    case 'standardize': {
      const rs = node.config.rule_set_id
        ? `规则集 ${node.config.rule_set_id.slice(0, 8)} v${String(node.config.rule_version ?? '最新')}`
        : `内联 ${String(node.config.rules.length)} 条规则`
      return `列 ${node.config.column}（${rs}）`
    }
    case 'join':
      return `${node.config.how ?? 'inner'} 关联（${node.config.left_key} = ${node.config.right_key}）`
    case 'missing_values':
      return `列 ${node.config.column} 空值处理（${node.config.action ?? 'drop'}）`
    case 'clean':
      return `列 ${node.config.column} 清洗（${node.config.action}${node.config.filter_outliers ? ' · 过滤异常行' : ''}）`
    case 'formula':
      return `计算列 ${node.config.alias} = ${node.config.expression}`
    case 'anomaly_detect':
      return `异常检测（${node.config.value_column} · ${node.config.method ?? 'mad_z'}）`
    case 'org_match':
      return `组织匹配（${node.config.mode ?? 'employee_no'} · ${node.config.left_key}）`
    case 'subflow':
      return `子流程「${node.config.subflow_name}」v${String(node.config.subflow_version)}`
    default:
      return `${node.type} 节点`
  }
}

function stableNodeSignature(node: Step): string {
  const entries = Object.entries(node).filter(([key]) => key !== 'id' && key !== 'label')
  return JSON.stringify(Object.fromEntries(entries))
}

function sourceKeyOf(node: Step): string | null {
  if (node.type === 'dataset') {
    return node.config.dataset_id ? `dataset:${node.config.dataset_id}` : null
  }
  if (node.type === 'excel') {
    return `excel:${node.id}`
  }
  return null
}

function extractSourceIdentity(nodes: readonly Step[]): string[] {
  return nodes
    .map((n) => sourceKeyOf(n))
    .filter((k): k is string => k !== null)
    .sort()
}

function findIncomingPortForNode(edges: readonly Edge[], ancestorIds: ReadonlySet<string>, nodeId: string): string[] {
  return edges
    .filter((e) => e.target === nodeId && ancestorIds.has(e.source))
    .map((e) => `${e.source}:${e.source_port}->${e.target_port}`)
    .sort()
}

function buildAdjacency(edges: readonly Edge[], allowedIds: ReadonlySet<string>): Map<string, string[]> {
  const adj = new Map<string, string[]>()
  for (const edge of edges) {
    if (!allowedIds.has(edge.source) || !allowedIds.has(edge.target)) continue
    const list = adj.get(edge.source) ?? []
    list.push(edge.target)
    adj.set(edge.source, list)
  }
  return adj
}

function isReachable(adj: ReadonlyMap<string, readonly string[]>, startId: string, targetId: string): boolean {
  if (startId === targetId) return false
  const visited = new Set<string>([startId])
  const queue: string[] = [startId]
  while (queue.length > 0) {
    const current = queue.shift()
    if (!current) continue
    for (const next of adj.get(current) ?? []) {
      if (next === targetId) return true
      if (!visited.has(next)) {
        visited.add(next)
        queue.push(next)
      }
    }
  }
  return false
}

/**
 * 基于分支真实有向连线判断筛选（filter/split）与去重（deduplicate）的先后关系，
 * 绝不按数组下标推断；并行分支（互不可达）或交错多次出现时返回 null。
 */
function directedFilterDedupOrder(
  edges: readonly Edge[],
  chain: readonly Step[],
  allowedIds: ReadonlySet<string>,
): 'filter_before_dedup' | 'dedup_before_filter' | null {
  const filters = chain.filter((n) => n.type === 'filter' || n.type === 'split')
  const dedups = chain.filter((n) => n.type === 'deduplicate')
  if (filters.length === 0 || dedups.length === 0) return null
  const adj = buildAdjacency(edges, allowedIds)
  let sawFilterBeforeDedup = false
  let sawDedupBeforeFilter = false
  for (const f of filters) {
    for (const d of dedups) {
      if (isReachable(adj, f.id, d.id)) sawFilterBeforeDedup = true
      if (isReachable(adj, d.id, f.id)) sawDedupBeforeFilter = true
    }
  }
  if (sawFilterBeforeDedup && sawDedupBeforeFilter) return null
  if (sawFilterBeforeDedup) return 'filter_before_dedup'
  if (sawDedupBeforeFilter) return 'dedup_before_filter'
  return null
}

interface DirectAvgLineage {
  kind: 'direct'
  sourceKey: string
  rawColumn: string
  outputAlias: string
  aggNodeId: string
}

interface TwoStageAvgLineage {
  kind: 'two_stage'
  sourceKey: string
  rawColumn: string
  intermediateAlias: string
  outputAlias: string
  firstAggId: string
  secondAggId: string
}

type ColumnOriginHit =
  | { kind: 'source'; sourceKey: string; column: string; nodeId: string }
  | { kind: 'aggregate'; node: AggregateNode; column: string }

function singleIncomingEdge(edges: readonly Edge[], nodeId: string): Edge | null {
  const incoming = edges.filter((e) => e.target === nodeId)
  return incoming.length === 1 ? (incoming[0] ?? null) : null
}

/**
 * 沿单一连通有向路径回溯列血缘；遇到多输入合流（join/lookup/union）或不可透明解析节点
 * （sql/python/subflow/formula 覆盖等）立即停止并返回 null，防止误将不相关并行分支或派生列串接。
 */
function traceColumnOrigin(
  edges: readonly Edge[],
  nodeMap: ReadonlyMap<string, Step>,
  startNodeId: string,
  startColumn: string,
  options: { allowRowCleaningOnTargetCol: boolean },
): ColumnOriginHit | null {
  let currentId: string | null = startNodeId
  let currentCol = startColumn
  const visited = new Set<string>()

  while (currentId) {
    const visitKey = `${currentId}:${currentCol}`
    if (visited.has(visitKey)) return null
    visited.add(visitKey)

    const node = nodeMap.get(currentId)
    if (!node) return null

    if (isSource(node)) {
      const sk = sourceKeyOf(node)
      return sk ? { kind: 'source', sourceKey: sk, column: currentCol, nodeId: node.id } : null
    }

    if (node.type === 'aggregate') {
      return { kind: 'aggregate', node, column: currentCol }
    }

    const inEdge = singleIncomingEdge(edges, node.id)
    if (!inEdge) return null

    switch (node.type) {
      case 'filter':
      case 'split':
      case 'sort':
      case 'deduplicate':
      case 'validate_unique':
      case 'output':
      case 'chart':
        currentId = inEdge.source
        break
      case 'select_rename': {
        const entries = Object.entries(node.config.columns).filter(([, renamed]) => renamed === currentCol)
        if (entries.length !== 1 || !entries[0]) return null
        currentCol = entries[0][0]
        currentId = inEdge.source
        break
      }
      case 'formula':
      case 'post_calc':
        if (node.config.alias === currentCol) return null
        currentId = inEdge.source
        break
      case 'window_stats': {
        const outCol = node.config.output_column?.trim() || `${node.config.value_column}_${node.config.metric}`
        if (outCol === currentCol) return null
        currentId = inEdge.source
        break
      }
      case 'clean': {
        const outCol =
          node.config.output_column?.trim() ||
          (node.config.action === 'outlier_flag' ? `${node.config.column}_is_outlier` : node.config.column)
        if (outCol === currentCol) {
          if (!options.allowRowCleaningOnTargetCol) return null
          if (node.config.action === 'outlier_flag' && node.config.column !== currentCol) return null
          currentCol = node.config.column
        }
        currentId = inEdge.source
        break
      }
      case 'standardize': {
        const outCol = node.config.output_column?.trim() || node.config.column
        if (
          outCol === currentCol ||
          currentCol === `${node.config.column}_confidence` ||
          currentCol === `${node.config.column}_candidates`
        ) {
          return null
        }
        currentId = inEdge.source
        break
      }
      case 'trim':
      case 'convert_type':
      case 'missing_values':
        if (node.config.column === currentCol && !options.allowRowCleaningOnTargetCol) return null
        currentId = inEdge.source
        break
      case 'org_match': {
        const prefix = node.config.output_prefix || 'matched_'
        if (currentCol.startsWith(prefix)) return null
        currentId = inEdge.source
        break
      }
      default:
        // join / lookup / union / sql / python / subflow / ML 节点等不穿透回溯，防止并行分支或黑盒改写误判
        return null
    }
  }

  return null
}

/**
 * 从分支末端沿单一连通路径定位末端聚合节点（允许末端经 chart/output/sort/filter/select_rename 透传），
 * 并严格验证其 avg 度量是否直接追溯至来源列（direct）或上游同一路径上的 avg 度量（two_stage）。
 */
function extractBranchAvgLineages(
  plan: Plan,
  nodeMap: ReadonlyMap<string, Step>,
  terminalNodeId: string,
): { direct: DirectAvgLineage[]; twoStage: TwoStageAvgLineage[] } {
  const direct: DirectAvgLineage[] = []
  const twoStage: TwoStageAvgLineage[] = []

  // 沿末端单一透传节点向上定位最近聚合节点，并记录沿途 select_rename 映射（aggAlias -> outputAlias）
  let cursorId: string | null = terminalNodeId
  const visited = new Set<string>()
  const renameSteps: Array<Record<string, string>> = []
  let terminalAgg: AggregateNode | null = null

  while (cursorId) {
    if (visited.has(cursorId)) break
    visited.add(cursorId)
    const node = nodeMap.get(cursorId)
    if (!node) break
    if (node.type === 'aggregate') {
      terminalAgg = node
      break
    }
    const inEdge = singleIncomingEdge(plan.edges, node.id)
    if (!inEdge) break
    if (node.type === 'select_rename') {
      const mapping: Record<string, string> = {}
      for (const [k, v] of Object.entries(node.config.columns)) {
        if (typeof v === 'string') mapping[k] = v
      }
      renameSteps.push(mapping)
      cursorId = inEdge.source
    } else if (
      node.type === 'chart' ||
      node.type === 'output' ||
      node.type === 'sort' ||
      node.type === 'filter' ||
      node.type === 'split' ||
      node.type === 'formula' ||
      node.type === 'post_calc'
    ) {
      cursorId = inEdge.source
    } else {
      break
    }
  }

  if (!terminalAgg) return { direct, twoStage }

  const aggInEdge = singleIncomingEdge(plan.edges, terminalAgg.id)
  if (!aggInEdge) return { direct, twoStage }

  const resolveOutputAlias = (aggAlias: string): string | null => {
    let current = aggAlias
    for (let i = renameSteps.length - 1; i >= 0; i -= 1) {
      const mapping = renameSteps[i]
      if (!mapping) continue
      const mapped = mapping[current]
      if (!mapped) return null
      current = mapped
    }
    return current
  }

  for (const m2 of terminalAgg.config.measures) {
    if (m2.op !== 'avg' || !m2.column) continue
    const outputAlias = resolveOutputAlias(m2.alias)
    if (!outputAlias) continue

    // 1. 检查是否严格来自同一连通路径的上游 avg 预聚合
    const strictUpstream = traceColumnOrigin(plan.edges, nodeMap, aggInEdge.source, m2.column, {
      allowRowCleaningOnTargetCol: false,
    })
    if (strictUpstream?.kind === 'aggregate') {
      const upstreamAgg = strictUpstream.node
      const upstreamMeasure = upstreamAgg.config.measures.find((m) => m.alias === strictUpstream.column)
      // 仅当上游被引用度量本身明确为 avg（绝非 sum/count/min/max 或分组列）时才继续追溯原始列
      if (upstreamMeasure && upstreamMeasure.op === 'avg' && upstreamMeasure.column) {
        const upstreamInEdge = singleIncomingEdge(plan.edges, upstreamAgg.id)
        if (upstreamInEdge) {
          const rawOrigin = traceColumnOrigin(plan.edges, nodeMap, upstreamInEdge.source, upstreamMeasure.column, {
            allowRowCleaningOnTargetCol: true,
          })
          if (rawOrigin?.kind === 'source') {
            twoStage.push({
              kind: 'two_stage',
              sourceKey: rawOrigin.sourceKey,
              rawColumn: rawOrigin.column,
              intermediateAlias: upstreamMeasure.alias,
              outputAlias,
              firstAggId: upstreamAgg.id,
              secondAggId: terminalAgg.id,
            })
          }
        }
      }
      continue
    }

    // 2. 否则检查是否直接追溯至单一数据源原始列（不经过任何中间聚合）
    const directOrigin = traceColumnOrigin(plan.edges, nodeMap, aggInEdge.source, m2.column, {
      allowRowCleaningOnTargetCol: true,
    })
    if (directOrigin?.kind === 'source') {
      direct.push({
        kind: 'direct',
        sourceKey: directOrigin.sourceKey,
        rawColumn: directOrigin.column,
        outputAlias,
        aggNodeId: terminalAgg.id,
      })
    }
  }

  return { direct, twoStage }
}

function findProvenTwoStageAvgPair(
  leftLineages: { direct: DirectAvgLineage[]; twoStage: TwoStageAvgLineage[] },
  rightLineages: { direct: DirectAvgLineage[]; twoStage: TwoStageAvgLineage[] },
): { twoStageSide: 'left' | 'right'; twoStage: TwoStageAvgLineage; direct: DirectAvgLineage } | null {
  for (const ts of leftLineages.twoStage) {
    const matched = rightLineages.direct.find((d) => d.sourceKey === ts.sourceKey && d.rawColumn === ts.rawColumn)
    if (matched) return { twoStageSide: 'left', twoStage: ts, direct: matched }
  }
  for (const ts of rightLineages.twoStage) {
    const matched = leftLineages.direct.find((d) => d.sourceKey === ts.sourceKey && d.rawColumn === ts.rawColumn)
    if (matched) return { twoStageSide: 'right', twoStage: ts, direct: matched }
  }
  return null
}

/**
 * 基于真实画布拓扑与双分支结果报告，生成「已证实的结构与配置差异」和「待验证的可能成因」归因报告。
 */
export function computeBranchAttribution(params: {
  plan: Plan
  leftNodeId: string
  leftPort?: string
  rightNodeId: string
  rightPort?: string
  report?: BranchComparisonReport | null
  specs?: Catalogue
  datasets?: readonly DatasetItem[]
}): BranchAttributionResult {
  const { plan, leftNodeId, leftPort = 'output', rightNodeId, rightPort = 'output', report, specs, datasets } = params

  const nodeMap = new Map<string, Step>(plan.nodes.map((n) => [n.id, n]))
  const leftChain = safeAncestors(plan, leftNodeId)
  const rightChain = safeAncestors(plan, rightNodeId)
  const leftIdSet = new Set(leftChain.map((n) => n.id))
  const rightIdSet = new Set(rightChain.map((n) => n.id))

  const commonAncestorIds = new Set([...leftIdSet].filter((id) => rightIdSet.has(id)))
  const leftUnique = leftChain.filter((n) => !commonAncestorIds.has(n.id))
  const rightUnique = rightChain.filter((n) => !commonAncestorIds.has(n.id))

  const confirmedDiffs: ConfirmedStructureDiff[] = []
  const unverifiedHypotheses: UnverifiedHypothesis[] = []
  const caveats: string[] = []

  // 1. 来源差异核查
  const leftSources = extractSourceIdentity(leftChain)
  const rightSources = extractSourceIdentity(rightChain)
  const sharedSources =
    leftSources.length === rightSources.length && leftSources.every((s, idx) => s === rightSources[idx])

  if (!sharedSources) {
    confirmedDiffs.push({
      id: 'source-diff',
      category: 'source',
      title: '上游输入数据源不同',
      leftSummary:
        leftChain
          .filter((n) => isSource(n))
          .map((n) => summarizeNodeConfig(n, datasets))
          .join(' + ') || '无来源',
      rightSummary:
        rightChain
          .filter((n) => isSource(n))
          .map((n) => summarizeNodeConfig(n, datasets))
          .join(' + ') || '无来源',
      detail: '两条分支引用的底层数据集或临时表格集合不一致。',
    })
  }

  // 2. 分流端口差异核查（例如同源 SplitNode 分别走 matched 与 unmatched）
  const leftSplitEdges = plan.edges.filter(
    (e) => leftIdSet.has(e.source) && leftIdSet.has(e.target) && nodeMap.get(e.source)?.type === 'split',
  )
  const rightSplitEdges = plan.edges.filter(
    (e) => rightIdSet.has(e.source) && rightIdSet.has(e.target) && nodeMap.get(e.source)?.type === 'split',
  )
  const leftSplitPorts = new Set(leftSplitEdges.map((e) => `${e.source}:${e.source_port}`))
  const rightSplitPorts = new Set(rightSplitEdges.map((e) => `${e.source}:${e.source_port}`))
  if (
    (leftSplitPorts.size > 0 || rightSplitPorts.size > 0 || leftNodeId === rightNodeId) &&
    (leftPort !== rightPort ||
      [...leftSplitPorts].some((p) => !rightSplitPorts.has(p)) ||
      [...rightSplitPorts].some((p) => !leftSplitPorts.has(p)))
  ) {
    confirmedDiffs.push({
      id: 'split-port-diff',
      category: 'filter',
      title: '分流端口或分支出口不同',
      leftSummary: leftSplitPorts.size > 0 ? [...leftSplitPorts].join('、') : `${leftNodeId}:${leftPort}`,
      rightSummary: rightSplitPorts.size > 0 ? [...rightSplitPorts].join('、') : `${rightNodeId}:${rightPort}`,
      detail: '两条分支从分流节点或目标节点取用了不同的输出端口（如命中分支与未命中分支）。',
    })
  }

  // 3. 筛选条件差异
  const leftFilters = leftUnique.filter((n) => n.type === 'filter' || n.type === 'split')
  const rightFilters = rightUnique.filter((n) => n.type === 'filter' || n.type === 'split')
  const leftFilterSigs = leftFilters.map(stableNodeSignature).sort()
  const rightFilterSigs = rightFilters.map(stableNodeSignature).sort()
  if (JSON.stringify(leftFilterSigs) !== JSON.stringify(rightFilterSigs)) {
    confirmedDiffs.push({
      id: 'filter-diff',
      category: 'filter',
      title: '筛选/分流条件配置不同',
      leftSummary:
        leftFilters.length > 0 ? leftFilters.map((n) => summarizeNodeConfig(n, datasets)).join('；') : '无额外筛选',
      rightSummary:
        rightFilters.length > 0 ? rightFilters.map((n) => summarizeNodeConfig(n, datasets)).join('；') : '无额外筛选',
      detail: '两支在分叉后施加的筛选条件、比较符或阈值不同。',
    })
  }

  // 4. 去重差异与基于有向可达性的「先筛选再去重 vs 先去重再筛选」顺序差异
  const leftDedups = leftUnique.filter((n) => n.type === 'deduplicate')
  const rightDedups = rightUnique.filter((n) => n.type === 'deduplicate')
  const leftDedupSigs = leftDedups.map(stableNodeSignature).sort()
  const rightDedupSigs = rightDedups.map(stableNodeSignature).sort()
  if (JSON.stringify(leftDedupSigs) !== JSON.stringify(rightDedupSigs)) {
    confirmedDiffs.push({
      id: 'dedup-diff',
      category: 'deduplicate',
      title: '去重步骤或去重口径不同',
      leftSummary:
        leftDedups.length > 0 ? leftDedups.map((n) => summarizeNodeConfig(n, datasets)).join('；') : '未配置去重',
      rightSummary:
        rightDedups.length > 0 ? rightDedups.map((n) => summarizeNodeConfig(n, datasets)).join('；') : '未配置去重',
      detail: '一支包含去重或去重键/保留优先级与另一支不同。',
    })
  }
  const orderA = directedFilterDedupOrder(plan.edges, leftChain, leftIdSet)
  const orderB = directedFilterDedupOrder(plan.edges, rightChain, rightIdSet)
  if (orderA && orderB && orderA !== orderB) {
    confirmedDiffs.push({
      id: 'filter-dedup-order-diff',
      category: 'deduplicate',
      title: '筛选与去重执行顺序相反',
      leftSummary: orderA === 'filter_before_dedup' ? '先筛选、后去重' : '先去重、后筛选',
      rightSummary: orderB === 'filter_before_dedup' ? '先筛选、后去重' : '先去重、后筛选',
      detail: '同一键跨类别或跨条件重复时，先筛选再去重与先去重再筛选会保留不同样本集合。',
    })
  }

  // 5. 聚合粒度与严格血缘核验的「同源同列：先组均值再平均 vs 明细直接平均」
  const leftAggs = leftChain.filter((n) => n.type === 'aggregate')
  const rightAggs = rightChain.filter((n) => n.type === 'aggregate')
  const leftAggSigs = leftAggs.map(stableNodeSignature).sort()
  const rightAggSigs = rightAggs.map(stableNodeSignature).sort()

  const leftAvgLineages = extractBranchAvgLineages(plan, nodeMap, leftNodeId)
  const rightAvgLineages = extractBranchAvgLineages(plan, nodeMap, rightNodeId)
  const provenTwoStagePair = findProvenTwoStageAvgPair(leftAvgLineages, rightAvgLineages)

  if (provenTwoStagePair) {
    const { twoStageSide, twoStage, direct } = provenTwoStagePair
    confirmedDiffs.push({
      id: 'two-stage-avg-diff',
      category: 'aggregation',
      title: `聚合层级不同（列 ${twoStage.rawColumn}）：先组均值再平均 vs 直接按明细取均值`,
      leftSummary: leftAggs.map((n) => summarizeNodeConfig(n, datasets)).join(' → '),
      rightSummary: rightAggs.map((n) => summarizeNodeConfig(n, datasets)).join(' → '),
      detail:
        twoStageSide === 'left'
          ? `基准分支 A 对同源列「${twoStage.rawColumn}」执行了两阶段均值聚合（先按中间维度求组均值「${twoStage.intermediateAlias}」，再对其求均值「${twoStage.outputAlias}」，各组等权）；对比分支 B 直接对明细列「${direct.rawColumn}」求均值「${direct.outputAlias}」（按记录数加权）。`
          : `基准分支 A 直接对明细列「${direct.rawColumn}」求均值「${direct.outputAlias}」（按记录数加权）；对比分支 B 对同源列「${twoStage.rawColumn}」执行了两阶段均值聚合（先按中间维度求组均值「${twoStage.intermediateAlias}」，再对其求均值「${twoStage.outputAlias}」，各组等权）。`,
    })
  } else if (JSON.stringify(leftAggSigs) !== JSON.stringify(rightAggSigs)) {
    confirmedDiffs.push({
      id: 'agg-diff',
      category: 'aggregation',
      title: '聚合分组维度或指标算子不同',
      leftSummary:
        leftAggs.length > 0 ? leftAggs.map((n) => summarizeNodeConfig(n, datasets)).join(' → ') : '未聚合（明细级）',
      rightSummary:
        rightAggs.length > 0 ? rightAggs.map((n) => summarizeNodeConfig(n, datasets)).join(' → ') : '未聚合（明细级）',
      detail: '两条分支的聚合分组列、度量函数（如 sum/avg/count）或聚合次数不一致。',
    })
  }

  // 6. 业务标准化规则 / 规则版本差异
  const leftStds = leftUnique.filter((n) => n.type === 'standardize')
  const rightStds = rightUnique.filter((n) => n.type === 'standardize')
  if (
    JSON.stringify(leftStds.map(stableNodeSignature).sort()) !==
    JSON.stringify(rightStds.map(stableNodeSignature).sort())
  ) {
    confirmedDiffs.push({
      id: 'standardize-diff',
      category: 'standardize',
      title: '业务标准化规则或锁定版本不同',
      leftSummary:
        leftStds.length > 0 ? leftStds.map((n) => summarizeNodeConfig(n, datasets)).join('；') : '未配置标准化规则',
      rightSummary:
        rightStds.length > 0 ? rightStds.map((n) => summarizeNodeConfig(n, datasets)).join('；') : '未配置标准化规则',
      detail: '标准化映射规则或引用的规则集版本号不同，会改变分组归并口径。',
    })
  }

  // 7. 关联方式 / 关联键差异
  const leftJoins = leftUnique.filter((n) => n.type === 'join' || n.type === 'org_match')
  const rightJoins = rightUnique.filter((n) => n.type === 'join' || n.type === 'org_match')
  if (
    JSON.stringify(leftJoins.map(stableNodeSignature).sort()) !==
    JSON.stringify(rightJoins.map(stableNodeSignature).sort())
  ) {
    confirmedDiffs.push({
      id: 'join-diff',
      category: 'join',
      title: '关联方式、关联键或组织匹配口径不同',
      leftSummary:
        leftJoins.length > 0 ? leftJoins.map((n) => summarizeNodeConfig(n, datasets)).join('；') : '无额外关联',
      rightSummary:
        rightJoins.length > 0 ? rightJoins.map((n) => summarizeNodeConfig(n, datasets)).join('；') : '无额外关联',
      detail: '如 inner 与 left 关联、不同关联键或冲突处理策略会直接改变未匹配行的保留与行数。',
    })
  }

  // 8. 清洗 / 空值 / 异常过滤差异
  const cleanTypes = new Set<Step['type']>(['missing_values', 'clean', 'trim', 'convert_type', 'anomaly_detect'])
  const leftCleans = leftUnique.filter((n) => cleanTypes.has(n.type))
  const rightCleans = rightUnique.filter((n) => cleanTypes.has(n.type))
  if (
    JSON.stringify(leftCleans.map(stableNodeSignature).sort()) !==
    JSON.stringify(rightCleans.map(stableNodeSignature).sort())
  ) {
    confirmedDiffs.push({
      id: 'clean-diff',
      category: 'cleaning',
      title: '数据清洗、空值填充或异常过滤配置不同',
      leftSummary:
        leftCleans.length > 0 ? leftCleans.map((n) => summarizeNodeConfig(n, datasets)).join('；') : '无额外清洗',
      rightSummary:
        rightCleans.length > 0 ? rightCleans.map((n) => summarizeNodeConfig(n, datasets)).join('；') : '无额外清洗',
      detail: '空值删除/填充、异常值过滤或类型转换差异会影响参与后续统计的有效样本与数值。',
    })
  }

  // 9. 其他变换节点差异（formula / select / sort / subflow / python / sql / ratio / window_stats）
  const coveredTypes = new Set<Step['type']>([
    'dataset',
    'excel',
    'filter',
    'split',
    'deduplicate',
    'aggregate',
    'standardize',
    'join',
    'org_match',
    'missing_values',
    'clean',
    'trim',
    'convert_type',
    'anomaly_detect',
    'chart',
    'output',
  ])
  const leftOther = leftUnique.filter((n) => !coveredTypes.has(n.type))
  const rightOther = rightUnique.filter((n) => !coveredTypes.has(n.type))
  if (
    JSON.stringify(leftOther.map(stableNodeSignature).sort()) !==
    JSON.stringify(rightOther.map(stableNodeSignature).sort())
  ) {
    confirmedDiffs.push({
      id: 'other-transform-diff',
      category: 'transform',
      title: '其他计算或变换步骤不同',
      leftSummary:
        leftOther.length > 0
          ? leftOther
              .map((n) => `${nodeDisplayName(plan, n.id, specs)}（${summarizeNodeConfig(n, datasets)}）`)
              .join('；')
          : '无额外计算步骤',
      rightSummary:
        rightOther.length > 0
          ? rightOther
              .map((n) => `${nodeDisplayName(plan, n.id, specs)}（${summarizeNodeConfig(n, datasets)}）`)
              .join('；')
          : '无额外计算步骤',
      detail: '两条分支在公式列、子流程、自定义代码或窗口/占比步骤上存在配置差异。',
    })
  }

  // 10. 若所有节点配置看似一致，检查连线端口映射是否不同
  if (confirmedDiffs.length === 0 && leftNodeId !== rightNodeId) {
    const leftPorts = leftUnique.flatMap((n) => findIncomingPortForNode(plan.edges, leftIdSet, n.id))
    const rightPorts = rightUnique.flatMap((n) => findIncomingPortForNode(plan.edges, rightIdSet, n.id))
    if (JSON.stringify(leftPorts) !== JSON.stringify(rightPorts)) {
      confirmedDiffs.push({
        id: 'topology-wiring-diff',
        category: 'transform',
        title: '上游连线拓扑不同',
        leftSummary: `分叉后共 ${String(leftUnique.length)} 个节点`,
        rightSummary: `分叉后共 ${String(rightUnique.length)} 个节点`,
        detail: '节点类型与配置相近，但连线顺序或端口绑定存在差异。',
      })
    }
  }

  // --- 以下严格归类为「待验证的可能成因（非已证实因果）」---
  const hasRowDelta =
    report?.rowCountDelta !== null && report?.rowCountDelta !== undefined && report.rowCountDelta !== 0
  const hasMeasureDelta = Boolean(
    report?.measureDiffs.some(
      (m) => (m.deltaSum !== null && m.deltaSum !== 0) || (m.deltaAvg !== null && m.deltaAvg !== 0),
    ),
  )

  if (provenTwoStagePair && hasMeasureDelta) {
    unverifiedHypotheses.push({
      id: 'hyp-group-weighting',
      title: '待验证成因：分组样本量不均衡导致「组均值」与「明细加权均值」偏离',
      explanation: `当各中间分组包含的原始记录条数不一致时，对列「${provenTwoStagePair.twoStage.rawColumn}」先求组均值再平均会给予小分组与大分组同等权重，而直接对明细求均值按各组记录数加权，二者可能因此产生偏离。请对照中间聚合节点的各组样本量核实业务所需口径。`,
    })
  }

  if (confirmedDiffs.some((d) => d.category === 'deduplicate') && (hasRowDelta || hasMeasureDelta)) {
    unverifiedHypotheses.push({
      id: 'hyp-dedup-impact',
      title: '待验证成因：重复记录剔除或保留规则改变样本权重',
      explanation:
        '去重差异可能移除了重复采集/重复上报行，从而影响行数及均值/合计。建议打开对应去重节点的「逐行差异核查」确认被删除行的重复键与保留优先级是否符合业务口径。',
    })
  }

  if (confirmedDiffs.some((d) => d.category === 'filter') && (hasRowDelta || hasMeasureDelta)) {
    unverifiedHypotheses.push({
      id: 'hyp-filter-scope',
      title: '待验证成因：样本筛选范围或阈值不同引起样本组成变化',
      explanation:
        '筛选条件或分流端口不同会改变进入汇总的样本集合，建议在筛选节点的「逐行差异核查」中复核被过滤掉的记录明细。',
    })
  }

  if (confirmedDiffs.some((d) => d.category === 'standardize') && (hasRowDelta || hasMeasureDelta)) {
    unverifiedHypotheses.push({
      id: 'hyp-standardize-grouping',
      title: '待验证成因：标准化映射口径差异导致同义值归并或未匹配拆分',
      explanation:
        '不同规则版本或映射表会把原始别称归入不同标准类目，进而影响分组行数与各组汇总值；建议查看标准化节点的「修改前后对照」与「未匹配」明细核实。',
    })
  }

  if (confirmedDiffs.some((d) => d.category === 'join') && (hasRowDelta || hasMeasureDelta)) {
    unverifiedHypotheses.push({
      id: 'hyp-join-unmatched',
      title: '待验证成因：未匹配键丢弃/保留或关联键基数差异',
      explanation:
        '内连接会丢弃未匹配记录而左连接会保留空值行，可能引起行数与聚合值变化；建议打开关联节点的「逐行差异核查」核对未匹配键。',
    })
  }

  if (confirmedDiffs.some((d) => d.category === 'cleaning') && (hasRowDelta || hasMeasureDelta)) {
    unverifiedHypotheses.push({
      id: 'hyp-cleaning-outliers',
      title: '待验证成因：空值处理或极端异常值剔除影响分母与均值',
      explanation:
        '空值填零会使均值向零移动（正值场景可能拉低，负值场景可能拉高），删空值会缩小分母，过滤异常值会显著改变极值敏感指标；建议结合清洗节点逐行差异核查确认。',
    })
  }

  if (confirmedDiffs.length === 0 && (hasRowDelta || hasMeasureDelta)) {
    unverifiedHypotheses.push({
      id: 'hyp-runtime-diff',
      title: '待验证成因：结构配置一致但两次运行期间数据或输入批次可能已变动',
      explanation:
        '未检测到上游结构与节点配置差异，但观测到数值或行数不同；可能是两条分支分别在不同时间点预览且期间上游数据批次发生变化，建议统一重跑整图确认。',
    })
  }

  // 局限说明（诚实边界）
  if (confirmedDiffs.length >= 2) {
    caveats.push(
      `共识别出 ${String(confirmedDiffs.length)} 处并存的结构/配置差异：仅凭配置比对无法定量拆解各自对结果差值的贡献比例，以上成因均属待验证排查方向，请结合逐行差异核查或控制变量逐项验证。`,
    )
  } else if (confirmedDiffs.length === 1 && unverifiedHypotheses.length > 0) {
    caveats.push(
      '上方「待验证的可能成因」由配置差异推断得出，不构成已证实的因果证明；请结合对应节点的逐行差异核查复核。',
    )
  }
  if (report?.leftTruncated || report?.rightTruncated) {
    caveats.push('至少一个分支的预览结果已被截断，样本度量差值不可直接外推为全量因果结论。')
  }
  if (report?.leftProtected || report?.rightProtected) {
    caveats.push('至少一个分支受涉人隐私保护或小样本抑制限制，仅可比对结构与配置差异，无法进行行级因果验证。')
  }

  return {
    sharedSources,
    commonAncestorCount: commonAncestorIds.size,
    confirmedDiffs,
    unverifiedHypotheses,
    caveats,
  }
}
