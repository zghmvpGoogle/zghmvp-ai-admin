/**
 * 纯 TypeScript 契约代码生成逻辑（无 Node 运行时依赖）。
 * 供 scripts/gen-msw.ts 与 Vitest 单测共用，保证排序与命名规则单一来源。
 */

import { compareOpenApiPaths } from './openapi-path.ts'

export { compareOpenApiPaths }

export type HttpMethod = 'get' | 'post' | 'put' | 'patch' | 'delete'

export interface ExampleObject {
  summary?: string
  description?: string
  value?: unknown
  externalValue?: string
}

export interface MediaTypeObject {
  example?: unknown
  examples?: Record<string, ExampleObject>
  schema?: unknown
}

export interface ResponseObject {
  content?: Record<string, MediaTypeObject>
}

export interface OperationObject {
  operationId?: string
  tags?: string[]
  responses?: Record<string, ResponseObject>
}

export interface OpenApiDocument {
  paths?: Record<string, Partial<Record<HttpMethod, OperationObject>>>
}

export interface OperationEntry {
  operationId: string
  tag: string
  method: HttpMethod
  path: string
  successStatus: number
  successExampleName: string | null
  binaryMediaType: string | null
  declaredSuccessStatuses: Record<number, 'no-content' | 'binary' | 'event-stream' | 'json'>
  examples: Record<string, unknown>
  namedExamples: Record<string, Record<string, unknown>>
}

export interface GeneratedContractResult {
  mswSource: string
  responseSchemasSource: string
  entries: OperationEntry[]
}

const METHODS: readonly HttpMethod[] = ['get', 'post', 'put', 'patch', 'delete']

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

function toTagSlug(rawTag: string | undefined): string {
  const trimmed = rawTag?.trim() ?? ''
  if (!trimmed) {
    return 'default'
  }
  return trimmed
    .replaceAll(/([a-z0-9])([A-Z])/g, '$1-$2')
    .replaceAll(/[^a-zA-Z0-9]+/g, '-')
    .replaceAll(/^-+|-+$/g, '')
    .toLowerCase()
}

