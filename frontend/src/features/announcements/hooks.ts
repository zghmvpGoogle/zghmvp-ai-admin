import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useStore } from 'zustand'

import {
  AnnouncementTargetOptionType,
  SessionType,
  type AnnouncementTargets,
  type CreateAnnouncementDraftRequest,
  type CreatePlatformAnnouncementDraftRequest,
  type ExportAnnouncementVersionRecipientsParams,
  type ExportPlatformAnnouncementVersionRecipientsParams,
  type ListAnnouncementsParams,
  type ListAnnouncementVersionRecipientsParams,
  type ListPlatformAnnouncementsParams,
  type ListPlatformAnnouncementVersionRecipientsParams,
  type PlatformAnnouncementTargets,
  type PublishAnnouncementRequest,
  type RevokeAnnouncementRequest,
  type UpdateAnnouncementCollaboratorsRequest,
  type UpdateAnnouncementDraftRequest,
  type UpdatePlatformAnnouncementDraftRequest,
  type UploadedAnnouncementAssetResponse,
} from '@/api/generated/model'
import {
  copyAnnouncement,
  copyPlatformAnnouncement,
  createAnnouncementDraft,
  createPlatformAnnouncementDraft,
  deleteAnnouncementDraft,
  deletePlatformAnnouncementDraft,
  downloadAnnouncementAsset,
  downloadAnnouncementStagedAsset,
  downloadPlatformAnnouncementAsset,
  downloadPlatformAnnouncementStagedAsset,
  estimateAnnouncementRecipients,
  estimatePlatformAnnouncementRecipients,
  exportAnnouncementVersionRecipients,
  exportPlatformAnnouncementVersionRecipients,
  getAnnouncement,
  getGetAnnouncementQueryKey,
  getGetAnnouncementVersionStatsQueryKey,
  getGetPlatformAnnouncementQueryKey,
  getGetPlatformAnnouncementVersionStatsQueryKey,
  getListAnnouncementsQueryKey,
  getListAnnouncementTargetOptionsQueryKey,
  getListAnnouncementVersionRecipientsQueryKey,
  getListPlatformAnnouncementsQueryKey,
  getListPlatformAnnouncementTargetOptionsQueryKey,
  getListPlatformAnnouncementVersionRecipientsQueryKey,
  getPlatformAnnouncement,
  getPlatformAnnouncementVersionStats,
  getAnnouncementVersionStats,
  listAnnouncements,
  listAnnouncementTargetOptions,
  listAnnouncementVersionRecipients,
  listPlatformAnnouncements,
  listPlatformAnnouncementTargetOptions,
  listPlatformAnnouncementVersionRecipients,
  publishAnnouncement,
  publishPlatformAnnouncement,
  remindAnnouncementUnviewed,
  remindPlatformAnnouncementUnviewed,
  revokeAnnouncement,
  revokePlatformAnnouncement,
  updateAnnouncementCollaborators,
  updateAnnouncementDraft,
  updatePlatformAnnouncementDraft,
  uploadAnnouncementAsset,
  uploadPlatformAnnouncementAsset,
} from '@/api/generated/react-query/announcements/announcements'
import type { AnnouncementsWorkspace } from '@/features/announcements/constants'
import { runAfterAnnouncementGateCheck } from '@/features/notifications/hooks'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'
import { useSseEvent, useSseResync } from '@/lib/sse'

function resolveScope(
  workspace: AnnouncementsWorkspace,
  sessionType: SessionType | undefined,
  tenantId: string | null,
): { ready: boolean; scopeKey: string } {
  if (workspace === 'platform') {
    return { ready: sessionType === SessionType.platform, scopeKey: 'platform' }
  }
  return {
    ready: sessionType === SessionType.tenant && tenantId !== null,
    scopeKey: tenantId ?? 'none',
  }
}

export function useAnnouncementsListQuery(
  workspace: AnnouncementsWorkspace,
  params?: ListAnnouncementsParams & ListPlatformAnnouncementsParams,
  sessionManager: SessionManager = defaultSessionManager,
) {
  const sessionType = useStore(sessionManager.store, (state) => state.session?.session_type)
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const { ready, scopeKey } = resolveScope(workspace, sessionType, tenantId)

  const baseKey =
    workspace === 'platform' ? getListPlatformAnnouncementsQueryKey(params) : getListAnnouncementsQueryKey(params)

  return useQuery({
    queryKey: withTenantQueryKey(baseKey, scopeKey),
    enabled: ready,
    retry: false,
    queryFn: ({ signal }) =>
      workspace === 'platform' ? listPlatformAnnouncements(params, { signal }) : listAnnouncements(params, { signal }),
  })
}

