import {
  ArrowDownWideNarrow,
  BookCheck,
  BookOpen,
  Box,
  Boxes,
  Braces,
  BrainCircuit,
  ChartColumn,
  CodeXml,
  Columns3,
  Database,
  Divide,
  Eraser,
  FileCode2,
  FileSpreadsheet,
  Grid3x3,
  Layers,
  LineChart,
  ListFilter,
  Merge,
  Network,
  Radar,
  Rows3,
  Scale,
  Search,
  Sigma,
  Split,
  Table2,
  TableProperties,
  TrendingUp,
  UserCheck,
  Wand2,
  Workflow,
  type LucideIcon,
} from 'lucide-react'
import { z } from 'zod'
import type { DatasetItem, NodeSpec } from '@/api/generated/model'
import { SaveAnalysisCanvasBody } from '@/api/generated/zod/analysis/analysis.zod'
import { formatNumber } from '@/lib/format'
import type { Step, Structure } from './model'

const condition = z.record(z.string(), z.union([z.string(), z.array(z.string()), z.object({ empty: z.literal(true) })]))
const anyOfBranch = z.object({
  type: z.string().optional(),
  enum: z.array(z.string()).optional(),
  $ref: z.string().optional(),
})
const field = z.object({
  title: z.string(),
  type: z.string().optional(),
  $ref: z.string().optional(),
  anyOf: z.array(anyOfBranch).optional(),
  description: z.string().optional(),
  default: z.unknown().optional(),
  minimum: z.number().optional(),
  maximum: z.number().optional(),
  exclusiveMinimum: z.number().optional(),
  exclusiveMaximum: z.number().optional(),
  'x-hidden': z.boolean().optional(),
  enum: z.array(z.string()).optional(),
  minItems: z.number().optional(),
  maxItems: z.number().optional(),
  items: z.object({ $ref: z.string().optional() }).optional(),
  'x-widget': z
    .enum([
      'dataset',
      'excel_columns',
      'column',
      'columns',
      'param',
      'number',
      'code',
      'formula',
      'table',
      'display',
      'mapping',
    ])
    .optional(),
  'x-language': z.enum(['sql', 'python']).optional(),
  'x-labels': z.record(z.string(), z.string()).optional(),
  'x-port': z.string().optional(),
  'x-role': z.enum(['columns', 'dimensions', 'measures']).optional(),
  'x-visible-if': condition.optional(),
  'x-all-rows-if': condition.optional(),
  'x-initial': z.unknown().optional(),
  'x-index': z.number().optional(),
  'x-person-initial': z.unknown().optional(),
  'x-person-options': z.array(z.string()).optional(),
  'x-requires-person': z.boolean().optional(),
  'x-person-description': z.string().optional(),
  'x-column': z.string().optional(),
  'x-literal': z.string().optional(),
})
const properties = z.record(z.string(), field)
const schema = z.object({
  properties,
  $defs: z
    .record(
      z.string(),
      z.object({
        properties: properties.optional(),
        enum: z.array(z.string()).optional(),
        type: z.string().optional(),
      }),
    )
    .optional(),
})
export type Field = z.infer<typeof field>
export type Fields = Record<string, Field>
export type Values = Record<string, unknown>
export type Spec = Required<Pick<NodeSpec, 'inputs' | 'outputs' | 'config_version' | 'transform'>> &
  NodeSpec & { form: z.infer<typeof schema>; primary: string }
export type Catalogue = Record<string, Spec>
export type Inputs = Record<string, Structure> & { main: Structure }

export const NODE_CATEGORY_ORDER = [
  '数据来源',
  '变换',
  '汇总与计算',
  '高级分析',
  '复用流程',
  '代码',
  '输出与展示',
] as const

export const PHASE3_ML_NODE_TYPES = [
  'ml_cluster',
  'ml_supervised',
  'anomaly_detect',
  'ts_forecast',
  'association_rules',
] as const

export type Phase3MlNodeType = (typeof PHASE3_ML_NODE_TYPES)[number]

export const PHASE3_ML_NODE_LABELS: Readonly<Record<Phase3MlNodeType, string>> = {
  ml_cluster: 'K-Means 聚类分群',
  ml_supervised: '受控分类/回归模型',
  anomaly_detect: '异常检测',
  ts_forecast: '时间序列预测',
  association_rules: '关联规则挖掘',
}

