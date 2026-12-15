import { z } from 'zod'
import type { OperationContract } from '@/api/generated/response-schemas'
import { createApiFetch } from '@/lib/api-client'
import { sessionManager } from '@/lib/session-manager'

const analysisNodeCommentItemSchema = z.object({
  id: z.string(),
  canvas_id: z.string(),
  node_id: z.string(),
  author_employee_id: z.string(),
  author_name: z.string(),
  body: z.string(),
  resolved: z.boolean(),
  resolved_at: z.string().nullable().optional().default(null),
  resolved_by_employee_id: z.string().nullable().optional().default(null),
  resolved_by_name: z.string().nullable().optional().default(null),
  can_resolve: z.boolean(),
  can_delete: z.boolean(),
  created_at: z.string(),
  updated_at: z.string(),
})

const analysisNodeCommentListSchema = z.object({
  canvas_id: z.string(),
  items: z.array(analysisNodeCommentItemSchema),
  counts_by_node: z.record(z.string(), z.number().int().nonnegative()).default({}),
  unresolved_counts_by_node: z.record(z.string(), z.number().int().nonnegative()).default({}),
  can_comment: z.boolean(),
})

const analysisNodeCommentDeleteSchema = z.object({
  id: z.string(),
  canvas_id: z.string(),
  node_id: z.string(),
})

export type AnalysisNodeCommentItem = z.infer<typeof analysisNodeCommentItemSchema>
export type AnalysisNodeCommentList = z.infer<typeof analysisNodeCommentListSchema>
export type AnalysisNodeCommentDelete = z.infer<typeof analysisNodeCommentDeleteSchema>

export interface AnalysisNodeCommentCreate {
  node_id: string
  body: string
}

export interface AnalysisNodeCommentUpdate {
  resolved: boolean
}

export interface ListAnalysisNodeCommentsParams {
  node_id?: string
  include_resolved?: boolean
}

interface ApiEnvelope<T> {
  data: T
  status: number
  headers: Headers
}

// 暂由本模块维护节点评论接口的强类型契约，集成阶段运行 pnpm api:generate 后可无缝切换为 Orval 生成钩子。
const commentOperationContracts: readonly OperationContract[] = [
  {
    operationId: 'listAnalysisNodeComments',
    method: 'GET',
    pathTemplate: '/api/v1/tenant/analysis/canvases/{canvas_id}/comments',
    pattern: /^\/api\/v1\/tenant\/analysis\/canvases\/[^/]+\/comments$/,
    statuses: { 200: analysisNodeCommentListSchema },
  },
  {
    operationId: 'createAnalysisNodeComment',
    method: 'POST',
    pathTemplate: '/api/v1/tenant/analysis/canvases/{canvas_id}/comments',
    pattern: /^\/api\/v1\/tenant\/analysis\/canvases\/[^/]+\/comments$/,
    statuses: { 200: analysisNodeCommentItemSchema },
  },
  {
    operationId: 'updateAnalysisNodeComment',
    method: 'PATCH',
    pathTemplate: '/api/v1/tenant/analysis/canvases/{canvas_id}/comments/{comment_id}',
    pattern: /^\/api\/v1\/tenant\/analysis\/canvases\/[^/]+\/comments\/[^/]+$/,
    statuses: { 200: analysisNodeCommentItemSchema },
  },
  {
    operationId: 'deleteAnalysisNodeComment',
    method: 'DELETE',
    pathTemplate: '/api/v1/tenant/analysis/canvases/{canvas_id}/comments/{comment_id}',
    pattern: /^\/api\/v1\/tenant\/analysis\/canvases\/[^/]+\/comments\/[^/]+$/,
    statuses: { 200: analysisNodeCommentDeleteSchema },
  },
]

const commentsApiFetch = createApiFetch(commentOperationContracts, {
  getRuntime: () => sessionManager.apiRuntime,
})

export function getAnalysisNodeCommentsQueryKey(canvasId: string, params?: ListAnalysisNodeCommentsParams) {
  return [`/api/v1/tenant/analysis/canvases/${canvasId}/comments`, ...(params ? [params] : [])] as const
}

export async function listAnalysisNodeComments(
  canvasId: string,
  params?: ListAnalysisNodeCommentsParams,
  options?: { signal?: AbortSignal },
): Promise<AnalysisNodeCommentList> {
  const search = new URLSearchParams()
  if (params?.node_id) {
    search.set('node_id', params.node_id)
  }
  if (params?.include_resolved !== undefined) {
    search.set('include_resolved', String(params.include_resolved))
  }
  const qs = search.toString()
  const url = `/api/v1/tenant/analysis/canvases/${canvasId}/comments${qs ? `?${qs}` : ''}`
  const response = await commentsApiFetch<ApiEnvelope<AnalysisNodeCommentList>>(url, {
    method: 'GET',
    signal: options?.signal,
  })
  return response.data
}

export async function createAnalysisNodeComment(
  canvasId: string,
  payload: AnalysisNodeCommentCreate,
  options?: { signal?: AbortSignal },
): Promise<AnalysisNodeCommentItem> {
  const response = await commentsApiFetch<ApiEnvelope<AnalysisNodeCommentItem>>(
    `/api/v1/tenant/analysis/canvases/${canvasId}/comments`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal: options?.signal,
    },
  )
  return response.data
}

export async function updateAnalysisNodeComment(
  canvasId: string,
  commentId: string,
  payload: AnalysisNodeCommentUpdate,
  options?: { signal?: AbortSignal },
): Promise<AnalysisNodeCommentItem> {
  const response = await commentsApiFetch<ApiEnvelope<AnalysisNodeCommentItem>>(
    `/api/v1/tenant/analysis/canvases/${canvasId}/comments/${commentId}`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal: options?.signal,
    },
  )
  return response.data
}

export async function deleteAnalysisNodeComment(
  canvasId: string,
  commentId: string,
  options?: { signal?: AbortSignal },
): Promise<AnalysisNodeCommentDelete> {
  const response = await commentsApiFetch<ApiEnvelope<AnalysisNodeCommentDelete>>(
    `/api/v1/tenant/analysis/canvases/${canvasId}/comments/${commentId}`,
    {
      method: 'DELETE',
      signal: options?.signal,
    },
  )
  return response.data
}
