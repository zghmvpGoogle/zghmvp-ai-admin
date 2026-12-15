import {
  ArrowDownWideNarrow,
  BookOpen,
  Box,
  Braces,
  ChartColumn,
  CodeXml,
  Columns3,
  Database,
  Divide,
  FileCode2,
  FileSpreadsheet,
  ListFilter,
  Merge,
  Rows3,
  Search,
  Sigma,
  Split,
  Table2,
  TableProperties,
  UserCheck,
  type LucideIcon,
} from 'lucide-react'
import { z } from 'zod'
import type { DatasetItem, NodeSpec } from '@/api/generated/model'
import { SaveAnalysisCanvasBody } from '@/api/generated/zod/analysis/analysis.zod'
import type { Step, Structure } from './model'

const condition = z.record(z.string(), z.union([z.string(), z.array(z.string()), z.object({ empty: z.literal(true) })]))
const field = z.object({
  title: z.string(),
  type: z.string().optional(),
  description: z.string().optional(),
  default: z.unknown().optional(),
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
  $defs: z.record(z.string(), z.object({ properties: properties.optional() })).optional(),
})
export type Field = z.infer<typeof field>
export type Fields = Record<string, Field>
export type Values = Record<string, unknown>
export type Spec = Required<Pick<NodeSpec, 'inputs' | 'outputs' | 'config_version' | 'transform'>> &
  NodeSpec & { form: z.infer<typeof schema>; primary: string }
export type Catalogue = Record<string, Spec>
export type Inputs = Record<string, Structure> & { main: Structure }

export const NODE_CATEGORY_ORDER = ['数据来源', '变换', '汇总与计算', '代码', '输出与展示'] as const

const CATEGORY_MAP: Record<string, (typeof NODE_CATEGORY_ORDER)[number]> = {
  数据来源: '数据来源',
  整理数据: '变换',
  组合数据: '变换',
  变换: '变换',
  统计计算: '汇总与计算',
  计算: '汇总与计算',
  汇总与计算: '汇总与计算',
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
        default:
          return [key, index && !f.enum && typeof initial === 'string' ? `${initial}_${String(index + 1)}` : initial]
      }
    }),
  )
}
export function createNode(spec: Spec, id: string, dataset: DatasetItem | undefined, inputs: Inputs): Step {
  const config = initialValues(spec, spec.form.properties, dataset, inputs)
  if (spec.type === 'org_match') {
    return orgMatchNodeSchema.parse({
      config,
      id,
      type: 'org_match',
      config_version: spec.config_version,
    }) as unknown as Step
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
