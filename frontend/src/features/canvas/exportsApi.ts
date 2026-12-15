/**
 * 后端可复核分析导出接口强类型封装（P1-10 / #317，ADR 0004 & ADR 0024 第六节）。
 *
 * 所有正式表格导出（Excel / CSV）均由服务端按实时权限执行全量计算、生成文件并落盘计配额，
 * 前端严禁在浏览器端自行拼接导出文件内容。待主协调者执行 `pnpm api:generate` 后，
 * 可直接将本模块底层请求切换为 Orval 生成的同签名客户端。
 */

import { z } from 'zod'

import type { OperationContract } from '@/api/generated/response-schemas'
import { createApiFetch, type ApiFetchFn, type ApiFetchInit } from '@/lib/api-client'
import { parseContentDispositionFileName } from '@/lib/download'
import { sessionManager } from '@/lib/session-manager'

const ANALYSIS_API_BASE = '/api/v1/tenant/analysis'

export type AnalysisExportFormat = 'xlsx' | 'csv'

export type AnalysisExportScalar = string | number | boolean

export type AnalysisExportFieldPolicyLevel = 'visible' | 'masked' | 'hidden'

export type AnalysisExportRowScopeMode =
  'all_rows' | 'department_domain' | 'attribute_filter' | 'creator_only' | 'project_member'

export type AnalysisExportDatasetKind = 'sql' | 'table' | 'file' | 'employees' | 'departments'

export type AnalysisExportVerifyStatus =
  | 'verified'
  | 'data_changed'
  | 'scope_narrower'
  | 'insufficient_permission'
  | 'source_unavailable'
  | 'canvas_unavailable'

export interface AnalysisExportSourceEvidence {
  dataset_id: string
  name: string
  kind: AnalysisExportDatasetKind
  version: number
  input_version: number | null
  row_scope_mode: AnalysisExportRowScopeMode
  row_scope_signature: string
  field_levels: Record<string, AnalysisExportFieldPolicyLevel>
}

export interface AnalysisExportEvidenceSummary {
  canvas_id: string | null
  canvas_name: string
  canvas_version: number
  project_id: string | null
  node_id: string
  port: string
  node_type: string
  is_recipe: boolean
  run_id: string
  export_format: AnalysisExportFormat
  row_count: number
  result_sha256: string
  order_sensitive: boolean
  plan_sha256: string
  parameters: Record<string, AnalysisExportScalar>
  auth_policy_revision: number
  platform_config_version: number
  tenant_config_version: number
  min_group_size: number
  columns: Record<string, string>
  dimensions: string[]
  measures: string[]
  suppressed: boolean
  sources: AnalysisExportSourceEvidence[]
}

export interface AnalysisExportItem {
  id: string
  canvas_id: string | null
  project_id: string | null
  canvas_version: number
  node_id: string
  port: string
  export_format: AnalysisExportFormat
  file_name: string
  file_size_bytes: number
  owner_account_id: string
  owner_employee_id: string
  run_id: string
  row_count: number
  result_sha256: string
  evidence: AnalysisExportEvidenceSummary
  created_at: string
}

export interface AnalysisExportList {
  items: AnalysisExportItem[]
}

export interface AnalysisExportCreateRequest {
  version: number
  node_id: string
  port?: string
  export_format: AnalysisExportFormat
  parameters?: Record<string, AnalysisExportScalar>
  run_id?: string
}

export interface AnalysisExportVerifyResponse {
  export_id: string
  verified: boolean
  status: AnalysisExportVerifyStatus
  reason: string
  hash_matched: boolean
  row_count_matched: boolean
  metrics_matched: boolean
  expected_row_count: number | null
  recomputed_row_count: number | null
  expected_result_sha256: string | null
  recomputed_result_sha256: string | null
  verified_at: string
}

export interface AnalysisExportDownloadPayload {
  blob: Blob
  fileName: string | null
}

const scalarSchema = z.union([z.string(), z.number(), z.boolean()])

const exportFormatSchema = z.enum(['xlsx', 'csv'])