export const PHASE3_ML_NODE_PORTS = {
  inputs: [{ name: 'main', label: '输入', kind: 'table' as const, required: true, multiple: false }],
  outputs: [{ name: 'output', label: '输出', kind: 'table' as const, required: false, multiple: true }],
} as const

const PHASE3_ML_NODE_TYPE_SET: ReadonlySet<string> = new Set(PHASE3_ML_NODE_TYPES)

export function isPhase3MlNodeType(type: string | undefined | null): type is Phase3MlNodeType {
  return Boolean(type && PHASE3_ML_NODE_TYPE_SET.has(type))
}

export const ADVANCED_STATS_NODE_TYPES = [
  'cohort_retention',
  'hypothesis_test',
  'anova_test',
  'weighted_stats',
  'crosstab_analysis',
] as const

export type AdvancedStatsNodeType = (typeof ADVANCED_STATS_NODE_TYPES)[number]

const ADVANCED_STATS_NODE_TYPE_SET: ReadonlySet<string> = new Set(ADVANCED_STATS_NODE_TYPES)

export function isAdvancedStatsNodeType(type: string | undefined | null): type is AdvancedStatsNodeType {
  return Boolean(type && ADVANCED_STATS_NODE_TYPE_SET.has(type))
}

const CATEGORY_MAP: Record<string, (typeof NODE_CATEGORY_ORDER)[number]> = {
  数据来源: '数据来源',
  整理数据: '变换',
  组合数据: '变换',
  变换: '变换',
  统计计算: '汇总与计算',
  计算: '汇总与计算',
  汇总与计算: '汇总与计算',
  高级分析: '高级分析',
  复用流程: '复用流程',
  代码: '代码',
  展示: '输出与展示',
  输出与展示: '输出与展示',
}

export function normalizeCategory(category: string, spec?: Pick<Spec, 'privacy' | 'type'>): string {
  if (spec?.privacy === 'source' || spec?.type === databaseInput) return '数据来源'
  return CATEGORY_MAP[category] ?? category
}

export const icons: Record<string, LucideIcon> = {
  database: Database,
  spreadsheet: FileSpreadsheet,
  table: TableProperties,
  split: Split,
  join: Merge,
  union: Rows3,
  lookup: BookOpen,
  search: Search,
  funnel: ListFilter,
  sigma: Sigma,
  divide: Divide,
  columns: Columns3,
  order: ArrowDownWideNarrow,
  chart: ChartColumn,
  query: CodeXml,
  braces: Braces,
  python: FileCode2,
  output: Table2,
}

export function iconFor(icon?: string | null, type?: string): LucideIcon {
  if (type === 'excel') return FileSpreadsheet
  if (type === databaseInput) return TableProperties
  if (type === 'output') return Table2
  if (type === 'python') return FileCode2
  if (type === 'lookup') return BookOpen
  if (type === 'org_match') return UserCheck
  if (type === 'clean') return Wand2
  if (type === 'drop_empty') return Eraser
  if (type === 'split_merge_columns') return Columns3
  if (type === 'standardize') return BookCheck
  if (type === 'window_stats') return TrendingUp
  if (type === 'cohort_retention') return Layers
  if (type === 'hypothesis_test') return Scale
  if (type === 'anova_test') return ChartColumn
  if (type === 'weighted_stats') return Sigma
  if (type === 'crosstab_analysis') return Grid3x3
  if (type === 'subflow') return Workflow
  if (type === 'ml_cluster') return Boxes
  if (type === 'ml_supervised') return BrainCircuit
  if (type === 'anomaly_detect') return Radar
  if (type === 'ts_forecast') return LineChart
  if (type === 'association_rules') return Network
  if (icon && Object.hasOwn(icons, icon)) return icons[icon] ?? Box
  return Box
}

const orgMatchFieldName = z.string().regex(/^[a-zA-Z\u4e00-\u9fff][a-zA-Z0-9_\u4e00-\u9fff]{0,62}$/)
const orgMatchNodeId = z.string().regex(/^[a-z][a-z0-9_]{0,62}$/)

