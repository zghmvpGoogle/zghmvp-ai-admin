import type { DatasetItem, DatasetModelAccessLevel, NodeResult, NodeStatus } from '@/api/generated/model'
import { formatNumber } from '@/lib/format'
import {
  excelColumnsOf,
  incoming,
  issueMessage,
  nodeDisplayName,
  safeAncestors,
  type Draft,
  type Issue,
  type Step,
} from './model'
import type { Catalogue } from './schema'

// 侧栏只消费目录、连线和终态标记。行、洞察原文、参数、错误正文和业务名称均不参与诊断。
type Output = Pick<
  NodeResult,
  'node_id' | 'port' | 'schema_only' | 'suppressed' | 'protected_display' | 'small_groups'
> & {
  truncated?: boolean | null
}
interface Selection {
  current: Draft
  specs: Catalogue
  dataset?: DatasetItem
  port?: string
  problem?: Issue
  running: boolean
  progress: NodeStatus[]
  result?: Output
  started?: number
  candidate: boolean
  personal?: boolean
  grouped?: boolean
}

export interface AssistantContext {
  nodeCode: string
  title: string
  explanation: string
  diagnosis: string
  next: string
  proposal?: string
  failedNode?: string
  approved: boolean
  rowEvidenceApproved?: boolean
  started?: number
}

export interface ExcelSourceSummary {
  nodeId: string
  columns: Record<string, 'dimension' | 'measure'>
  dimensions: string[]
  measures: string[]
}

const MODEL_ACCESS_LABELS: Record<DatasetModelAccessLevel, string> = {
  none: '禁止外发',
  schema: '结构',
  summary: '汇总',
  sample: '样本',
  detail: '明细',
}

export function modelAccessLevelLabel(level?: string | null): string {
  if (!level) return '未标注'
  return Object.hasOwn(MODEL_ACCESS_LABELS, level) ? MODEL_ACCESS_LABELS[level as DatasetModelAccessLevel] : level
}

const DATA_SCOPE_KIND_LABELS: Record<string, string> = {
  schema_only: '仅结构',
  full: '全量汇总',
  sample: '有界样本',
  detail_slice: '有界明细分片',
}

export function dataScopeKindLabel(scopeKind?: string | null): string {
  if (!scopeKind) return '未标注'
  return Object.hasOwn(DATA_SCOPE_KIND_LABELS, scopeKind) ? (DATA_SCOPE_KIND_LABELS[scopeKind] ?? scopeKind) : scopeKind
}

/** 提取画布中当前选中或首个已批准列结构的本地文件（excel）节点信息。 */
export function excelSourceColumns(plan: Draft['plan'], selectedNodeId?: string): ExcelSourceSummary | undefined {
  const excelNodes = plan.nodes.filter((n) => {
    const cols = excelColumnsOf(n)
    return cols !== undefined && Object.keys(cols).length > 0
  })
  if (!excelNodes.length) return undefined
  const target = excelNodes.find((n) => n.id === selectedNodeId) ?? excelNodes[0]
  if (!target) return undefined
  const columns = excelColumnsOf(target)
  if (!columns) return undefined
  const dimensions = Object.entries(columns)
    .filter(([, kind]) => kind === 'dimension')
    .map(([name]) => name)
  const measures = Object.entries(columns)
    .filter(([, kind]) => kind === 'measure')
    .map(([name]) => name)
  return { nodeId: target.id, columns, dimensions, measures }
}

/** 判断当前画布是否为纯文件画布（仅含已配置列结构的本地文件节点，不含数据库数据集节点）。 */
export function hasPureFileSources(plan: Draft['plan']): boolean {
  const hasDatasetNode = plan.nodes.some((n) => n.type === 'dataset')
  return !hasDatasetNode && excelSourceColumns(plan) !== undefined
}

/** 仅内置员工、部门及系统绑定的涉人工号映射表具备可确认的部门维度；非涉人外表不得猜首维为部门。 */
export function hasConfirmedDepartmentDimension(dataset?: DatasetItem): boolean {
  if (!dataset) return false
  return dataset.kind === 'employees' || dataset.kind === 'departments' || dataset.person_related
}

