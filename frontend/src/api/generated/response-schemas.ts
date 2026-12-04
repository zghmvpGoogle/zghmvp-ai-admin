// 由 scripts/gen-msw.ts 从 backend/openapi.json 生成，禁止手改
import type { ZodType } from 'zod'

import { GetHealthResponse } from './zod/index.zod'

export type SuccessContract = 'no-content' | ZodType

export interface OperationContract {
  readonly operationId: string
  readonly method: string
  readonly pattern: RegExp
  readonly statuses: Readonly<Record<number, SuccessContract>>
}

export const operationContracts: readonly OperationContract[] = [
  { operationId: "getHealth", method: "GET", pattern: /^\/api\/v1\/health$/, statuses: { 200: GetHealthResponse } },
]
