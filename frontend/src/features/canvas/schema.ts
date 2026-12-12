import { z } from 'zod'
import type { DatasetItem, NodeSpec } from '@/api/generated/model'
import { SaveAnalysisCanvasBody } from '@/api/generated/zod/analysis/analysis.zod'
import type { Step, Structure } from './model'

const condition = z.record(z.string(), z.union([z.string(), z.array(z.string()), z.null()]))
const field = z.object({
  title: z.string(),
  type: z.string().optional(),
  description: z.string().optional(),
  default: z.unknown().optional(),
  readOnly: z.boolean().optional(),
  enum: z.array(z.string()).optional(),
  minItems: z.number().optional(),
  maxItems: z.number().optional(),
  items: z.object({ $ref: z.string().optional() }).optional(),
  'x-widget': z
    .enum(['dataset', 'column', 'columns', 'param', 'number', 'code', 'table', 'display', 'mapping'])
    .optional(),
  'x-language': z.enum(['sql', 'python']).optional(),
  'x-labels': z.record(z.string(), z.string()).optional(),
  'x-port': z.string().optional(),
  'x-role': z.enum(['columns', 'dimensions', 'measures']).optional(),
  'x-visible-if': condition.optional(),
  'x-all-rows-if': condition.optional(),
  'x-initial': z.unknown().optional(),
  'x-index': z.number().optional(),
  'x-personal': z.unknown().optional(),
  'x-personal-only': z.array(z.string()).optional(),
  'x-only-personal': z.boolean().optional(),
  'x-personal-description': z.string().optional(),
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
export type Spec = NodeSpec & { form: z.infer<typeof schema> }
export type Catalogue = Record<string, Spec>
export type Inputs = Record<string, Structure> & { main: Structure }

export function specFor(specs: Catalogue, kind: string): Spec {
  const spec = specs[kind]
  if (!spec) throw new Error(`未注册的节点类型：${kind}`)
  return spec
}

export function catalogue(items: NodeSpec[]): Catalogue {
  return Object.fromEntries(items.map((item) => [item.type, { ...item, form: schema.parse(item.config_schema) }]))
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
      Array.isArray(expected) ? expected.includes(String(values[key])) : expected === (values[key] ?? null),
    )
  )
}
export function input(f: Field, inputs: Inputs) {
  const port = f['x-port']
  const source = port && Object.hasOwn(inputs, port) && inputs[port]
  if (!source) throw new Error('列控件未指定有效的上游端口')
  return source
}
export function initialValues(spec: Spec, fields: Fields, dataset: DatasetItem, inputs: Inputs, index = 0): Values {
  return Object.fromEntries(
    Object.entries(fields).map(([key, f]) => {
      const s = f['x-port'] ? input(f, inputs) : inputs.main
      const initial = (s.personal ? f['x-personal'] : undefined) ?? f['x-initial'] ?? f.default
      switch (f['x-widget']) {
        case 'dataset':
          return [key, dataset.id]
        case 'column':
          return [key, f['x-visible-if'] ? null : s[f['x-role'] ?? 'columns'][f['x-index'] ?? 0]]
        case 'columns':
          return [key, initial ?? []]
        case 'mapping':
          return [key, Object.fromEntries(s.columns.map((c) => [c, c]))]
        case 'table':
          return [
            key,
            Array.from({ length: f.minItems ?? 0 }, (_, i) =>
              initialValues(spec, rowFields(spec, f), dataset, inputs, i),
            ),
          ]
        case 'code':
          if (!f['x-language'] || typeof initial !== 'string') throw new Error('代码字段缺少语言或初始模板')
          return [key, initial.replace('{measure}', s.measures[0] ?? '')]
        default:
          return [key, index && !f.enum && typeof initial === 'string' ? `${initial}_${String(index + 1)}` : initial]
      }
    }),
  )
}
export function createNode(spec: Spec, id: string, dataset: DatasetItem, s: Structure): Step {
  const config = initialValues(spec, spec.form.properties, dataset, { main: s })
  return SaveAnalysisCanvasBody.shape.definition.shape.nodes.element.parse({ ...config, id, type: spec.type })
}
export function allowed(spec: Spec, s: Structure) {
  if ((spec.requires_grouped && !s.grouped) || s.measures.length < (spec.min_measures ?? 0)) return false
  switch (spec.privacy) {
    case 'display':
      return true
    case 'row_filter':
      return !s.personRelated && s.columns.length > 0
    case 'protect':
      return !s.grouped
    case 'post':
      return !s.personal && s.columns.length > 0
    case 'source':
      return false
  }
}