function normalizeQuestion(question: string): string {
  return question
    .normalize('NFKC')
    .replace(/\s+/g, '')
    .replace(/[?。!.！?？]+$/u, '')
    .replace(/^(?:请问|请帮我|帮我|请|能否|能不能|可以帮我),?/, '')
    .replace(/^(?:说明|解释|解读|查看|介绍|看看|分析|列出|描述|总结|看)(?:一下)?[:,]?/, '')
}

export function isDepartmentProposalQuestion(question: string): boolean {
  const normalized = normalizeQuestion(question)
  return /^按部门(?:分组)?(?:统计|汇总)(?:人数|数量|记录数)(?:,?(?:并|再|然后|并用)?(?:画|绘制|生成|做)?(?:一张|个)?柱状图(?:展示)?)?$/.test(
    normalized,
  )
}

const FIELD_TOKEN = '(?:[a-zA-Z_][a-zA-Z0-9_.]{0,63}|[\\u4e00-\\u9fff]{1,24})'
const FIELD_REF = `(?:${FIELD_TOKEN}|[\\[【「\`"(]${FIELD_TOKEN}[\\]】」\`")])`
const CHART_TAIL = '(?:,?(?:并|再|然后|并用)?(?:画|绘制|生成|做)?(?:一张|个)?柱状图(?:展示)?)?'
const FIELD_COUNT_RE = new RegExp(
  `^按(${FIELD_REF})(?:分组)?(?:统计|汇总|计算)?(?:数量|记录数|计数|条数|笔数)${CHART_TAIL}$`,
)
const FIELD_METRIC_RE = new RegExp(
  `^按(${FIELD_REF})(?:分组)?(?:统计|汇总|计算|求)(${FIELD_REF})的?(?:平均值|均值|均价|合计|总和|总额)${CHART_TAIL}$`,
)
const FIELD_PREFIX_OP_RE = new RegExp(
  `^按(${FIELD_REF})(?:分组)?(?:统计|汇总|计算|求)(?:平均|均值|合计|总|总和)(${FIELD_REF})${CHART_TAIL}$`,
)
const GENERIC_DIM_SET = new Set(['部门', '维度', '业务维度', '字段', '列', '分类', '分组', '默认维度', '首个维度'])