export function useAnnouncementDetailQuery(
  workspace: AnnouncementsWorkspace,
  announcementId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const sessionType = useStore(sessionManager.store, (state) => state.session?.session_type)
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const { ready, scopeKey } = resolveScope(workspace, sessionType, tenantId)
  const effectiveId = announcementId ?? ''

  const baseKey =
    workspace === 'platform' ? getGetPlatformAnnouncementQueryKey(effectiveId) : getGetAnnouncementQueryKey(effectiveId)

  return useQuery({
    queryKey: withTenantQueryKey(baseKey, scopeKey),
    enabled: (options?.enabled ?? true) && ready && Boolean(announcementId),
    retry: false,
    queryFn: ({ signal }) =>
      workspace === 'platform'
        ? getPlatformAnnouncement(effectiveId, { signal })
        : getAnnouncement(effectiveId, { signal }),
  })
}

export function useAnnouncementTargetOptionsQuery(
  workspace: AnnouncementsWorkspace,
  optionType: AnnouncementTargetOptionType,
  keyword: string,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const sessionType = useStore(sessionManager.store, (state) => state.session?.session_type)
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const { ready, scopeKey } = resolveScope(workspace, sessionType, tenantId)
  const trimmedKeyword = keyword.trim() || undefined

  const baseKey =
    workspace === 'platform'
      ? getListPlatformAnnouncementTargetOptionsQueryKey({ keyword: trimmedKeyword, limit: 50 })
      : getListAnnouncementTargetOptionsQueryKey({ type: optionType, keyword: trimmedKeyword, limit: 50 })

  return useQuery({
    queryKey: withTenantQueryKey(baseKey, scopeKey),
    enabled: (options?.enabled ?? true) && ready,
    retry: false,
    queryFn: ({ signal }) =>
      workspace === 'platform'
        ? listPlatformAnnouncementTargetOptions({ keyword: trimmedKeyword, limit: 50 }, { signal })
        : listAnnouncementTargetOptions({ type: optionType, keyword: trimmedKeyword, limit: 50 }, { signal }),
  })
}

export function useAnnouncementVersionStatsQuery(
  workspace: AnnouncementsWorkspace,
  announcementId: string,
  versionId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
) {
  const sessionType = useStore(sessionManager.store, (state) => state.session?.session_type)
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const { ready, scopeKey } = resolveScope(workspace, sessionType, tenantId)
  const effectiveVersionId = versionId ?? ''

  const baseKey =
    workspace === 'platform'
      ? getGetPlatformAnnouncementVersionStatsQueryKey(announcementId, effectiveVersionId)
      : getGetAnnouncementVersionStatsQueryKey(announcementId, effectiveVersionId)

  return useQuery({
    queryKey: withTenantQueryKey(baseKey, scopeKey),
    enabled: ready && Boolean(announcementId) && Boolean(versionId),
    retry: false,
    queryFn: ({ signal }) =>
      workspace === 'platform'
        ? getPlatformAnnouncementVersionStats(announcementId, effectiveVersionId, { signal })
        : getAnnouncementVersionStats(announcementId, effectiveVersionId, { signal }),
  })
}

export function useAnnouncementVersionRecipientsQuery(
  workspace: AnnouncementsWorkspace,
  announcementId: string,
  versionId: string | null,
  params?: ListAnnouncementVersionRecipientsParams & ListPlatformAnnouncementVersionRecipientsParams,
  sessionManager: SessionManager = defaultSessionManager,
) {
  const sessionType = useStore(sessionManager.store, (state) => state.session?.session_type)
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const { ready, scopeKey } = resolveScope(workspace, sessionType, tenantId)
  const effectiveVersionId = versionId ?? ''

  const baseKey =
    workspace === 'platform'
      ? getListPlatformAnnouncementVersionRecipientsQueryKey(announcementId, effectiveVersionId, params)
      : getListAnnouncementVersionRecipientsQueryKey(announcementId, effectiveVersionId, params)

  return useQuery({
    queryKey: withTenantQueryKey(baseKey, scopeKey),
    enabled: ready && Boolean(announcementId) && Boolean(versionId),
    retry: false,
    queryFn: ({ signal }) =>
      workspace === 'platform'
        ? listPlatformAnnouncementVersionRecipients(
            announcementId,
            effectiveVersionId,
            {
              status: params?.status,
              keyword: params?.keyword,
              page: params?.page,
              page_size: params?.page_size,
            },
            { signal },
          )
        : listAnnouncementVersionRecipients(announcementId, effectiveVersionId, params, { signal }),
  })
}

