// 由 scripts/gen-msw.ts 从 backend/openapi.json 生成，禁止手改
import type { ZodType } from 'zod'

import { GetHealthResponse } from './zod/index.zod'

export interface ResponseSchemaEntry {
  readonly method: string
  readonly pattern: RegExp
  readonly schema: ZodType
}

export const responseSchemas: readonly ResponseSchemaEntry[] = [
  { method: "GET", pattern: /^\/api\/v1\/health$/, schema: GetHealthResponse },
]