const fieldPolicyLevelSchema = z.enum(['visible', 'masked', 'hidden'])

const rowScopeModeSchema = z.enum([
  'all_rows',
  'department_domain',
  'attribute_filter',
  'creator_only',
  'project_member',
])

const datasetKindSchema = z.enum(['sql', 'table', 'file', 'employees', 'departments'])

const verifyStatusSchema = z.enum([
  'verified',
  'data_changed',
  'scope_narrower',
  'insufficient_permission',
  'source_unavailable',
  'canvas_unavailable',
])

export const analysisExportSourceEvidenceSchema: z.ZodType<AnalysisExportSourceEvidence> = z.strictObject({
  dataset_id: z.string(),
  name: z.string(),
  kind: datasetKindSchema,
  version: z.number().int().min(1),
  input_version: z.number().int().min(1).nullable(),
  row_scope_mode: rowScopeModeSchema,
  row_scope_signature: z.string(),
  field_levels: z.record(z.string(), fieldPolicyLevelSchema),
})

export const analysisExportEvidenceSummarySchema: z.ZodType<AnalysisExportEvidenceSummary> = z.strictObject({
  canvas_id: z.string().nullable(),
  canvas_name: z.string(),
  canvas_version: z.number().int().min(1),
  project_id: z.string().nullable(),
  node_id: z.string(),
  port: z.string(),
  node_type: z.string(),
  is_recipe: z.boolean(),
  run_id: z.string(),
  export_format: exportFormatSchema,
  row_count: z.number().int().min(0),
  result_sha256: z.string().regex(/^[a-f0-9]{64}$/),
  order_sensitive: z.boolean(),
  plan_sha256: z.string().regex(/^[a-f0-9]{64}$/),
  parameters: z.record(z.string(), scalarSchema),
  auth_policy_revision: z.number().int().min(0),
  platform_config_version: z.number().int().min(0),
  tenant_config_version: z.number().int().min(0),
  min_group_size: z.number().int().min(5),
  columns: z.record(z.string(), z.string()),
  dimensions: z.array(z.string()),
  measures: z.array(z.string()),
  suppressed: z.boolean(),
  sources: z.array(analysisExportSourceEvidenceSchema),
})

export const analysisExportItemSchema: z.ZodType<AnalysisExportItem> = z.strictObject({
  id: z.string(),
  canvas_id: z.string().nullable(),
  project_id: z.string().nullable(),
  canvas_version: z.number().int().min(1),
  node_id: z.string(),
  port: z.string(),
  export_format: exportFormatSchema,
  file_name: z.string(),
  file_size_bytes: z.number().int().min(0),
  owner_account_id: z.string(),
  owner_employee_id: z.string(),
  run_id: z.string(),
  row_count: z.number().int().min(0),
  result_sha256: z.string().regex(/^[a-f0-9]{64}$/),
  evidence: analysisExportEvidenceSummarySchema,
  created_at: z.string(),
})

export const analysisExportListSchema: z.ZodType<AnalysisExportList> = z.strictObject({
  items: z.array(analysisExportItemSchema),
})

export const analysisExportVerifyResponseSchema: z.ZodType<AnalysisExportVerifyResponse> = z.strictObject({
  export_id: z.string(),
  verified: z.boolean(),
  status: verifyStatusSchema,
  reason: z.string(),
  hash_matched: z.boolean(),
  row_count_matched: z.boolean(),
  metrics_matched: z.boolean(),
  expected_row_count: z.number().int().nullable(),
  recomputed_row_count: z.number().int().nullable(),
  expected_result_sha256: z.string().nullable(),
  recomputed_result_sha256: z.string().nullable(),
  verified_at: z.string(),
})