function getListQueryKeyPrefix(workspace: AnnouncementsWorkspace) {
  return workspace === 'platform' ? getListPlatformAnnouncementsQueryKey() : getListAnnouncementsQueryKey()
}

function getDetailQueryKeyPrefix(workspace: AnnouncementsWorkspace, announcementId: string) {
  return workspace === 'platform'
    ? getGetPlatformAnnouncementQueryKey(announcementId)
    : getGetAnnouncementQueryKey(announcementId)
}

export function useCreateAnnouncementDraftMutation(workspace: AnnouncementsWorkspace) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ['createAnnouncementDraft', workspace] as const,
    onMutate: async () => {
      await queryClient.cancelQueries({ queryKey: getListQueryKeyPrefix(workspace) })
    },
    mutationFn: (payload: CreateAnnouncementDraftRequest | CreatePlatformAnnouncementDraftRequest) =>
      workspace === 'platform'
        ? createPlatformAnnouncementDraft(payload as CreatePlatformAnnouncementDraftRequest)
        : createAnnouncementDraft(payload as CreateAnnouncementDraftRequest),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: getListQueryKeyPrefix(workspace) })
    },
  })
}

export interface UpdateAnnouncementDraftVariables {
  announcementId: string
  payload: UpdateAnnouncementDraftRequest | UpdatePlatformAnnouncementDraftRequest
}

export function useUpdateAnnouncementDraftMutation(workspace: AnnouncementsWorkspace) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ['updateAnnouncementDraft', workspace] as const,
    onMutate: async ({ announcementId }: UpdateAnnouncementDraftVariables) => {
      await Promise.all([
        queryClient.cancelQueries({ queryKey: getListQueryKeyPrefix(workspace) }),
        queryClient.cancelQueries({ queryKey: getDetailQueryKeyPrefix(workspace, announcementId) }),
      ])
    },
    mutationFn: ({ announcementId, payload }: UpdateAnnouncementDraftVariables) =>
      workspace === 'platform'
        ? updatePlatformAnnouncementDraft(announcementId, payload as UpdatePlatformAnnouncementDraftRequest)
        : updateAnnouncementDraft(announcementId, payload as UpdateAnnouncementDraftRequest),
    onSuccess: async (_data, variables) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: getListQueryKeyPrefix(workspace) }),
        queryClient.invalidateQueries({ queryKey: getDetailQueryKeyPrefix(workspace, variables.announcementId) }),
      ])
    },
  })
}

export function useDeleteAnnouncementDraftMutation(workspace: AnnouncementsWorkspace) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ['deleteAnnouncementDraft', workspace] as const,
    onMutate: async () => {
      await queryClient.cancelQueries({ queryKey: getListQueryKeyPrefix(workspace) })
    },
    mutationFn: (announcementId: string) =>
      workspace === 'platform'
        ? deletePlatformAnnouncementDraft(announcementId)
        : deleteAnnouncementDraft(announcementId),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: getListQueryKeyPrefix(workspace) })
    },
  })
}

export interface UpdateAnnouncementCollaboratorsVariables {
  announcementId: string
  payload: UpdateAnnouncementCollaboratorsRequest
}

export function useUpdateAnnouncementCollaboratorsMutation() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ['updateAnnouncementCollaborators'] as const,
    onMutate: async ({ announcementId }: UpdateAnnouncementCollaboratorsVariables) => {
      await queryClient.cancelQueries({ queryKey: getGetAnnouncementQueryKey(announcementId) })
    },
    mutationFn: ({ announcementId, payload }: UpdateAnnouncementCollaboratorsVariables) =>
      updateAnnouncementCollaborators(announcementId, payload),
    onSuccess: async (_data, variables) => {
      await queryClient.invalidateQueries({ queryKey: getGetAnnouncementQueryKey(variables.announcementId) })
    },
  })
}