export const orgMatchConfigSchema = z
  .object({
    mode: z.enum(['employee_no', 'department']).default('employee_no'),
    left_key: orgMatchFieldName,
    department_match_by: z.enum(['id', 'code', 'name']).default('id'),
    include_primary_department: z.boolean().default(false),
    include_status: z.boolean().default(false),
    on_conflict: z.enum(['reject', 'mark_pending']).default('reject'),
    output_prefix: orgMatchFieldName.default('matched'),
  })
  .strict()
  .superRefine((cfg, ctx) => {
    if (cfg.output_prefix === 'suppressed' || cfg.output_prefix === 'persons') {
      ctx.addIssue({ code: 'custom', path: ['output_prefix'], message: '输出列前缀与保护保留字冲突' })
    }
    if (cfg.mode === 'department' && (cfg.include_primary_department || cfg.include_status)) {
      ctx.addIssue({ code: 'custom', path: ['mode'], message: '部门匹配模式不支持员工专属选项' })
    }
    if (cfg.mode === 'employee_no' && cfg.department_match_by !== 'id') {
      ctx.addIssue({ code: 'custom', path: ['department_match_by'], message: '经办工号匹配模式不使用部门匹配依据' })
    }
  })

export const orgMatchNodeSchema = z
  .object({
    id: orgMatchNodeId,
    type: z.literal('org_match'),
    config_version: z.literal(1),
    label: z.string().trim().min(1).max(40).nullable().optional(),
    config: orgMatchConfigSchema,
  })
  .strict()

export type OrgMatchConfig = z.infer<typeof orgMatchConfigSchema>

export function isOrgMatchNode(node: { type: string } | undefined | null): boolean {
  return node?.type === 'org_match'
}

export const ORG_MATCH_REQUIRES_TEXT_COLUMN_MESSAGE =
  '经办与部门匹配需要上游至少包含 1 个文本匹配列（如经办工号或部门标识/名称），当前上游仅包含数值列，请在上游保留或新增文本列后再连接'

export function orgMatchOutputColumns(config: unknown): Array<{ name: string; note?: string }> {
  if (!config || typeof config !== 'object') return []
  const raw = config as Record<string, unknown>
  const prefix =
    typeof raw.output_prefix === 'string' && raw.output_prefix.trim() ? raw.output_prefix.trim() : 'matched'
  const mode = raw.mode === 'department' ? 'department' : 'employee_no'
  const cols: Array<{ name: string; note?: string }> =
    mode === 'employee_no'
      ? [
          { name: `${prefix}_employee_no`, note: '保留前导零' },
          { name: `${prefix}_employee_name`, note: '经办姓名' },
          ...(raw.include_status === true ? [{ name: `${prefix}_employee_status`, note: '在职状态' }] : []),
          ...(raw.include_primary_department === true
            ? [{ name: `${prefix}_current_primary_department`, note: '当前主部门（非历史归属）' }]
            : []),
        ]
      : [
          { name: `${prefix}_department_id`, note: '部门 ID' },
          { name: `${prefix}_department_name`, note: '部门名称' },
          { name: `${prefix}_parent_department_name`, note: '上级部门' },
        ]
  if (raw.on_conflict === 'mark_pending') {
    cols.push({ name: `${prefix}_match_status`, note: '匹配/待核对状态' })
  }
  return cols
}

export function formatDataType(raw?: string | null): string {
  if (!raw) return ''
  const value = raw.trim()
  if (!value) return ''
  const lower = value.toLowerCase()
  if (lower === 'string' || lower === 'utf8' || lower === 'largeutf8' || lower === 'categorical' || lower === 'text')
    return '文本'
  if (/^(?:u?int(?:8|16|32|64|128)?|integer|bigint|smallint)$/.test(lower)) return '整数'
  if (/^(?:float(?:32|64)?|double|real|numeric|decimal(?:\(.*\))?)$/.test(lower)) return '小数'
  if (lower === 'date') return '日期'
  if (lower.startsWith('datetime') || lower.startsWith('timestamp')) return '日期时间'
  if (lower === 'time') return '时间'
  if (lower === 'boolean' || lower === 'bool') return '布尔'
  if (lower === 'null') return '空值'
  return value
}

export function specFor(specs: Catalogue, kind: string): Spec {
  const spec = specs[kind]
  if (!spec) throw new Error(`未注册的节点类型：${kind}`)
  return spec
}

