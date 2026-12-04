/**
 * 纯 TypeScript 契约代码生成与 OpenAPI 路径具体度比较逻辑（无 Node 运行时依赖）。
 * 供 scripts/gen-msw.ts、src/lib/api-client.ts 与 Vitest 单测共用，保证排序与命名规则单一来源。
 */

export type HttpMethod = 'get' | 'post' | 'put' | 'patch' | 'delete'

export interface MediaTypeObject {
  example?: unknown
  schema?: unknown
}

export interface ResponseObject {
  content?: Record<string, MediaTypeObject>
}

export interface OperationObject {
  operationId?: string
  responses?: Record<string, ResponseObject>
}

export interface OpenApiDocument {
  paths?: Record<string, Partial<Record<HttpMethod, OperationObject>>>
}

export interface OperationEntry {
  operationId: string
  method: HttpMethod
  path: string
  successStatus: number
  declaredSuccessStatuses: Record<number, 'no-content' | 'json'>
  examples: Record<string, unknown>
}

export interface GeneratedContractResult {
  mswSource: string
  responseSchemasSource: string
  entries: OperationEntry[]
}

const METHODS: readonly HttpMethod[] = ['get', 'post', 'put', 'patch', 'delete']

function splitPathSegments(openApiPath: string): string[] {
  return openApiPath.split('/').filter((segment) => segment.length > 0)
}

function isParamSegment(segment: string): boolean {
  return segment.startsWith('{') && segment.endsWith('}') && segment.length > 2
}

/**
 * 按 OpenAPI 具体度对路径模板排序（返回值 < 0 表示 pathA 更具体，应优先匹配）：
 * 1. 从左到右逐段比较，静态字面量段严格优先于 `{param}` 参数段；
 * 2. 静态段总数更多者优先；
 * 3. 总段数更多者优先；
 * 4. 字典序兜底保证确定性。
 */
export function compareOpenApiPaths(pathA: string, pathB: string): number {
  const segA = splitPathSegments(pathA)
  const segB = splitPathSegments(pathB)
  const sharedLen = Math.min(segA.length, segB.length)

  for (let i = 0; i < sharedLen; i += 1) {
    const aParam = isParamSegment(segA[i] ?? '')
    const bParam = isParamSegment(segB[i] ?? '')
    if (aParam !== bParam) {
      return aParam ? 1 : -1
    }
  }

  const staticCountA = segA.filter((segment) => !isParamSegment(segment)).length
  const staticCountB = segB.filter((segment) => !isParamSegment(segment)).length
  if (staticCountA !== staticCountB) {
    return staticCountB - staticCountA
  }

  if (segA.length !== segB.length) {
    return segB.length - segA.length
  }

  return pathA.localeCompare(pathB)
}

export function toMswPath(openApiPath: string): string {
  return `*${openApiPath.replaceAll(/\{([^}]+)\}/g, ':$1')}`
}

export function toZodStatusResponseName(operationId: string, statusCode: string | number): string {
  const pascalOp = operationId
    .split(/[^a-zA-Z0-9]+/)
    .filter((part) => part.length > 0)
    .map((part) => `${part.slice(0, 1).toUpperCase()}${part.slice(1)}`)
    .join('')
  return `${pascalOp}${String(statusCode)}Response`
}

export function toPathnameRegexLiteral(openApiPath: string): string {
  const escaped = openApiPath
    .split(/(\{[^}]+\})/)
    .map((segment) => {
      if (segment.startsWith('{') && segment.endsWith('}')) {
        return '[^/]+'
      }
      return segment.replaceAll(/[.*+?^${}()|[\]\\/]/g, '\\$&')
    })
    .join('')
  return `/^${escaped}$/`
}