export function isFieldProposalQuestion(question: string): boolean {
  const normalized = normalizeQuestion(question)
  if (!normalized || /覆盖率|渗透率|达成率|完成率|转化率|市占率|占有率/.test(normalized)) return false
  for (const re of [FIELD_COUNT_RE, FIELD_METRIC_RE, FIELD_PREFIX_OP_RE]) {
    const match = re.exec(normalized)
    if (match) {
      const group = (match[1] ?? '').replace(/[[\]【】「」`"'()]/g, '').trim()
      if (group && !GENERIC_DIM_SET.has(group)) return true
    }
  }
  return false
}

export function isReadOnlyAnalysisQuestion(question: string): boolean {
  const normalized = normalizeQuestion(question)
  if (!normalized) return false
  if (
    /^(?:(?:当前|这个|这张)?画布(?:的)?(?:结构|流程|节点关系|有什么|做了什么|是怎么连接的|有哪些节点)?|(?:当前|这个)?(?:数据集)?(?:有|包含)?(?:哪些|什么)?(?:可用|可用的|授权的)?(?:数据集|字段|列|维度|度量)(?:有哪些|有什么)?|(?:支持|可以使用|有)?(?:哪些|什么)?节点(?:类型)?(?:有哪些|有什么)?|(?:本次|当前|这个)?(?:节点|分组汇总|汇总|运行|执行|分析)?(?:结果|数据|人数|去重人数|计数)(?:是多少|是什么|如何|有多少|怎么样)?)$/.test(
      normalized,
    )
  ) {
    return true
  }
  // 抽样诊断与明细分片只读核对（不含分组/汇总/画图/改图子句时直接走只读 evidence 通道）
  if (
    /(?:抽样(?:诊断|检查|核查|排查|分析|查看)|样本(?:诊断|检查|核查|分析)|明细分片|核对明细|核查明细|逐行核对|逐行检查|逐行核查|检查异常记录|排查异常记录|检查脏值|排查脏值)/.test(
      normalized,
    ) &&
    !/(?:按.+?(?:统计|汇总|计算|求|画|绘制|去重|匹配|关联|排序)|画.*图|柱状图|折线图|饼图|改为|换成|改成|追加|关联|合并)/.test(
      normalized,
    )
  ) {
    return true
  }
  return false
}

export function isNaturalLanguageProposalQuestion(question: string): boolean {
  const normalized = normalizeQuestion(question)
  if (!normalized) return false
  if (isDepartmentProposalQuestion(question) || isFieldProposalQuestion(question)) return true
  if (isClarificationCandidateQuestion(question)) return false
  // 排除明确只读问答（结构/字段/节点类型/纯汇总结果解读），其余含业务筛选/去重/分流/分组/对比/排序/图表/关联/多轮追问的提问走提案基线
  if (isReadOnlyAnalysisQuestion(question)) {
    return false
  }
  return /(?:只看|仅看|筛选|过滤|限定|只要|排除|去掉|剔除|去重|判重|分流|对比|比较|对比分支|匹配员工|匹配部门|经办|左关联|内关联|关联两张表|降序|升序|从高到低|从低到高|柱状图|折线图|饼图|条形图|分组|统计各|分母用|分子用|改成|改为|换成|再按|再加|补一条|>=|<=|!=|<>|==|[=><]|大于|小于|高于|低于|超过|不超过|不少于|不低于|等于|不等于|按.+?(?:统计|汇总|计算|求|画|绘制|去重|匹配|关联|排序|降序|升序))/.test(
    normalized,
  )
}

export function isClarificationCandidateQuestion(question: string): boolean {
  const normalized = normalizeQuestion(question)
  if (!normalized) return false
  if (/(?:覆盖率|渗透率|达成率|完成率|转化率|市占率|占有率)/.test(normalized) && !normalized.includes('/')) {
    return true
  }
  if (
    /^(?:分组(?:汇总|统计)|做(?:一个|个)?(?:分组)?汇总|汇总一下|按(?:维度|默认维度|首个维度|某个维度).*|(?:画|绘制|生成|做)(?:一张|个)?柱状图(?:展示)?)$/.test(
      normalized,
    )
  ) {
    return true
  }
  if (/(?:同比|环比|按时间(?:统计|汇总|看)|月度趋势|时间趋势|按月(?:趋势|对比))/.test(normalized)) {
    return true
  }
  return /^(?:关联两张表|合并两张表|跨表(?:关联|合并|汇总|统计).*|把文件和库表(?:关联|合并).*)$/.test(normalized)
}

function explain(node: Step, description: string) {
  if (node.type === 'aggregate' && Array.isArray(node.config.measures) && node.config.measures.length) {
    const operations = { count: '计数', distinct_person: '去重人数', sum: '求和', avg: '平均值' }
    const metrics = node.config.measures.map((m, index) => `M${formatNumber(index + 1)} ${operations[m.op]}`)
    return `${node.config.groups?.length ? '按所选维度分组' : '整体汇总'}，${metrics.join('、')}`
  }
  if (node.type === 'sort' && node.config.column) return `按所选列${node.config.descending ? '降序' : '升序'}排列`
  return description
}

function failure(status: NodeStatus) {
  switch (status.error_code) {
    case 'ANALYSIS_TIMEOUT':
      return '运行超时。先逐个预览上游端口，定位耗时步骤。'
    case 'ANALYSIS_LIMIT':
      return '超出分析资源限制。请减少输入列或简化计算后重试。'
    case 'ANALYSIS_TENANT_BUSY':
    case 'ANALYSIS_USER_BUSY':
      return '运行名额已满。请等待其他运行结束再试。'
    case 'PERMISSION_DENIED':
      return '当前权限不足。请核对画布和数据集授权。'
    case 'OBJECT_VERSION_CONFLICT':
      return '版本已变化。请重新打开画布并核对草稿。'
    default:
      return '尚不能确定原因。请核对输入端口和配置，逐步预览上游。'
  }
}

export function describeSelection(selection: Selection): AssistantContext | undefined {
  const { current, specs, port, progress, result, problem, candidate, running, started } = selection
  const { plan, selected } = current
  const node = plan.nodes.find((n) => n.id === selected)
  const spec = node && specs[node.type]
  if (!node || !spec) return
  const codeOf = (id: string) => `N${formatNumber(plan.nodes.findIndex((n) => n.id === id) + 1)}`
  const display = (id: string) => nodeDisplayName(plan, id, specs)
  const output = spec.outputs.find((p) => p.name === port)
  const inputs = incoming(plan, selected).map((edge) => {
    const source = plan.nodes.find((n) => n.id === edge.source)
    const outputs = source && specs[source.type]?.outputs
    const channel = outputs && outputs.length > 1 ? outputs.find((p) => p.name === edge.source_port)?.label : undefined
    return `${display(edge.source)}${channel ? `（${channel}）` : ''}`
  })
  const explanation = `${inputs.length ? `接收 ${inputs.join('、')} 的输出。` : ''}${explain(node, spec.description)}。`
  const title = `${display(selected)}${output ? ` · ${output.label}` : ''}`
  const context = { nodeCode: codeOf(selected), title, explanation, approved: false, started }
  if (problem) return { ...context, diagnosis: '配置未通过校验。', next: issueMessage(problem) }
  if (running) return { ...context, diagnosis: '运行中，暂不分析中间结果。', next: '请等待运行完成。' }
  const failed = progress.find((n) => n.state === 'failed' && plan.nodes.some((step) => step.id === n.node_id))
  if (failed)
    return {
      ...context,
      failedNode: failed.node_id !== selected ? failed.node_id : undefined,
      diagnosis: `${display(failed.node_id)} 运行失败。未使用本次结果。`,
      next: failure(failed),
    }
  const complete =
    progress.some((n) => n.node_id === selected && n.state === 'succeeded') &&
    progress.every((n) => n.state === 'succeeded' || n.state === 'skipped') &&
    result?.node_id === selected &&
    result.port === port &&
    output
  if (complete && (result.suppressed || result.protected_display || result.small_groups > 0))
    return { ...context, diagnosis: '汇总受保护，无法展示或推算数值。', next: '请核对分组口径和保护规则。' }
  if (selection.personal || (complete && result.schema_only))
    return {
      ...context,
      diagnosis: '仅可查看字段结构，不能分析明细。',
      next: '按主部门汇总后再查看放行结果。',
      proposal: node.type === 'dataset' ? '按部门统计人数并画柱状图' : undefined,
    }
  const sampled = complete && result.truncated
  const excel = safeAncestors(plan, selected).some((n) => specs[n.type]?.type === 'excel')
  const approved = !!complete && !candidate && !sampled && !excel && node.type === 'aggregate'
  const rowEvidenceApproved = !!complete && !candidate && !excel && node.type !== 'aggregate' && node.type !== 'chart'
  const diagnosis = sampled
    ? '当前仅展示明细样本，不能据此判断总体异常。'
    : candidate
      ? '当前是草稿，预览结果不用于问答。'
      : !complete
        ? '当前输出没有可用的正式运行结果。'
        : ''
  if (excel)
    return {
      ...context,
      diagnosis: `${diagnosis}Excel 输入仅供本次运行查看，不提供数值问答。`,
      next: '请核对文件与模板的列名、类型和部门归属。',
    }
  if (node.type === 'aggregate')
    return {
      ...context,
      approved,
      diagnosis,
      next: approved ? '检查首项指标的分组差异，或按指标排序。' : '保存并运行后，选中汇总输出再提问。',
      proposal: '按第一个汇总指标降序排列',
    }
  if (node.type === 'chart')
    return {
      ...context,
      diagnosis,
      next: '选中上游汇总节点核对图表数值。',
      proposal: node.config.chart_type === 'bar' ? '改为折线图' : undefined,
    }
  if (node.type === 'dataset')
    return {
      ...context,
      ...(rowEvidenceApproved ? { rowEvidenceApproved: true } : {}),
      diagnosis,
      next: '先分组汇总，再比较各组指标。',
      proposal: hasConfirmedDepartmentDimension(selection.dataset) ? '按部门统计数量并画柱状图' : undefined,
    }
  return {
    ...context,
    ...(rowEvidenceApproved ? { rowEvidenceApproved: true } : {}),
    diagnosis,
    next: selection.grouped ? '可从当前端口添加输出，对照上游汇总。' : '检查上游连线，按所需维度添加分组汇总。',
    proposal:
      selection.grouped && !['python', 'sql', 'output'].includes(node.type) ? '从选中节点分支添加输出' : undefined,
  }
}