// 仅在工作副本占位。选表后展开为标准数据集、筛选、选列节点，正式定义只引用 dataset_id。
export const databaseInput = 'database_input'

export function catalogue(items: NodeSpec[]): Catalogue {
  const specs: Catalogue = Object.fromEntries(
    items.map((item) => {
      const { inputs, outputs, transform, config_version } = item
      if (!inputs || !outputs?.[0] || !transform || !config_version) throw new Error('节点目录缺少端口或版本信息')
      return [
        item.type,
        {
          ...item,
          inputs,
          outputs,
          primary: outputs[0].name,
          transform,
          config_version,
          form: schema.parse(item.config_schema),
        },
      ]
    }),
  )
  const source = specs.dataset
  if (source) {
    specs[databaseInput] = {
      ...source,
      type: databaseInput,
      label: '数据库外表',
      category: '数据来源',
      description: '选择授权的只读数据库外表，预览样例并选列或筛选',
    }
  }
  return specs
}
export function resolveFieldSchema(spec: Spec, f: Field): { type?: string; enum?: string[]; nullable: boolean } {
  const resolveRef = (ref?: string) => (ref?.startsWith('#/$defs/') ? spec.form.$defs?.[ref.slice(8)] : undefined)
  if (f.$ref) {
    const def = resolveRef(f.$ref)
    return {
      type: def?.type ?? f.type,
      enum: def?.enum ?? f.enum,
      nullable: false,
    }
  }
  if (f.anyOf?.length) {
    const nullable = f.anyOf.some((branch) => branch.type === 'null')
    const primary = f.anyOf.find((branch) => branch.type !== 'null')
    const def = primary?.$ref ? resolveRef(primary.$ref) : undefined
    return {
      type: def?.type ?? primary?.type ?? f.type,
      enum: def?.enum ?? primary?.enum ?? f.enum,
      nullable,
    }
  }
  return {
    type: f.type,
    enum: f.enum,
    nullable: false,
  }
}