export function buildContractFiles(doc: OpenApiDocument): GeneratedContractResult {
  const paths = doc.paths ?? {}
  const entries: OperationEntry[] = []
  const missingOperationIds: string[] = []
  const missingExamples: string[] = []

  for (const [path, pathItem] of Object.entries(paths)) {
    for (const method of METHODS) {
      const operation = pathItem[method]
      if (!operation) continue

      if (!operation.operationId) {
        missingOperationIds.push(`${method.toUpperCase()} ${path}`)
        continue
      }

      const responses = operation.responses ?? {}
      const examples: Record<string, unknown> = {}
      const declaredSuccessStatuses: Record<number, 'no-content' | 'json'> = {}
      let successStatus: number | null = null
      let has204 = false

      const sortedResponses = Object.entries(responses).sort(([a], [b]) => a.localeCompare(b))
      for (const [statusKey, response] of sortedResponses) {
        const jsonMedia = response.content?.['application/json']
        const is2xx = /^2\d\d$/.test(statusKey)
        if (statusKey === '204') {
          has204 = true
          declaredSuccessStatuses[204] = 'no-content'
        } else if (is2xx && jsonMedia) {
          declaredSuccessStatuses[Number(statusKey)] = 'json'
        }
        if (jsonMedia && 'example' in jsonMedia) {
          examples[statusKey] = jsonMedia.example
          if (successStatus === null && is2xx) {
            successStatus = Number(statusKey)
          }
        }
      }

      if (successStatus === null) {
        if (has204) {
          successStatus = 204
        } else {
          missingExamples.push(`${operation.operationId} (${method.toUpperCase()} ${path})`)
          continue
        }
      }

      entries.push({
        operationId: operation.operationId,
        method,
        path,
        successStatus,
        declaredSuccessStatuses,
        examples,
      })
    }
  }

  if (missingOperationIds.length > 0 || missingExamples.length > 0) {
    const messages: string[] = []
    if (missingOperationIds.length > 0) {
      messages.push(`以下接口缺少 operationId：\n- ${missingOperationIds.join('\n- ')}`)
    }
    if (missingExamples.length > 0) {
      messages.push(`以下接口缺少 2xx application/json 契约样例：\n- ${missingExamples.join('\n- ')}`)
    }
    throw new Error(messages.join('\n'))
  }

  // 具体路径优先（静态段优先于参数段），保证运行时与 MSW 均按具体度确定性匹配
  entries.sort(
    (a, b) =>
      compareOpenApiPaths(a.path, b.path) ||
      a.method.localeCompare(b.method) ||
      a.operationId.localeCompare(b.operationId),
  )

  const examplesMap: Record<string, Record<string, unknown>> = {}
  for (const entry of [...entries].sort((a, b) => a.operationId.localeCompare(b.operationId))) {
    examplesMap[entry.operationId] = entry.examples
  }

  const handlerLines = entries.map((entry) => {
    const mswPath = JSON.stringify(toMswPath(entry.path))
    if (entry.successStatus === 204) {
      return `  http.${entry.method}(${mswPath}, () => new HttpResponse(null, { status: 204 })),`
    }
    const opKey = JSON.stringify(entry.operationId)
    const statusKey = JSON.stringify(String(entry.successStatus))
    return `  http.${entry.method}(${mswPath}, () => HttpResponse.json(responseExamples[${opKey}][${statusKey}], { status: ${String(entry.successStatus)} })),`
  })

  const mswSource = [
    '// 由 scripts/gen-msw.ts 从 backend/openapi.json 的契约样例生成，禁止手改',
    "import { http, HttpResponse } from 'msw'",
    '',
    `export const responseExamples = ${JSON.stringify(examplesMap, null, 2)} as const`,
    '',
    'export const handlers = [',
    ...handlerLines,
    ']',
    '',
  ].join('\n')

  const zodImportsSet = new Set<string>()
  const contractLines = entries.map((entry) => {
    const opId = JSON.stringify(entry.operationId)
    const method = JSON.stringify(entry.method.toUpperCase())
    const pathTemplate = JSON.stringify(entry.path)
    const pattern = toPathnameRegexLiteral(entry.path)
    const statusEntries = Object.entries(entry.declaredSuccessStatuses)
      .sort(([a], [b]) => Number(a) - Number(b))
      .map(([code, kind]) => {
        if (kind === 'no-content') {
          return `${code}: 'no-content'`
        }
        const schemaName = toZodStatusResponseName(entry.operationId, code)
        zodImportsSet.add(schemaName)
        return `${code}: ${schemaName}`
      })
      .join(', ')
    return `  { operationId: ${opId}, method: ${method}, pathTemplate: ${pathTemplate}, pattern: ${pattern}, statuses: { ${statusEntries} } },`
  })

  const zodImports = [...zodImportsSet].sort((a, b) => a.localeCompare(b))

  const responseSchemasSource = [
    '// 由 scripts/gen-msw.ts 从 backend/openapi.json 生成，禁止手改',
    "import type { ZodType } from 'zod'",
    '',
    ...(zodImports.length > 0 ? [`import { ${zodImports.join(', ')} } from './zod/index.zod'`, ''] : []),
    "export type SuccessContract = 'no-content' | ZodType",
    '',
    'export interface OperationContract {',
    '  readonly operationId: string',
    '  readonly method: string',
    '  readonly pathTemplate: string',
    '  readonly pattern: RegExp',
    '  readonly statuses: Readonly<Record<number, SuccessContract>>',
    '}',
    '',
    'export const operationContracts: readonly OperationContract[] = [',
    ...contractLines,
    ']',
    '',
  ].join('\n')

  return { mswSource, responseSchemasSource, entries }
}
