/**
 * 从 backend/openapi.json 中的契约样例生成 MSW 处理器、样例映射表与运行时响应契约索引。
 * 由 Node 26 原生执行（仅使用可擦除 TS 语法）。
 */

import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

type HttpMethod = 'get' | 'post' | 'put' | 'patch' | 'delete'

interface MediaTypeObject {
  example?: unknown
  schema?: unknown
}

interface ResponseObject {
  content?: Record<string, MediaTypeObject>
}

interface OperationObject {
  operationId?: string
  responses?: Record<string, ResponseObject>
}

interface OpenApiDocument {
  paths?: Record<string, Partial<Record<HttpMethod, OperationObject>>>
}

interface OperationEntry {
  operationId: string
  method: HttpMethod
  path: string
  successStatus: number
  declaredSuccessStatuses: Record<number, 'no-content' | 'json'>
  examples: Record<string, unknown>
}

const METHODS: readonly HttpMethod[] = ['get', 'post', 'put', 'patch', 'delete']
const SCRIPT_DIR = dirname(fileURLToPath(import.meta.url))
const FRONTEND_DIR = resolve(SCRIPT_DIR, '..')
const OPENAPI_PATH = resolve(FRONTEND_DIR, '../backend/openapi.json')
const MSW_OUTPUT_PATH = resolve(FRONTEND_DIR, 'src/api/generated/msw/handlers.ts')
const SCHEMAS_OUTPUT_PATH = resolve(FRONTEND_DIR, 'src/api/generated/response-schemas.ts')

function toMswPath(openApiPath: string): string {
  return `*${openApiPath.replaceAll(/\{([^}]+)\}/g, ':$1')}`
}

function toZodResponseName(operationId: string): string {
  return `${operationId.slice(0, 1).toUpperCase()}${operationId.slice(1)}Response`
}

function toPathnameRegexLiteral(openApiPath: string): string {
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

function main(): void {
  const raw = readFileSync(OPENAPI_PATH, 'utf8')
  const doc = JSON.parse(raw) as OpenApiDocument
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
    if (missingOperationIds.length > 0) {
      console.error(`以下接口缺少 operationId：\n- ${missingOperationIds.join('\n- ')}`)
    }
    if (missingExamples.length > 0) {
      console.error(`以下接口缺少 2xx application/json 契约样例：\n- ${missingExamples.join('\n- ')}`)
    }
    process.exitCode = 1
    return
  }

  entries.sort((a, b) => a.operationId.localeCompare(b.operationId))

  const examplesMap: Record<string, Record<string, unknown>> = {}
  for (const entry of entries) {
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

  const mswOutput = [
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

  mkdirSync(dirname(MSW_OUTPUT_PATH), { recursive: true })
  writeFileSync(MSW_OUTPUT_PATH, mswOutput, 'utf8')

  const zodImports = entries
    .filter((entry) => Object.values(entry.declaredSuccessStatuses).includes('json'))
    .map((entry) => toZodResponseName(entry.operationId))

  const contractLines = entries.map((entry) => {
    const opId = JSON.stringify(entry.operationId)
    const method = JSON.stringify(entry.method.toUpperCase())
    const pattern = toPathnameRegexLiteral(entry.path)
    const schemaName = toZodResponseName(entry.operationId)
    const statusEntries = Object.entries(entry.declaredSuccessStatuses)
      .sort(([a], [b]) => Number(a) - Number(b))
      .map(([code, kind]) => `${code}: ${kind === 'no-content' ? "'no-content'" : schemaName}`)
      .join(', ')
    return `  { operationId: ${opId}, method: ${method}, pattern: ${pattern}, statuses: { ${statusEntries} } },`
  })

  const schemasOutput = [
    '// 由 scripts/gen-msw.ts 从 backend/openapi.json 生成，禁止手改',
    "import type { ZodType } from 'zod'",
    '',
    ...(zodImports.length > 0 ? [`import { ${zodImports.join(', ')} } from './zod/index.zod'`, ''] : []),
    "export type SuccessContract = 'no-content' | ZodType",
    '',
    'export interface OperationContract {',
    '  readonly operationId: string',
    '  readonly method: string',
    '  readonly pattern: RegExp',
    '  readonly statuses: Readonly<Record<number, SuccessContract>>',
    '}',
    '',
    'export const operationContracts: readonly OperationContract[] = [',
    ...contractLines,
    ']',
    '',
  ].join('\n')

  mkdirSync(dirname(SCHEMAS_OUTPUT_PATH), { recursive: true })
  writeFileSync(SCHEMAS_OUTPUT_PATH, schemasOutput, 'utf8')
}

main()