export function useEstimateAnnouncementRecipientsMutation(workspace: AnnouncementsWorkspace) {
  return useMutation({
    mutationKey: ['estimateAnnouncementRecipients', workspace] as const,
    mutationFn: ({
      announcementId,
      targets,
    }: {
      announcementId: string
      targets?: AnnouncementTargets | PlatformAnnouncementTargets | null
    }) =>
      workspace === 'platform'
        ? estimatePlatformAnnouncementRecipients(announcementId, {
            targets: (targets ?? null) as PlatformAnnouncementTargets | null,
          })
        : estimateAnnouncementRecipients(announcementId, {
            targets: (targets ?? null) as AnnouncementTargets | null,
          }),
  })
}

export interface PublishAnnouncementVariables {
  announcementId: string
  payload: PublishAnnouncementRequest
}

export function usePublishAnnouncementMutation(workspace: AnnouncementsWorkspace) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ['publishAnnouncement', workspace] as const,
    onMutate: async ({ announcementId }: PublishAnnouncementVariables) => {
      await Promise.all([
        queryClient.cancelQueries({ queryKey: getListQueryKeyPrefix(workspace) }),
        queryClient.cancelQueries({ queryKey: getDetailQueryKeyPrefix(workspace, announcementId) }),
      ])
    },
    mutationFn: ({ announcementId, payload }: PublishAnnouncementVariables) =>
      workspace === 'platform'
        ? publishPlatformAnnouncement(announcementId, payload)
        : publishAnnouncement(announcementId, payload),
    onSuccess: async (_data, variables) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: getListQueryKeyPrefix(workspace) }),
        queryClient.invalidateQueries({ queryKey: getDetailQueryKeyPrefix(workspace, variables.announcementId) }),
      ])
    },
  })
}

export interface RevokeAnnouncementVariables {
  announcementId: string
  payload: RevokeAnnouncementRequest
}

export function useRevokeAnnouncementMutation(workspace: AnnouncementsWorkspace) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ['revokeAnnouncement', workspace] as const,
    onMutate: async ({ announcementId }: RevokeAnnouncementVariables) => {
      await Promise.all([
        queryClient.cancelQueries({ queryKey: getListQueryKeyPrefix(workspace) }),
        queryClient.cancelQueries({ queryKey: getDetailQueryKeyPrefix(workspace, announcementId) }),
      ])
    },
    mutationFn: ({ announcementId, payload }: RevokeAnnouncementVariables) =>
      workspace === 'platform'
        ? revokePlatformAnnouncement(announcementId, payload)
        : revokeAnnouncement(announcementId, payload),
    onSuccess: async (_data, variables) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: getListQueryKeyPrefix(workspace) }),
        queryClient.invalidateQueries({ queryKey: getDetailQueryKeyPrefix(workspace, variables.announcementId) }),
      ])
    },
  })
}

export function useCopyAnnouncementMutation(workspace: AnnouncementsWorkspace) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ['copyAnnouncement', workspace] as const,
    onMutate: async () => {
      await queryClient.cancelQueries({ queryKey: getListQueryKeyPrefix(workspace) })
    },
    mutationFn: (announcementId: string) =>
      workspace === 'platform' ? copyPlatformAnnouncement(announcementId) : copyAnnouncement(announcementId),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: getListQueryKeyPrefix(workspace) })
    },
  })
}

export function useExportAnnouncementRecipientsMutation(workspace: AnnouncementsWorkspace) {
  return useMutation({
    mutationKey: ['exportAnnouncementRecipients', workspace] as const,
    mutationFn: ({
      announcementId,
      versionId,
      params,
    }: {
      announcementId: string
      versionId: string
      params?: ExportAnnouncementVersionRecipientsParams & ExportPlatformAnnouncementVersionRecipientsParams
    }) =>
      workspace === 'platform'
        ? exportPlatformAnnouncementVersionRecipients(announcementId, versionId, {
            status: params?.status,
            keyword: params?.keyword,
          })
        : exportAnnouncementVersionRecipients(announcementId, versionId, params),
  })
}