function toTagLoaderIdentifier(tagSlug: string): string {
  const pascalTag = tagSlug
    .split(/[^a-zA-Z0-9]+/)
    .filter((part) => part.length > 0)
    .map((part) => `${part.slice(0, 1).toUpperCase()}${part.slice(1)}`)
    .join('')
  return `load${pascalTag}Zod`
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
  const invalidExamples: string[] = []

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
      const namedExamples: Record<string, Record<string, unknown>> = {}
      const declaredSuccessStatuses: Record<number, 'no-content' | 'binary' | 'event-stream' | 'json'> = {}
      let successStatus: number | null = null
      let successExampleName: string | null = null
      let binaryMediaType: string | null = null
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
        } else if (is2xx && response.content) {
          for (const [mediaType, mediaObj] of Object.entries(response.content)) {
            const schema = mediaObj.schema
            const isBinarySchema =
              typeof schema === 'object' &&
              schema !== null &&
              'type' in schema &&
              'format' in schema &&
              schema.type === 'string' &&
              schema.format === 'binary'
            if (isBinarySchema && 'example' in mediaObj) {
              declaredSuccessStatuses[Number(statusKey)] = 'binary'
              examples[statusKey] = mediaObj.example
              if (successStatus === null) {
                successStatus = Number(statusKey)
                successExampleName = null
                binaryMediaType = mediaType
              }
              break
            }
            if (mediaType === 'text/event-stream' && 'example' in mediaObj) {
              declaredSuccessStatuses[Number(statusKey)] = 'event-stream'
              examples[statusKey] = mediaObj.example
              if (successStatus === null) {
                successStatus = Number(statusKey)
                successExampleName = null
              }
              break
            }
          }
        }
        if (!jsonMedia) continue

        const hasSingular = 'example' in jsonMedia
        const rawNamedEntries = jsonMedia.examples ? Object.entries(jsonMedia.examples) : []
        const hasNamed = rawNamedEntries.length > 0

        if (hasSingular && hasNamed) {
          invalidExamples.push(
            `${operation.operationId} ${statusKey}（${method.toUpperCase()} ${path}）：不可同时声明 example 与 examples`,
          )
          continue
        }

        if (hasSingular) {
          examples[statusKey] = jsonMedia.example
          if (successStatus === null && is2xx) {
            successStatus = Number(statusKey)
            successExampleName = null
          }
        } else if (hasNamed) {
          const sortedNamed = rawNamedEntries.sort(([a], [b]) => a.localeCompare(b))
          const parsedNamed: Record<string, unknown> = {}
          let validNamed = true
          for (const [exampleName, exampleObj] of sortedNamed) {
            if (!('value' in exampleObj)) {
              invalidExamples.push(
                `${operation.operationId} ${statusKey} 命名样例 ${exampleName}（${method.toUpperCase()} ${path}）：缺少内联 value`,
              )
              validNamed = false
              continue
            }
            parsedNamed[exampleName] = exampleObj.value
          }
          if (validNamed) {
            namedExamples[statusKey] = parsedNamed
            const firstExampleName = sortedNamed[0]?.[0] ?? null
            if (successStatus === null && is2xx && firstExampleName !== null) {
              successStatus = Number(statusKey)
              successExampleName = firstExampleName
            }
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
        tag: toTagSlug(operation.tags?.[0]),
        method,
        path,
        successStatus,
        successExampleName,
        binaryMediaType,
        declaredSuccessStatuses,
        examples,
        namedExamples,
      })
    }
  }

  if (missingOperationIds.length > 0 || missingExamples.length > 0 || invalidExamples.length > 0) {
    const messages: string[] = []
    if (missingOperationIds.length > 0) {
      messages.push(`以下接口缺少 operationId：\n- ${missingOperationIds.join('\n- ')}`)
    }
    if (missingExamples.length > 0) {
      messages.push(`以下接口缺少 2xx application/json 契约样例：\n- ${missingExamples.join('\n- ')}`)
    }
    if (invalidExamples.length > 0) {
      messages.push(`以下接口的 OpenAPI 样例声明非法：\n- ${invalidExamples.join('\n- ')}`)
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

  const sortedByOperationId = [...entries].sort((a, b) => a.operationId.localeCompare(b.operationId))

  const examplesMap: Record<string, Record<string, unknown>> = {}
  const namedExamplesMap: Record<string, Record<string, Record<string, unknown>>> = {}
  for (const entry of sortedByOperationId) {
    examplesMap[entry.operationId] = entry.examples
    if (Object.keys(entry.namedExamples).length > 0) {
      namedExamplesMap[entry.operationId] = entry.namedExamples
    }
  }

  const handlerLines = entries.map((entry) => {
    const mswPath = JSON.stringify(toMswPath(entry.path))
    if (entry.successStatus === 204) {
      return `  http.${entry.method}(${mswPath}, () => new HttpResponse(null, { status: 204 })),`
    }
    const opKey = JSON.stringify(entry.operationId)
    const statusKey = JSON.stringify(String(entry.successStatus))
    if (entry.declaredSuccessStatuses[entry.successStatus] === 'binary') {
      const contentType = JSON.stringify(entry.binaryMediaType ?? 'application/octet-stream')
      return `  http.${entry.method}(${mswPath}, () => new HttpResponse(Uint8Array.from(atob(responseExamples[${opKey}][${statusKey}]), (c) => c.charCodeAt(0)), { status: ${String(entry.successStatus)}, headers: { 'Content-Type': ${contentType} } })),`
    }
    if (entry.declaredSuccessStatuses[entry.successStatus] === 'event-stream') {
      return `  http.${entry.method}(${mswPath}, () => new HttpResponse(responseExamples[${opKey}][${statusKey}], { status: ${String(entry.successStatus)}, headers: { 'Content-Type': 'text/event-stream; charset=utf-8' } })),`
    }
    if (entry.successExampleName !== null) {
      const exampleKey = JSON.stringify(entry.successExampleName)
      return `  http.${entry.method}(${mswPath}, () => HttpResponse.json(namedResponseExamples[${opKey}][${statusKey}][${exampleKey}], { status: ${String(entry.successStatus)} })),`
    }
    return `  http.${entry.method}(${mswPath}, () => HttpResponse.json(responseExamples[${opKey}][${statusKey}], { status: ${String(entry.successStatus)} })),`
  })

  const errorHandlerBlockLines: string[] = []
  for (const entry of sortedByOperationId) {
    const mswPath = JSON.stringify(toMswPath(entry.path))
    const opKey = JSON.stringify(entry.operationId)
    const statusKeys = [...new Set([...Object.keys(entry.examples), ...Object.keys(entry.namedExamples)])]
      .filter((key) => /^\d{3}$/.test(key) && !/^2\d\d$/.test(key))
      .sort((a, b) => a.localeCompare(b))

    if (statusKeys.length === 0) continue

    const statusLines: string[] = []
    for (const statusKey of statusKeys) {
      const statusNum = Number(statusKey)
      const quotedStatus = JSON.stringify(statusKey)
      const namedGroup = entry.namedExamples[statusKey]
      if (namedGroup) {
        const namedLines = Object.keys(namedGroup)
          .sort((a, b) => a.localeCompare(b))
          .map((exampleName) => {
            const quotedName = JSON.stringify(exampleName)
            return `      ${quotedName}: http.${entry.method}(${mswPath}, () => HttpResponse.json(namedResponseExamples[${opKey}][${quotedStatus}][${quotedName}], { status: ${String(statusNum)} })),`
          })
        statusLines.push(`    ${quotedStatus}: {`, ...namedLines, '    },')
      } else {
        statusLines.push(
          `    ${quotedStatus}: http.${entry.method}(${mswPath}, () => HttpResponse.json(responseExamples[${opKey}][${quotedStatus}], { status: ${String(statusNum)} })),`,
        )
      }
    }
    errorHandlerBlockLines.push(`  ${opKey}: {`, ...statusLines, '  },')
  }

  const mswSource = [
    '// 由 scripts/gen-msw.ts 从 backend/openapi.json 的契约样例生成，禁止手改',
    "import { http, HttpResponse } from 'msw'",
    '',
    `export const responseExamples = ${JSON.stringify(examplesMap, null, 2)} as const`,
    '',
    `export const namedResponseExamples = ${JSON.stringify(namedExamplesMap, null, 2)} as const`,
    '',
    'export const errorHandlers = {',
    ...errorHandlerBlockLines,
    '} as const',
    '',
    'export const handlers = [',
    ...handlerLines,
    ']',
    '',
  ].join('\n')

  const usedTagsSet = new Set<string>()
  const contractLines = entries.map((entry) => {
    const opId = JSON.stringify(entry.operationId)
    const method = JSON.stringify(entry.method.toUpperCase())
    const pathTemplate = JSON.stringify(entry.path)
    const pattern = toPathnameRegexLiteral(entry.path)
    const loaderId = toTagLoaderIdentifier(entry.tag)
    const statusEntries = Object.entries(entry.declaredSuccessStatuses)
      .sort(([a], [b]) => Number(a) - Number(b))
      .map(([code, kind]) => {
        if (kind === 'no-content') {
          return `${code}: 'no-content'`
        }
        if (kind === 'binary') {
          return `${code}: 'binary'`
        }
        if (kind === 'event-stream') {
          return `${code}: 'event-stream'`
        }
        const schemaName = toZodStatusResponseName(entry.operationId, code)
        usedTagsSet.add(entry.tag)
        return `${code}: s(${JSON.stringify(entry.tag)}, ${JSON.stringify(schemaName)}, ${loaderId})`
      })
      .join(', ')
    return `  { operationId: ${opId}, method: ${method}, pathTemplate: ${pathTemplate}, pattern: ${pattern}, statuses: { ${statusEntries} } },`
  })

  const usedTags = [...usedTagsSet].sort((a, b) => a.localeCompare(b))
  const tagLoaderLines = usedTags.map(
    (tag) =>
      `const ${toTagLoaderIdentifier(tag)} = (): Promise<Record<string, unknown>> => import('./zod/${tag}/${tag}.zod')`,
  )

  const lazyLoaderBlock =
    usedTags.length > 0
      ? [
          'const zodTagLoaded: Record<string, Record<string, unknown> | undefined> = {}',
          'const zodTagModules: Record<string, Promise<Record<string, unknown>> | undefined> = {}',
          '',
          'function resolveExportedSchema(tag: string, exportName: string, mod: Record<string, unknown>): ZodType {',
          '  const schema = mod[exportName]',
          "  if (!schema || typeof (schema as ZodType).safeParse !== 'function') {",
          '    throw new Error(`契约校验模块 ${tag} 缺少导出 ${exportName}`)',
          '  }',
          '  return schema as ZodType',
          '}',
          '',
          'function loadZodSchema(',
          '  tag: string,',
          '  exportName: string,',
          '  importer: () => Promise<Record<string, unknown>>,',
          '): ZodType | Promise<ZodType> {',
          '  const loaded = zodTagLoaded[tag]',
          '  if (loaded) {',
          '    return resolveExportedSchema(tag, exportName, loaded)',
          '  }',
          '  let modPromise = zodTagModules[tag]',
          '  if (!modPromise) {',
          '    modPromise = importer()',
          '      .then((mod) => {',
          '        zodTagLoaded[tag] = mod',
          '        return mod',
          '      })',
          '      .catch((error: unknown) => {',
          '        delete zodTagModules[tag]',
          '        throw error',
          '      })',
          '    zodTagModules[tag] = modPromise',
          '  }',
          '  return modPromise.then((mod) => resolveExportedSchema(tag, exportName, mod))',
          '}',
          '',
          'const s = (tag: string, exportName: string, importer: () => Promise<Record<string, unknown>>): LazyZodSchema => () =>',
          '  loadZodSchema(tag, exportName, importer)',
          '',
          ...tagLoaderLines,
          '',
        ]
      : []

  const responseSchemasSource = [
    '// 由 scripts/gen-msw.ts 从 backend/openapi.json 生成，禁止手改',
    "import type { ZodType } from 'zod'",
    '',
    'export type LazyZodSchema = () => ZodType | Promise<ZodType>',
    "export type SuccessContract = 'no-content' | 'binary' | 'event-stream' | ZodType | LazyZodSchema",
    '',
    'export interface OperationContract {',
    '  readonly operationId: string',
    '  readonly method: string',
    '  readonly pathTemplate: string',
    '  readonly pattern: RegExp',
    '  readonly statuses: Readonly<Record<number, SuccessContract>>',
    '}',
    '',
    ...lazyLoaderBlock,
    'export const operationContracts: readonly OperationContract[] = [',
    ...contractLines,
    ']',
    '',
  ].join('\n')

  return { mswSource, responseSchemasSource, entries }
}