export const analysisExportContracts: readonly OperationContract[] = [
  {
    operationId: 'createAnalysisExport',
    method: 'POST',
    pathTemplate: `${ANALYSIS_API_BASE}/canvases/{canvas_id}/exports`,
    pattern: /^\/api\/v1\/tenant\/analysis\/canvases\/[^/]+\/exports$/,
    statuses: { 200: analysisExportItemSchema },
  },
  {
    operationId: 'listAnalysisExports',
    method: 'GET',
    pathTemplate: `${ANALYSIS_API_BASE}/exports`,
    pattern: /^\/api\/v1\/tenant\/analysis\/exports$/,
    statuses: { 200: analysisExportListSchema },
  },
  {
    operationId: 'downloadAnalysisExport',
    method: 'GET',
    pathTemplate: `${ANALYSIS_API_BASE}/exports/{export_id}/download`,
    pattern: /^\/api\/v1\/tenant\/analysis\/exports\/[^/]+\/download$/,
    statuses: { 200: 'binary' },
  },
  {
    operationId: 'verifyAnalysisExport',
    method: 'POST',
    pathTemplate: `${ANALYSIS_API_BASE}/exports/{export_id}/verify`,
    pattern: /^\/api\/v1\/tenant\/analysis\/exports\/[^/]+\/verify$/,
    statuses: { 200: analysisExportVerifyResponseSchema },
  },
] as const

interface ApiFetchResult<T> {
  data: T
  status: number
  headers: Headers
}

const analysisExportFetch: ApiFetchFn = createApiFetch(analysisExportContracts, {
  getRuntime: () => sessionManager.apiRuntime,
})

export async function createAnalysisExport(
  canvasId: string,
  payload: AnalysisExportCreateRequest,
  options?: { signal?: AbortSignal; fetcher?: ApiFetchFn },
): Promise<AnalysisExportItem> {
  const fetcher = options?.fetcher ?? analysisExportFetch
  const init: ApiFetchInit = {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal: options?.signal,
  }
  const response = await fetcher<ApiFetchResult<AnalysisExportItem>>(
    `${ANALYSIS_API_BASE}/canvases/${encodeURIComponent(canvasId)}/exports`,
    init,
  )
  return response.data
}

export interface ListAnalysisExportsParams {
  canvasId?: string
  projectId?: string
  limit?: number
}

export async function listAnalysisExports(
  params?: ListAnalysisExportsParams,
  options?: { signal?: AbortSignal; fetcher?: ApiFetchFn },
): Promise<AnalysisExportList> {
  const fetcher = options?.fetcher ?? analysisExportFetch
  const query = new URLSearchParams()
  if (params?.canvasId) {
    query.set('canvas_id', params.canvasId)
  }
  if (params?.projectId) {
    query.set('project_id', params.projectId)
  }
  if (params?.limit !== undefined) {
    query.set('limit', String(params.limit))
  }
  const suffix = query.size > 0 ? `?${query.toString()}` : ''
  const response = await fetcher<ApiFetchResult<AnalysisExportList>>(`${ANALYSIS_API_BASE}/exports${suffix}`, {
    method: 'GET',
    signal: options?.signal,
  })
  return response.data
}

export async function downloadAnalysisExport(
  exportId: string,
  options?: { signal?: AbortSignal; fetcher?: ApiFetchFn },
): Promise<AnalysisExportDownloadPayload> {
  const fetcher = options?.fetcher ?? analysisExportFetch
  const response = await fetcher<ApiFetchResult<Blob>>(
    `${ANALYSIS_API_BASE}/exports/${encodeURIComponent(exportId)}/download`,
    {
      method: 'GET',
      signal: options?.signal,
    },
  )
  return {
    blob: response.data,
    fileName: parseContentDispositionFileName(response.headers.get('content-disposition')),
  }
}

export async function verifyAnalysisExport(
  exportId: string,
  options?: { signal?: AbortSignal; fetcher?: ApiFetchFn },
): Promise<AnalysisExportVerifyResponse> {
  const fetcher = options?.fetcher ?? analysisExportFetch
  const response = await fetcher<ApiFetchResult<AnalysisExportVerifyResponse>>(
    `${ANALYSIS_API_BASE}/exports/${encodeURIComponent(exportId)}/verify`,
    {
      method: 'POST',
      signal: options?.signal,
    },
  )
  return response.data
}