export function rowFields(spec: Spec, f: Field): Fields {
  const ref = f.items?.$ref
  const result = ref?.startsWith('#/$defs/') && spec.form.$defs?.[ref.slice(8)]?.properties
  if (!result) throw new Error('配置行缺少有效的本地结构定义')
  return result
}
export function matches(rule: Field['x-visible-if'], values: Values) {
  return (
    !!rule &&
    Object.entries(rule).every(([key, expected]) =>
      Array.isArray(expected)
        ? expected.includes(String(values[key]))
        : typeof expected === 'object'
          ? values[key] == null
          : expected === values[key],
    )
  )
}
export function input(f: Field, inputs: Inputs) {
  const port = f['x-port']
  const source = port && Object.hasOwn(inputs, port) && inputs[port]
  if (!source) throw new Error('列控件未指定有效的上游端口')
  return source
}
export function initialValues(
  spec: Spec,
  fields: Fields,
  dataset: DatasetItem | undefined,
  inputs: Inputs,
  index = 0,
): Values {
  return Object.fromEntries(
    Object.entries(fields).map(([key, f]) => {
      const s = f['x-port'] ? input(f, inputs) : inputs.main
      const initial = (s.personal ? f['x-person-initial'] : undefined) ?? f['x-initial'] ?? f.default
      switch (f['x-widget']) {
        case 'dataset':
          return [key, dataset?.id]
        case 'column':
          return [key, f['x-visible-if'] ? null : s[f['x-role'] ?? 'columns'][f['x-index'] ?? 0]]
        case 'columns':
          return [key, initial ?? s[f['x-role'] ?? 'columns'].slice(0, f.minItems ?? 0)]
        case 'mapping':
          return [key, Object.fromEntries(s.columns.map((c) => [c, c]))]
        case 'table':
          return [
            key,
            Array.from({ length: f.minItems ?? 0 }, (_, i) =>
              initialValues(spec, rowFields(spec, f), dataset, inputs, i),
            ),
          ]
        case 'formula':
          return [key, s.measures[0] ?? s.columns[0] ?? '']
        case 'code':
          if (!f['x-language'] || typeof initial !== 'string') throw new Error('代码字段缺少语言或初始模板')
          return [key, initial.replace('{measure}', s.measures[0] ?? '')]
        default: {
          const resolved = resolveFieldSchema(spec, f)
          const fallback = initial ?? (resolved.enum && !resolved.nullable ? resolved.enum[0] : undefined)
          return [
            key,
            index && !resolved.enum && typeof fallback === 'string' ? `${fallback}_${String(index + 1)}` : fallback,
          ]
        }
      }
    }),
  )
}
export function createNode(spec: Spec, id: string, dataset: DatasetItem | undefined, inputs: Inputs): Step {
  const config = initialValues(spec, spec.form.properties, dataset, inputs)
  if (spec.type === 'org_match') {
    if (inputs.main.dimensions.length === 0) {
      throw new Error(ORG_MATCH_REQUIRES_TEXT_COLUMN_MESSAGE)
    }
    return orgMatchNodeSchema.parse({
      config,
      id,
      type: 'org_match',
      config_version: spec.config_version,
    })
  }
  if (spec.type === 'clean') {
    const col =
      typeof config.column === 'string' && config.column
        ? config.column
        : (inputs.main.dimensions[0] ?? inputs.main.columns[0] ?? 'col')
    return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
      id,
      type: 'clean',
      config_version: spec.config_version,
      config: {
        action: 'regex_replace',
        column: col,
        output_column: null,
        pattern: '\\s+',
        replacement: '',
        group_index: 0,
        max_input_length: 4096,
        method: 'iqr',
        threshold: null,
        filter_outliers: false,
      },
    })
  }
  if (spec.type === 'standardize') {
    const col =
      typeof config.column === 'string' && config.column
        ? config.column
        : (inputs.main.dimensions[0] ?? inputs.main.columns[0] ?? 'col')
    return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
      id,
      type: 'standardize',
      config_version: spec.config_version,
      config: {
        column: col,
        rule_set_id: null,
        rule_version: null,
        rule_set_name: null,
        rules: [{ kind: 'normalize', operations: ['strip'] }],
        output_column: null,
        include_confidence: false,
      },
    })
  }
  if (spec.type === 'window_stats') {
    const valCol =
      typeof config.value_column === 'string' && config.value_column
        ? config.value_column
        : (inputs.main.measures[0] ?? inputs.main.columns[0] ?? 'value')
    return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
      id,
      type: 'window_stats',
      config_version: spec.config_version,
      config: {
        metric: 'rank',
        value_column: valCol,
        secondary_column: null,
        partition_by: [],
        order_by: null,
        descending: false,
        period_lag: null,
        window_size: 3,
        min_samples: 1,
        abc_a_threshold: 0.8,
        abc_b_threshold: 0.95,
        denominator_column: null,
        target_denominator: null,
        confidence_level: 0.95,
        output_column: null,
      },
    })
  }
  if (spec.type === 'subflow') {
    return {
      id,
      type: 'subflow',
      config_version: spec.config_version,
      config: {},
    } as Step
  }
  if (spec.type === 'ml_cluster') {
    const features =
      inputs.main.measures.length > 0
        ? inputs.main.measures.slice(0, Math.min(2, inputs.main.measures.length))
        : inputs.main.columns[0]
          ? [inputs.main.columns[0]]
          : ['value']
    return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
      id,
      type: 'ml_cluster',
      config_version: spec.config_version,
      config: {
        feature_columns: features,
        k: 3,
        standardize: true,
        max_iter: 50,
        seed: 42,
        output_column: 'cluster_id',
      },
    })
  }
  if (spec.type === 'ml_supervised') {
    const targetCol = inputs.main.measures[0] ?? inputs.main.columns[0] ?? 'target'
    const candidateFeatures = inputs.main.measures.filter((c) => c !== targetCol)
    const fallbackFeature = inputs.main.columns.find((c) => c !== targetCol) ?? 'feature_1'
    const featureCols = candidateFeatures.length > 0 ? candidateFeatures.slice(0, 3) : [fallbackFeature]
    return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
      id,
      type: 'ml_supervised',
      config_version: spec.config_version,
      config: {
        task_kind: 'regression',
        feature_columns: featureCols,
        target_column: targetCol,
        regularization: 0.0001,
        test_ratio: 0.2,
        seed: 42,
        prediction_column: 'predicted_value',
      },
    })
  }
  if (spec.type === 'anomaly_detect') {
    const valCol = inputs.main.measures[0] ?? inputs.main.columns[0] ?? 'value'
    return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
      id,
      type: 'anomaly_detect',
      config_version: spec.config_version,
      config: {
        value_column: valCol,
        group_by: [],
        method: 'mad_z',
        threshold: 3,
        output_score_column: 'anomaly_score',
        output_flag_column: 'is_anomaly',
      },
    })
  }
  if (spec.type === 'ts_forecast') {
    const valCol = inputs.main.measures[0] ?? inputs.main.columns[0] ?? 'value'
    const timeCol =
      inputs.main.dimensions.find((c) => c !== valCol) ??
      inputs.main.columns.find((c) => c !== valCol) ??
      (valCol === 'period' ? 'time_step' : 'period')
    return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
      id,
      type: 'ts_forecast',
      config_version: spec.config_version,
      config: {
        time_column: timeCol,
        value_column: valCol,
        group_by: [],
        method: 'holt_linear',
        horizon: 3,
        window: 3,
        alpha: 0.4,
        beta: 0.2,
        confidence_level: 0.95,
      },
    })
  }
  if (spec.type === 'association_rules') {
    const txCol = inputs.main.dimensions[0] ?? inputs.main.columns[0] ?? 'transaction_id'
    const itemCol =
      inputs.main.dimensions.find((c) => c !== txCol) ??
      inputs.main.columns.find((c) => c !== txCol) ??
      (txCol === 'item_id' ? 'product_id' : 'item_id')
    return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
      id,
      type: 'association_rules',
      config_version: spec.config_version,
      config: {
        transaction_column: txCol,
        item_column: itemCol,
        min_support: 0.05,
        min_confidence: 0.3,
        min_lift: 1,
        max_rules: 50,
      },
    })
  }
  if (spec.type === 'drop_empty') {
    return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
      id,
      type: 'drop_empty',
      config_version: spec.config_version,
      config: {
        scope: 'both',
        treat_whitespace_as_empty: true,
        column_null_threshold: 1,
        keep_columns: [],
      },
    })
  }
  if (spec.type === 'split_merge_columns') {
    const srcCol = inputs.main.dimensions[0] ?? inputs.main.columns[0] ?? 'text_col'
    return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
      id,
      type: 'split_merge_columns',
      config_version: spec.config_version,
      config: {
        mode: 'split',
        source_column: srcCol,
        split_by: 'delimiter',
        delimiter: ',',
        regex_pattern: null,
        split_count: 2,
        output_prefix: null,
        output_names: null,
        trim_parts: true,
        max_input_length: 4096,
        source_columns: [],
        merge_separator: '-',
        output_column: null,
        ignore_nulls: true,
        drop_source: false,
      },
    })
  }
  if (spec.type === 'cohort_retention') {
    const entityCol = inputs.main.dimensions[0] ?? inputs.main.columns[0] ?? 'entity_id'
    const periodCol =
      inputs.main.dimensions.find((c) => c !== entityCol) ??
      inputs.main.columns.find((c) => c !== entityCol) ??
      (entityCol === 'period' ? 'event_date' : 'period')
    return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
      id,
      type: 'cohort_retention',
      config_version: spec.config_version,
      config: {
        entity_column: entityCol,
        period_column: periodCol,
        granularity: 'month',
        max_periods: 12,
        segment_by: [],
      },
    })
  }
  if (spec.type === 'hypothesis_test') {
    const groupCol = inputs.main.dimensions[0] ?? inputs.main.columns[0] ?? 'group_col'
    const valueCol = inputs.main.measures[0] ?? inputs.main.columns.find((c) => c !== groupCol) ?? 'value'
    return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
      id,
      type: 'hypothesis_test',
      config_version: spec.config_version,
      config: {
        test_kind: 'welch_t',
        group_column: groupCol,
        value_column: valueCol,
        second_value_column: null,
        target_column: null,
        group_a: null,
        group_b: null,
        alpha: 0.05,
      },
    })
  }
  if (spec.type === 'anova_test') {
    const groupCol = inputs.main.dimensions[0] ?? inputs.main.columns[0] ?? 'group_col'
    const valueCol = inputs.main.measures[0] ?? inputs.main.columns.find((c) => c !== groupCol) ?? 'value'
    return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
      id,
      type: 'anova_test',
      config_version: spec.config_version,
      config: {
        group_column: groupCol,
        value_column: valueCol,
        alpha: 0.05,
      },
    })
  }
  if (spec.type === 'weighted_stats') {
    const valueCol = inputs.main.measures[0] ?? inputs.main.columns[0] ?? 'value'
    const weightCol =
      inputs.main.measures.find((c) => c !== valueCol) ??
      inputs.main.columns.find((c) => c !== valueCol) ??
      (valueCol === 'weight' ? 'sample_weight' : 'weight')
    return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
      id,
      type: 'weighted_stats',
      config_version: spec.config_version,
      config: {
        value_column: valueCol,
        weight_column: weightCol,
        group_by: [],
        confidence_level: 0.95,
      },
    })
  }
  if (spec.type === 'crosstab_analysis') {
    const rowCol = inputs.main.dimensions[0] ?? inputs.main.columns[0] ?? 'row_dim'
    const colCol =
      inputs.main.dimensions.find((c) => c !== rowCol) ??
      inputs.main.columns.find((c) => c !== rowCol) ??
      (rowCol === 'col_dim' ? 'option_dim' : 'col_dim')
    return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
      id,
      type: 'crosstab_analysis',
      config_version: spec.config_version,
      config: {
        row_column: rowCol,
        col_column: colCol,
        multi_select_delimiter: null,
        weight_column: null,
        include_chi_square: true,
        max_categories: 30,
      },
    })
  }
  return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({
    config,
    id,
    type: spec.type,
    config_version: spec.config_version,
  })
}
export function allowed(spec: Spec, s: Structure, port = spec.inputs[0]?.name) {
  if (s.lookupPending && spec.privacy !== 'protect') return false
  if ((isPhase3MlNodeType(spec.type) || isAdvancedStatsNodeType(spec.type)) && s.personRelated) return false
  if (spec.type === 'org_match' && s.dimensions.length === 0) return false
  if ((spec.requires_grouped && !s.grouped) || s.measures.length < (spec.min_measures ?? 0)) return false
  switch (spec.privacy) {
    case 'combine':
      return !s.personRelated && s.owned && s.columns.length > 0
    case 'lookup':
      return s.owned && (port === 'right' ? !s.personRelated : s.personal) && s.columns.length > 0
    case 'display':
      return true
    case 'row_filter':
      return !s.personRelated && s.columns.length > 0
    case 'protect':
      return !s.personRelated || !s.grouped
    case 'post':
      return (
        !s.personal && (spec.transform === 'formula' && s.personRelated ? s.measures.length > 0 : s.columns.length > 0)
      )
    case 'source':
      return false
  }
}

