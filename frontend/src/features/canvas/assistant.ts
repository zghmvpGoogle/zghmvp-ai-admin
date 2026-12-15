import type { DatasetItem, NodeResult, NodeStatus } from '@/api/generated/model'
import { formatNumber } from '@/lib/format'
import { incoming, issueMessage, nodeDisplayName, safeAncestors, type Draft, type Issue, type Step } from './model'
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
  started?: number
}

/** 仅内置员工、部门及系统绑定的涉人工号映射表具备可确认的部门维度；非涉人外表不得猜首维为部门。 */
export function hasConfirmedDepartmentDimension(dataset?: DatasetItem): boolean {
  if (!dataset) return false
  return dataset.kind === 'employees' || dataset.kind === 'departments' || dataset.person_related
}

export function isDepartmentProposalQuestion(question: string): boolean {
  const normalized = question
    .normalize('NFKC')
    .replace(/\s+/g, '')
    .replace(/[?。!.！]+$/u, '')
    .replace(/^(?:请问|请帮我|帮我|请|能否|能不能|可以帮我),?/, '')
    .replace(/^(?:说明|解释|解读|查看|介绍|看看|分析|列出|描述|总结|看)(?:一下)?[:,]?/, '')
  return /^按部门(?:分组)?(?:统计|汇总)(?:人数|数量|记录数)(?:,?(?:并|再|然后|并用)?(?:画|绘制|生成|做)?(?:一张|个)?柱状图(?:展示)?)?$/.test(
    normalized,
  )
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
      diagnosis,
      next: '先分组汇总，再比较各组指标。',
      proposal: hasConfirmedDepartmentDimension(selection.dataset) ? '按部门统计数量并画柱状图' : undefined,
    }
  return {
    ...context,
    diagnosis,
    next: selection.grouped ? '可从当前端口添加输出，对照上游汇总。' : '检查上游连线，按所需维度添加分组汇总。',
    proposal:
      selection.grouped && !['python', 'sql', 'output'].includes(node.type) ? '从选中节点分支添加输出' : undefined,
  }
}