export function useRemindAnnouncementUnviewedMutation(workspace: AnnouncementsWorkspace) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ['remindAnnouncementUnviewed', workspace] as const,
    onMutate: async ({ announcementId, versionId }: { announcementId: string; versionId: string }) => {
      const statsKey =
        workspace === 'platform'
          ? getGetPlatformAnnouncementVersionStatsQueryKey(announcementId, versionId)
          : getGetAnnouncementVersionStatsQueryKey(announcementId, versionId)
      const recipientsKey =
        workspace === 'platform'
          ? getListPlatformAnnouncementVersionRecipientsQueryKey(announcementId, versionId)
          : getListAnnouncementVersionRecipientsQueryKey(announcementId, versionId)
      await Promise.all([
        queryClient.cancelQueries({ queryKey: statsKey }),
        queryClient.cancelQueries({ queryKey: recipientsKey }),
      ])
    },
    mutationFn: ({ announcementId, versionId }: { announcementId: string; versionId: string }) =>
      workspace === 'platform'
        ? remindPlatformAnnouncementUnviewed(announcementId, versionId)
        : remindAnnouncementUnviewed(announcementId, versionId),
    onSuccess: async (_data, variables) => {
      const statsKey =
        workspace === 'platform'
          ? getGetPlatformAnnouncementVersionStatsQueryKey(variables.announcementId, variables.versionId)
          : getGetAnnouncementVersionStatsQueryKey(variables.announcementId, variables.versionId)
      const recipientsKey =
        workspace === 'platform'
          ? getListPlatformAnnouncementVersionRecipientsQueryKey(variables.announcementId, variables.versionId)
          : getListAnnouncementVersionRecipientsQueryKey(variables.announcementId, variables.versionId)
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: statsKey }),
        queryClient.invalidateQueries({ queryKey: recipientsKey }),
      ])
    },
  })
}

export async function uploadAnnouncementAssetFile(
  workspace: AnnouncementsWorkspace,
  file: File,
  purpose: 'inline_image' | 'attachment',
): Promise<UploadedAnnouncementAssetResponse> {
  const response =
    workspace === 'platform'
      ? await uploadPlatformAnnouncementAsset({ file, purpose })
      : await uploadAnnouncementAsset({ file, purpose })
  if (response.status !== 200) {
    throw new Error('素材上传失败')
  }
  return response.data
}

export async function fetchAnnouncementEditorAssetBlob(
  workspace: AnnouncementsWorkspace,
  announcementId: string | null,
  fileId: string,
  stagedFileIds: ReadonlySet<string>,
  signal?: AbortSignal,
): Promise<Blob> {
  const useStaged = announcementId === null || stagedFileIds.has(fileId)
  if (useStaged) {
    const res =
      workspace === 'platform'
        ? await downloadPlatformAnnouncementStagedAsset(fileId, { signal })
        : await downloadAnnouncementStagedAsset(fileId, { signal })
    if (res.status !== 200) {
      throw new Error('加载暂存素材失败')
    }
    return res.data
  }
  const res =
    workspace === 'platform'
      ? await downloadPlatformAnnouncementAsset(announcementId, fileId, { signal })
      : await downloadAnnouncementAsset(announcementId, fileId, { signal })
  if (res.status !== 200) {
    throw new Error('加载公告素材失败')
  }
  return res.data
}

export function useAnnouncementsSseSync(
  workspace: AnnouncementsWorkspace,
  options?: { announcementId?: string | null; versionId?: string | null; sessionManager?: SessionManager },
) {
  const queryClient = useQueryClient()
  const sessionManager = options?.sessionManager ?? defaultSessionManager
  const announcementId = options?.announcementId ?? null
  const versionId = options?.versionId ?? null

  // 公告事件也可能先于强制公告门禁状态到达本页（管理员本人也可能是强制公告收件人）：先核对门禁，放行后才补拉管理列表
  const invalidate = () => {
    void runAfterAnnouncementGateCheck(sessionManager, queryClient, () => {
      void queryClient.invalidateQueries({ queryKey: getListQueryKeyPrefix(workspace) })
      if (announcementId) {
        void queryClient.invalidateQueries({ queryKey: getDetailQueryKeyPrefix(workspace, announcementId) })
      }
      if (announcementId && versionId) {
        const statsKey =
          workspace === 'platform'
            ? getGetPlatformAnnouncementVersionStatsQueryKey(announcementId, versionId)
            : getGetAnnouncementVersionStatsQueryKey(announcementId, versionId)
        const recipientsKey =
          workspace === 'platform'
            ? getListPlatformAnnouncementVersionRecipientsQueryKey(announcementId, versionId)
            : getListAnnouncementVersionRecipientsQueryKey(announcementId, versionId)
        void queryClient.invalidateQueries({ queryKey: statsKey })
        void queryClient.invalidateQueries({ queryKey: recipientsKey })
      }
    })
  }

  useSseEvent('announcement.changed', invalidate, { client: sessionManager.sseClient })
  useSseEvent('announcement.acknowledged', invalidate, { client: sessionManager.sseClient })
  useSseResync(invalidate, { client: sessionManager.sseClient })
}