export function incompatibleInputReason(spec: Spec, s: Structure, port = spec.inputs[0]?.name): string | null {
  if (allowed(spec, s, port)) return null
  if (s.lookupPending && spec.privacy !== 'protect') {
    return '查维后的涉人数据必须先按主部门保护汇总'
  }
  if ((isPhase3MlNodeType(spec.type) || isAdvancedStatsNodeType(spec.type)) && s.personRelated) {
    return '高级分析与统计算子自动拒绝涉人明细及涉人汇总，请使用非涉人数据表'
  }
  if (spec.privacy === 'row_filter' && s.personRelated) {
    return '涉人数据禁止筛选或条件分流，请先按主部门保护汇总'
  }
  if (spec.privacy === 'combine' && s.personRelated) {
    return '涉人数据禁止关联或追加合并，汇总前仅允许左查非涉人维表'
  }
  if (spec.privacy === 'lookup' && port === 'right' && s.personRelated) {
    return '查维右表必须是非涉人维表'
  }
  if (spec.privacy === 'post' && s.personal) {
    return '涉人明细需先按主部门保护汇总后才能执行后续计算'
  }
  if (spec.type === 'org_match' && s.columns.length > 0 && s.dimensions.length === 0) {
    return ORG_MATCH_REQUIRES_TEXT_COLUMN_MESSAGE
  }
  if (spec.requires_grouped && !s.grouped) {
    return `「${spec.label}」仅支持接在分组汇总结果之后`
  }
  const minMeasures = spec.min_measures ?? 0
  if (minMeasures > 0 && s.measures.length < minMeasures) {
    return `「${spec.label}」需要至少 ${formatNumber(minMeasures)} 个数值度量列`
  }
  return `「${spec.label}」与当前上游数据结构或隐私口径不兼容`
}
