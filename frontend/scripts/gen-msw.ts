/**
 * 从 backend/openapi.json 中的契约样例生成 MSW 处理器、样例映射表与按状态码绑定的响应契约索引。
 * 由 Node 26 原生执行（仅使用可擦除 TS 语法）。
 */

import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { buildContractFiles, type OpenApiDocument } from '../src/lib/contract-codegen.ts'

const SCRIPT_DIR = dirname(fileURLToPath(import.meta.url))
const FRONTEND_DIR = resolve(SCRIPT_DIR, '..')
const OPENAPI_PATH = resolve(FRONTEND_DIR, '../backend/openapi.json')
const MSW_OUTPUT_PATH = resolve(FRONTEND_DIR, 'src/api/generated/msw/handlers.ts')
const SCHEMAS_OUTPUT_PATH = resolve(FRONTEND_DIR, 'src/api/generated/response-schemas.ts')

function main(): void {
  const raw = readFileSync(OPENAPI_PATH, 'utf8')
  const doc = JSON.parse(raw) as OpenApiDocument

  let generated
  try {
    generated = buildContractFiles(doc)
  } catch (error) {
    console.error(error instanceof Error ? error.message : String(error))
    process.exitCode = 1
    return
  }

  mkdirSync(dirname(MSW_OUTPUT_PATH), { recursive: true })
  writeFileSync(MSW_OUTPUT_PATH, generated.mswSource, 'utf8')

  mkdirSync(dirname(SCHEMAS_OUTPUT_PATH), { recursive: true })
  writeFileSync(SCHEMAS_OUTPUT_PATH, generated.responseSchemasSource, 'utf8')
}

main()
