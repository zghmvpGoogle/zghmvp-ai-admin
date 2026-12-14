import { Alert, Button, Card, CloseButton, Input, InputGroup, Modal, Spinner, Switch, TextArea } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import {
  AlertTriangle,
  ArrowLeft,
  BarChart3,
  Copy,
  History,
  RefreshCw,
  Save,
  Send,
  ShieldAlert,
  Undo2,
} from 'lucide-react'
import { useCallback, useMemo, useRef, useState } from 'react'
import { useStore } from 'zustand'

import {
  AiContextRouteName,
  AnnouncementStatus,
  ErrorCode,
  NotificationLevel,
  type AnnouncementDetailResponse,
  type AnnouncementTargets,
  type PlatformAnnouncementTargets,
} from '@/api/generated/model'
import { Can, hasPermission } from '@/components/common/Can'
import { ProChip } from '@/components/common/ProChip'
import { INCOMPLETE_DATETIME_ERROR, ProDateTimePicker } from '@/components/common/ProDateTimePicker'
import { ProSelect } from '@/components/common/ProSelect'
import { RichTextEditor } from '@/components/common/rich-text/RichTextEditor'
import { RichTextView } from '@/components/common/rich-text/RichTextView'
import {
  DEFAULT_EMPTY_TIPTAP_DOC,
  type RichTextUploadedAsset,
  type TiptapDocJSON,
} from '@/components/common/rich-text/types'
import { serializeEditorDocForBackend } from '@/components/common/rich-text/validation'
import { AiFill } from '@/features/ai/components/AiFill'
import { AiWritingAssist, type AiWritingAssistApplyPayload } from '@/features/ai/components/AiWritingAssist'
import { useAiPageContext } from '@/features/ai/context-store'
import { RevokeAnnouncementModal } from '@/features/announcements/components/RevokeAnnouncementModal'
import { CollaboratorsCard, TargetSelectorCard } from '@/features/announcements/components/TargetSelectorCard'
import {
  ANNOUNCEMENT_LEVEL_OPTIONS,
  ANNOUNCEMENT_PERMISSIONS,
  ANNOUNCEMENT_STATUS_META,
  ANNOUNCEMENT_VERSION_STATUS_META,
  DEFAULT_URGENT_MIN_READ_SECONDS,
  FALLBACK_MAX_MIN_READ_SECONDS,
  getAnnouncementEditHref,
  getAnnouncementsBasePath,
  getAnnouncementStatsHref,
  type AnnouncementsWorkspace,
} from '@/features/announcements/constants'
import {
  fetchAnnouncementEditorAssetBlob,
  uploadAnnouncementAssetFile,
  useAnnouncementDetailQuery,
  useCopyAnnouncementMutation,
  useCreateAnnouncementDraftMutation,
  useEstimateAnnouncementRecipientsMutation,
  usePublishAnnouncementMutation,
  useUpdateAnnouncementDraftMutation,
} from '@/features/announcements/hooks'
import { NOTIFICATION_LEVEL_META } from '@/features/notifications/constants'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import {
  formatDateTime,
  formatNumber,
  parseShanghaiDateTimeLocalToIso,
  toShanghaiDateTimeLocalValue,
} from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

const EMPTY_PERMISSIONS: readonly string[] = []

export interface AnnouncementEditorPageProps {
  workspace: AnnouncementsWorkspace
  mode: 'new' | 'edit'
  announcementId?: string
  sessionManager?: SessionManager
}

function parseTenantTargets(raw: unknown): AnnouncementTargets {
  if (typeof raw !== 'object' || raw === null) {
    return { all: true, departments: [], roles: [], groups: [], employees: [] }
  }
  const record = raw as Record<string, unknown>
  return {
    all: Boolean(record.all),
    departments: Array.isArray(record.departments) ? (record.departments as AnnouncementTargets['departments']) : [],
    roles: Array.isArray(record.roles) ? (record.roles as string[]) : [],
    groups: Array.isArray(record.groups) ? (record.groups as string[]) : [],
    employees: Array.isArray(record.employees) ? (record.employees as string[]) : [],
  }
}

function parsePlatformTargets(raw: unknown): PlatformAnnouncementTargets {
  if (typeof raw !== 'object' || raw === null) {
    return { all_tenants: true, tenant_ids: [] }
  }
  const record = raw as Record<string, unknown>
  return {
    all_tenants: Boolean(record.all_tenants),
    tenant_ids: Array.isArray(record.tenant_ids) ? (record.tenant_ids as string[]) : [],
  }
}

function hasAnyTarget(
  workspace: AnnouncementsWorkspace,
  tenantTargets: AnnouncementTargets,
  platformTargets: PlatformAnnouncementTargets,
): boolean {
  if (workspace === 'platform') {
    return Boolean(platformTargets.all_tenants) || (platformTargets.tenant_ids?.length ?? 0) > 0
  }
  return (
    Boolean(tenantTargets.all) ||
    (tenantTargets.departments?.length ?? 0) > 0 ||
    (tenantTargets.roles?.length ?? 0) > 0 ||
    (tenantTargets.groups?.length ?? 0) > 0 ||
    (tenantTargets.employees?.length ?? 0) > 0
  )
}

interface EditorFormProps {
  workspace: AnnouncementsWorkspace
  mode: 'new' | 'edit'
  initialDetail: AnnouncementDetailResponse | null
  sessionManager: SessionManager
  onReloadLatest: () => Promise<void>
}

function AnnouncementEditorForm({ workspace, mode, initialDetail, sessionManager, onReloadLatest }: EditorFormProps) {
  const router = useRouter()
  const perms = ANNOUNCEMENT_PERMISSIONS[workspace]
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions ?? EMPTY_PERMISSIONS)
  const maxMinReadSeconds = useStore(
    sessionManager.store,
    (state) => state.session?.display?.announcement_max_min_read_seconds ?? FALLBACK_MAX_MIN_READ_SECONDS,
  )

  const hasEditPerm = hasPermission(permissions, perms.edit)
  const hasPublishPerm = hasPermission(permissions, perms.publish)
  const hasUrgentPerm = hasPermission(permissions, perms.publishUrgent)
  const hasForcedPerm = hasPermission(permissions, perms.publishForced)
  const hasRevokePerm = hasPermission(permissions, perms.revoke)

  const [savedAnnouncementId, setSavedAnnouncementId] = useState<string | null>(initialDetail?.id ?? null)
  const [draftVersion, setDraftVersion] = useState<number>(initialDetail?.version ?? 1)
  const [announcementStatus, setAnnouncementStatus] = useState<AnnouncementStatus>(
    initialDetail?.status ?? AnnouncementStatus.draft,
  )
  const [currentVersionNo, setCurrentVersionNo] = useState<number>(initialDetail?.current_version_no ?? 0)

  const [title, setTitle] = useState<string>(initialDetail?.title ?? '')
  const [summary, setSummary] = useState<string>(initialDetail?.summary ?? '')
  const [content, setContent] = useState<TiptapDocJSON>(
    initialDetail ? serializeEditorDocForBackend(initialDetail.content) : DEFAULT_EMPTY_TIPTAP_DOC,
  )
  const [level, setLevel] = useState<NotificationLevel>(initialDetail?.level ?? NotificationLevel.normal)
  const [enforced, setEnforced] = useState<boolean>(initialDetail?.enforced ?? false)
  const [minReadSecondsInput, setMinReadSecondsInput] = useState<string>(
    String(initialDetail?.min_read_seconds ?? DEFAULT_URGENT_MIN_READ_SECONDS),
  )
  const [tenantTargets, setTenantTargets] = useState<AnnouncementTargets>(() =>
    initialDetail
      ? parseTenantTargets(initialDetail.targets)
      : { all: true, departments: [], roles: [], groups: [], employees: [] },
  )
  const parsedMinReadSeconds = useMemo(() => {
    const trimmed = minReadSecondsInput.trim()
    if (!/^\d+$/.test(trimmed)) {
      return Number.NaN
    }
    return Number(trimmed)
  }, [minReadSecondsInput])
  const [platformTargets, setPlatformTargets] = useState<PlatformAnnouncementTargets>(() =>
    initialDetail ? parsePlatformTargets(initialDetail.targets) : { all_tenants: true, tenant_ids: [] },
  )
  const [scheduledAtLocal, setScheduledAtLocal] = useState<string>(() =>
    toShanghaiDateTimeLocalValue(initialDetail?.scheduled_at),
  )
  const [scheduledAtIncomplete, setScheduledAtIncomplete] = useState(false)
  const [scheduledAtError, setScheduledAtError] = useState<string | null>(null)
  const [expiresAtLocal, setExpiresAtLocal] = useState<string>(() =>
    toShanghaiDateTimeLocalValue(initialDetail?.expires_at),
  )
  const [expiresAtIncomplete, setExpiresAtIncomplete] = useState(false)
  const [expiresAtError, setExpiresAtError] = useState<string | null>(null)
  const [pinned, setPinned] = useState<boolean>(initialDetail?.pinned ?? false)
  const [isDirty, setIsDirty] = useState<boolean>(false)

  const stagedFileIdsRef = useRef<Set<string>>(new Set())

  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger' | 'warning'; message: string } | null>(null)
  const [versionConflict, setVersionConflict] = useState<{ currentVersion: number | null } | null>(null)
  const [isReloadingLatest, setIsReloadingLatest] = useState(false)

  const [publishConfirmOpen, setPublishConfirmOpen] = useState(false)
  const [estimatedCount, setEstimatedCount] = useState<number | null>(null)
  const [publishError, setPublishError] = useState<string | null>(null)
  const [revokeModalOpen, setRevokeModalOpen] = useState(false)

  const createDraftMutation = useCreateAnnouncementDraftMutation(workspace)
  const updateDraftMutation = useUpdateAnnouncementDraftMutation(workspace)
  const estimateMutation = useEstimateAnnouncementRecipientsMutation(workspace)
  const publishMutation = usePublishAnnouncementMutation(workspace)
  const copyMutation = useCopyAnnouncementMutation(workspace)

  const canEditForm =
    mode === 'new'
      ? hasEditPerm
      : hasEditPerm && (initialDetail?.can_edit ?? true) && announcementStatus !== AnnouncementStatus.revoked
  const isTenantDraftAiAllowed =
    workspace === 'tenant' && announcementStatus === AnnouncementStatus.draft && canEditForm

  useAiPageContext({
    enabled: workspace === 'tenant',
    routeName: AiContextRouteName['tenantannouncements-edit'],
    selected: savedAnnouncementId ? { type: 'announcement', ids: [savedAnnouncementId] } : null,
    filter: {},
  })

  const aiFillCurrentValues = useMemo<Record<string, unknown>>(
    () => ({
      title,
      summary,
      level,
      pinned,
      scheduled_at: scheduledAtLocal ? parseShanghaiDateTimeLocalToIso(scheduledAtLocal) : null,
      expires_at: expiresAtLocal ? parseShanghaiDateTimeLocalToIso(expiresAtLocal) : null,
      targets: {
        all: Boolean(tenantTargets.all),
        departments: tenantTargets.departments ?? [],
        roles: tenantTargets.roles ?? [],
        groups: tenantTargets.groups ?? [],
      },
    }),
    [expiresAtLocal, level, pinned, scheduledAtLocal, summary, tenantTargets, title],
  )

  const handleApplyAiFill = useCallback((values: Record<string, unknown>) => {
    if (typeof values.title === 'string') {
      setTitle(values.title.slice(0, 120))
    }
    if (typeof values.summary === 'string') {
      setSummary(values.summary.slice(0, 300))
    }
    if (
      typeof values.level === 'string' &&
      Object.values(NotificationLevel).includes(values.level as NotificationLevel)
    ) {
      setLevel(values.level as NotificationLevel)
    }
    if (typeof values.pinned === 'boolean') {
      setPinned(values.pinned)
    }
    if (typeof values.scheduled_at === 'string') {
      setScheduledAtLocal(toShanghaiDateTimeLocalValue(values.scheduled_at))
    }
    if (typeof values.expires_at === 'string') {
      setExpiresAtLocal(toShanghaiDateTimeLocalValue(values.expires_at))
    }
    if (typeof values.targets === 'object' && values.targets !== null) {
      const nextRaw = values.targets as Record<string, unknown>
      setTenantTargets((prev) => ({
        all: Boolean(nextRaw.all),
        departments: Array.isArray(nextRaw.departments)
          ? (nextRaw.departments as AnnouncementTargets['departments'])
          : prev.departments,
        roles: Array.isArray(nextRaw.roles) ? (nextRaw.roles as string[]) : prev.roles,
        groups: Array.isArray(nextRaw.groups) ? (nextRaw.groups as string[]) : prev.groups,
        // 严禁 AI 改动已选指定员工列表
        employees: prev.employees ?? [],
      }))
    }
    // 仅标记表单已修改，绝不自动保存草稿
    setIsDirty(true)
  }, [])

  const applyOptionalSuggestions = useCallback((payload: AiWritingAssistApplyPayload) => {
    if (payload.titleSuggestion) {
      setTitle(payload.titleSuggestion.slice(0, 120))
    }
    if (payload.summarySuggestion) {
      setSummary(payload.summarySuggestion.slice(0, 300))
    }
  }, [])

  const handleReplaceAiWriting = useCallback(
    (payload: AiWritingAssistApplyPayload) => {
      setContent(payload.content)
      applyOptionalSuggestions(payload)
      setIsDirty(true)
    },
    [applyOptionalSuggestions],
  )

  const handleInsertAiWriting = useCallback(
    (payload: AiWritingAssistApplyPayload) => {
      setContent((prev) => {
        const prevNodes: unknown[] = Array.isArray(prev.content) ? prev.content : []
        const nextNodes: unknown[] = Array.isArray(payload.content.content) ? payload.content.content : []
        const firstPrev =
          prevNodes.length === 1 && typeof prevNodes[0] === 'object' && prevNodes[0] !== null
            ? (prevNodes[0] as Record<string, unknown>)
            : null
        const isPrevEmptyParagraph =
          firstPrev !== null &&
          firstPrev.type === 'paragraph' &&
          (!Array.isArray(firstPrev.content) || firstPrev.content.length === 0)
        return {
          type: 'doc',
          content: isPrevEmptyParagraph ? [...nextNodes] : [...prevNodes, ...nextNodes],
        }
      })
      applyOptionalSuggestions(payload)
      setIsDirty(true)
    },
    [applyOptionalSuggestions],
  )
  const isRevision = currentVersionNo > 0
  const isBusy =
    createDraftMutation.isPending ||
    updateDraftMutation.isPending ||
    estimateMutation.isPending ||
    publishMutation.isPending

  const handleUploadAsset = useCallback(
    async (file: File, purpose: 'inline_image' | 'attachment'): Promise<RichTextUploadedAsset> => {
      const uploaded = await uploadAnnouncementAssetFile(workspace, file, purpose)
      stagedFileIdsRef.current.add(uploaded.file_id)
      setIsDirty(true)
      return {
        file_id: uploaded.file_id,
        original_name: uploaded.original_name,
        size_bytes: uploaded.size_bytes,
        mime_type: uploaded.mime_type,
      }
    },
    [workspace],
  )

  const handleFetchAsset = useCallback(
    (fileId: string, signal?: AbortSignal) =>
      fetchAnnouncementEditorAssetBlob(workspace, savedAnnouncementId, fileId, stagedFileIdsRef.current, signal),
    [savedAnnouncementId, workspace],
  )

  const validateForSaveOrPublish = (forPublish: boolean): string | null => {
    const trimmedTitle = title.trim()
    if (forPublish && !trimmedTitle) {
      return '发布前请填写公告标题'
    }
    if (trimmedTitle.length > 120) {
      return '公告标题不能超过 120 字'
    }
    if (summary.trim().length > 300) {
      return '公告摘要不能超过 300 字'
    }
    if (level === NotificationLevel.urgent) {
      if (
        !Number.isInteger(parsedMinReadSeconds) ||
        parsedMinReadSeconds < 0 ||
        parsedMinReadSeconds > maxMinReadSeconds
      ) {
        return `最短阅读秒数须为 0 至 ${String(maxMinReadSeconds)} 之间的整数`
      }
    }
    if (scheduledAtIncomplete) {
      setScheduledAtError(INCOMPLETE_DATETIME_ERROR)
      return INCOMPLETE_DATETIME_ERROR
    }
    if (expiresAtIncomplete) {
      setExpiresAtError(INCOMPLETE_DATETIME_ERROR)
      return INCOMPLETE_DATETIME_ERROR
    }
    setScheduledAtError(null)
    setExpiresAtError(null)
    if (forPublish) {
      if (!hasAnyTarget(workspace, tenantTargets, platformTargets)) {
        return workspace === 'platform'
          ? '请选择发送目标（开启“全部就绪租户”或至少指定一个租户）'
          : '请选择发送目标（开启“全租户有效成员”或至少选择一个部门/角色/用户组/员工）'
      }
      if (level === NotificationLevel.banner && !expiresAtLocal.trim()) {
        return '横幅级别公告必须设置到期时间'
      }
    }
    return null
  }

  const buildDraftPayloadFields = () => {
    const normalizedContent = serializeEditorDocForBackend(content)
    const effectiveEnforced = level === NotificationLevel.urgent && hasForcedPerm ? enforced : false
    const effectiveMinRead =
      level === NotificationLevel.urgent && Number.isInteger(parsedMinReadSeconds)
        ? Math.max(0, Math.min(parsedMinReadSeconds, maxMinReadSeconds))
        : 0
    return {
      title: title.trim() || '未命名公告草稿',
      summary: summary.trim() || null,
      content: normalizedContent as Record<string, unknown>,
      level,
      enforced: effectiveEnforced,
      min_read_seconds: effectiveMinRead,
      scheduled_at: parseShanghaiDateTimeLocalToIso(scheduledAtLocal),
      expires_at: parseShanghaiDateTimeLocalToIso(expiresAtLocal),
      pinned,
      targets: workspace === 'platform' ? platformTargets : tenantTargets,
    }
  }

  const persistDraft = async (): Promise<{ id: string; version: number } | null> => {
    setVersionConflict(null)
    const fields = buildDraftPayloadFields()

    try {
      if (savedAnnouncementId === null) {
        const response = await createDraftMutation.mutateAsync(
          workspace === 'platform'
            ? {
                ...fields,
                targets: platformTargets,
              }
            : {
                ...fields,
                targets: tenantTargets,
              },
        )
        if (response.status === 200) {
          stagedFileIdsRef.current.clear()
          setSavedAnnouncementId(response.data.id)
          setDraftVersion(response.data.version)
          setAnnouncementStatus(response.data.status)
          setCurrentVersionNo(response.data.current_version_no)
          setIsDirty(false)
          return { id: response.data.id, version: response.data.version }
        }
        return null
      }

      const response = await updateDraftMutation.mutateAsync({
        announcementId: savedAnnouncementId,
        payload:
          workspace === 'platform'
            ? {
                ...fields,
                targets: platformTargets,
                expected_version: draftVersion,
              }
            : {
                ...fields,
                targets: tenantTargets,
                expected_version: draftVersion,
              },
      })
      if (response.status === 200) {
        stagedFileIdsRef.current.clear()
        setDraftVersion(response.data.version)
        setAnnouncementStatus(response.data.status)
        setCurrentVersionNo(response.data.current_version_no)
        setIsDirty(false)
        return { id: response.data.id, version: response.data.version }
      }
      return null
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return null
      }
      if (error instanceof ApiError) {
        if (error.code === ErrorCode.OBJECT_VERSION_CONFLICT) {
          const detail = error.response.detail as Record<string, unknown> | null | undefined
          const latest = typeof detail?.current_version === 'number' ? detail.current_version : null
          setVersionConflict({ currentVersion: latest })
          return null
        }
        setFeedback({ status: 'danger', message: error.response.message || '保存草稿失败，请检查表单内容' })
        return null
      }
      setFeedback({ status: 'danger', message: '网络异常，保存草稿失败' })
      return null
    }
  }

  const handleSaveDraft = async () => {
    setFeedback(null)
    const validationError = validateForSaveOrPublish(false)
    if (validationError) {
      setFeedback({ status: 'danger', message: validationError })
      return
    }
    const saved = await persistDraft()
    if (!saved) {
      return
    }
    setFeedback({ status: 'success', message: `草稿已保存（版本 v${formatNumber(saved.version)}）` })
    if (mode === 'new') {
      void router.navigate({ href: getAnnouncementEditHref(workspace, saved.id), replace: true })
    }
  }

  const handleOpenPublishModal = async () => {
    setFeedback(null)
    setPublishError(null)
    const validationError = validateForSaveOrPublish(true)
    if (validationError) {
      setFeedback({ status: 'danger', message: validationError })
      return
    }

    let targetId = savedAnnouncementId
    if (targetId === null || isDirty) {
      const saved = await persistDraft()
      if (!saved) {
        return
      }
      targetId = saved.id
    }

    try {
      const estimateResp = await estimateMutation.mutateAsync({
        announcementId: targetId,
        targets: workspace === 'platform' ? platformTargets : tenantTargets,
      })
      if (estimateResp.status === 200) {
        setEstimatedCount(estimateResp.data.estimated_count)
        setPublishConfirmOpen(true)
      }
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }
      if (error instanceof ApiError) {
        setFeedback({ status: 'danger', message: error.response.message || '预估收件人数失败，请稍后重试' })
      } else {
        setFeedback({ status: 'danger', message: '网络异常，预估收件人数失败' })
      }
    }
  }

  const handleConfirmPublish = async () => {
    if (!savedAnnouncementId) {
      return
    }
    setPublishError(null)
    try {
      const response = await publishMutation.mutateAsync({
        announcementId: savedAnnouncementId,
        payload: { expected_version: draftVersion },
      })
      if (response.status === 200) {
        setPublishConfirmOpen(false)
        setAnnouncementStatus(AnnouncementStatus.published)
        setCurrentVersionNo(response.data.version_no)
        setFeedback({
          status: 'success',
          message: scheduledAtLocal.trim()
            ? `公告 v${formatNumber(response.data.version_no)} 已提交定时发布`
            : `公告 v${formatNumber(response.data.version_no)} 已提交发布，正在生成收件快照`,
        })
        if (mode === 'new') {
          void router.navigate({ href: getAnnouncementEditHref(workspace, savedAnnouncementId), replace: true })
        }
      }
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }
      if (error instanceof ApiError) {
        if (error.code === ErrorCode.OBJECT_VERSION_CONFLICT) {
          const detail = error.response.detail as Record<string, unknown> | null | undefined
          const latest = typeof detail?.current_version === 'number' ? detail.current_version : null
          setPublishConfirmOpen(false)
          setVersionConflict({ currentVersion: latest })
          return
        }
        setPublishError(error.response.message || '发布公告失败，请检查权限与配置')
      } else {
        setPublishError('网络异常，发布公告失败')
      }
    }
  }

  const handleCopy = async () => {
    if (!savedAnnouncementId) {
      return
    }
    setFeedback(null)
    try {
      const response = await copyMutation.mutateAsync(savedAnnouncementId)
      if (response.status === 200) {
        void router.navigate({ href: getAnnouncementEditHref(workspace, response.data.id) })
      }
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }
      if (error instanceof ApiError) {
        setFeedback({ status: 'danger', message: error.response.message || '复制新建失败' })
      } else {
        setFeedback({ status: 'danger', message: '网络异常，复制新建失败' })
      }
    }
  }

  const handleReloadAfterConflict = async () => {
    setIsReloadingLatest(true)
    try {
      await onReloadLatest()
    } finally {
      setIsReloadingLatest(false)
    }
  }

  const versions = useMemo(() => initialDetail?.versions ?? [], [initialDetail])
  const statusMeta = ANNOUNCEMENT_STATUS_META[announcementStatus]

  return (
    <div className="flex flex-col gap-3" data-testid="announcement-editor-page">
      {/* 顶部操作条 */}
      <Card className="rounded-lg border border-separator bg-surface p-0">
        <Card.Content className="flex flex-row flex-wrap items-center justify-between gap-3 px-4 py-3">
          <div className="flex flex-wrap items-center gap-2.5">
            <Button
              variant="ghost"
              onPress={() => {
                void router.navigate({ href: getAnnouncementsBasePath(workspace) })
              }}
            >
              <ArrowLeft className="size-3.5" aria-hidden="true" />
              返回列表
            </Button>
            <span className="h-4 w-px bg-separator" aria-hidden="true" />
            <h1 className="text-base font-semibold text-foreground">
              {mode === 'new' ? '新建公告' : isRevision ? '修订公告' : '编辑公告'}
            </h1>
            <ProChip tone={statusMeta.tone}>{statusMeta.label}</ProChip>
            {savedAnnouncementId ? <ProChip tone="default">草稿 v{formatNumber(draftVersion)}</ProChip> : null}
            {currentVersionNo > 0 ? <ProChip tone="accent">当前版本 v{formatNumber(currentVersionNo)}</ProChip> : null}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {savedAnnouncementId && versions.length > 0 ? (
              <Button
                variant="outline"
                onPress={() => {
                  void router.navigate({
                    href: getAnnouncementStatsHref(workspace, savedAnnouncementId, versions[0]?.version_id),
                  })
                }}
              >
                <BarChart3 className="size-3.5" aria-hidden="true" />
                阅读统计
              </Button>
            ) : null}

            {savedAnnouncementId && hasEditPerm ? (
              <Button
                variant="outline"
                isPending={copyMutation.isPending}
                onPress={() => {
                  void handleCopy()
                }}
              >
                <Copy className="size-3.5" aria-hidden="true" />
                复制新建
              </Button>
            ) : null}

            {savedAnnouncementId && hasRevokePerm && announcementStatus === AnnouncementStatus.published ? (
              <Button
                variant="danger"
                onPress={() => {
                  setRevokeModalOpen(true)
                }}
              >
                <Undo2 className="size-3.5" aria-hidden="true" />
                撤回公告
              </Button>
            ) : null}

            {canEditForm ? (
              <Button
                variant="outline"
                isPending={createDraftMutation.isPending || updateDraftMutation.isPending}
                onPress={() => {
                  void handleSaveDraft()
                }}
              >
                <Save className="size-3.5" aria-hidden="true" />
                保存草稿
              </Button>
            ) : null}

            {hasPublishPerm && announcementStatus !== AnnouncementStatus.revoked ? (
              <Can permission={perms.publish} sessionManager={sessionManager}>
                <Button
                  variant="primary"
                  isDisabled={isBusy}
                  isPending={estimateMutation.isPending || publishMutation.isPending}
                  onPress={() => {
                    void handleOpenPublishModal()
                  }}
                >
                  <Send className="size-3.5" aria-hidden="true" />
                  {isRevision ? '发布修订版' : '发布公告'}
                </Button>
              </Can>
            ) : null}
          </div>
        </Card.Content>
      </Card>

      {/* 乐观锁版本冲突提示 */}
      {versionConflict !== null ? (
        <Alert status="warning" role="alert" data-testid="announcement-version-conflict-alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>内容已被他人更新</Alert.Title>
            <Alert.Description>
              {versionConflict.currentVersion !== null
                ? `服务端草稿已更新至版本 v${formatNumber(versionConflict.currentVersion)}，为避免覆盖他人修改，请先重新加载最新内容。`
                : '服务端草稿已被他人更新，请重新加载最新内容后再继续编辑。'}
            </Alert.Description>
          </Alert.Content>
          <Button
            size="sm"
            variant="primary"
            isPending={isReloadingLatest}
            onPress={() => {
              void handleReloadAfterConflict()
            }}
          >
            <RefreshCw className="size-3.5" aria-hidden="true" />
            重新加载最新内容
          </Button>
        </Alert>
      ) : null}

      {announcementStatus === AnnouncementStatus.revoked && initialDetail?.revoke_reason ? (
        <Alert status="danger" role="status">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>该公告已于 {formatDateTime(initialDetail.revoked_at)} 撤回</Alert.Title>
            <Alert.Description>
              撤回原因：{initialDetail.revoke_reason}（如需重新发送请点击“复制新建”）。
            </Alert.Description>
          </Alert.Content>
        </Alert>
      ) : null}

      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭编辑提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      {/* 主体两栏布局 */}
      <div className="grid grid-cols-1 gap-3 @4xl:grid-cols-12">
        {/* 左栏：标题、摘要、富文本正文、版本历史 */}
        <div className="flex min-w-0 flex-col gap-3 @4xl:col-span-8">
          <Card className="rounded-lg border border-separator bg-surface p-0">
            <Card.Header className="flex flex-row flex-wrap items-center justify-between gap-2 border-b border-separator px-4 py-3">
              <Card.Title className="text-sm font-semibold text-foreground">公告内容</Card.Title>
              {isTenantDraftAiAllowed ? (
                <AiFill
                  formKey="announcements.edit"
                  currentValues={aiFillCurrentValues}
                  requiredPermission={perms.edit}
                  sessionManager={sessionManager}
                  onFill={handleApplyAiFill}
                />
              ) : null}
            </Card.Header>
            <Card.Content className="flex flex-col gap-4 p-4">
              <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground">
                <span>
                  公告标题 <span className="text-danger">*</span>
                </span>
                <Input
                  aria-label="公告标题"
                  placeholder="请输入公告标题（最多 120 字）"
                  maxLength={120}
                  disabled={!canEditForm}
                  value={title}
                  onChange={(event) => {
                    setTitle(event.target.value)
                    setIsDirty(true)
                  }}
                />
              </label>

              <label className="flex flex-col gap-1.5 text-xs font-medium text-foreground">
                <span>公告摘要（选填）</span>
                <TextArea
                  aria-label="公告摘要"
                  placeholder="简短概括公告核心内容，将展示在消息中心与列表摘要中（最多 300 字）"
                  rows={2}
                  maxLength={300}
                  disabled={!canEditForm}
                  value={summary}
                  onChange={(event) => {
                    setSummary(event.target.value)
                    setIsDirty(true)
                  }}
                />
              </label>

              <div className="flex flex-col gap-1.5">
                <span className="text-xs font-medium text-foreground">公告正文</span>
                {isTenantDraftAiAllowed ? (
                  <AiWritingAssist
                    formKey="announcements.edit"
                    current={{
                      title,
                      summary: summary || null,
                      content,
                      level,
                    }}
                    requiredPermission={perms.edit}
                    sessionManager={sessionManager}
                    onReplaceContent={handleReplaceAiWriting}
                    onInsertContent={handleInsertAiWriting}
                  />
                ) : null}
                {canEditForm ? (
                  <RichTextEditor
                    value={content}
                    placeholder="请输入公告正文，支持标题、列表、链接、图片与附件…"
                    onChange={(nextDoc) => {
                      setContent(nextDoc)
                      setIsDirty(true)
                    }}
                    onUploadImage={(file) => handleUploadAsset(file, 'inline_image')}
                    onUploadAttachment={(file) => handleUploadAsset(file, 'attachment')}
                    fetchAsset={handleFetchAsset}
                  />
                ) : (
                  <div className="rounded-lg border border-separator bg-surface-secondary p-4">
                    <RichTextView content={content} fetchAsset={handleFetchAsset} />
                  </div>
                )}
              </div>
            </Card.Content>
          </Card>

          {versions.length > 0 && savedAnnouncementId ? (
            <Card className="rounded-lg border border-separator bg-surface p-0">
              <Card.Header className="flex flex-row items-center gap-2 border-b border-separator px-4 py-3">
                <History className="size-4 text-accent" aria-hidden="true" />
                <Card.Title className="text-sm font-semibold text-foreground">发布版本历史</Card.Title>
              </Card.Header>
              <Card.Content className="p-0">
                <ul className="divide-y divide-separator text-xs">
                  {versions.map((ver) => {
                    const verStatusMeta = ANNOUNCEMENT_VERSION_STATUS_META[ver.status]
                    const levelMeta = NOTIFICATION_LEVEL_META[ver.level]
                    return (
                      <li
                        key={ver.version_id}
                        className="flex flex-wrap items-center justify-between gap-2 px-4 py-2.5"
                      >
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="font-semibold text-foreground tabular-nums">
                            v{formatNumber(ver.version_no)}
                          </span>
                          <ProChip tone={verStatusMeta.tone}>{verStatusMeta.label}</ProChip>
                          <ProChip tone={levelMeta.chipTone}>{levelMeta.label}</ProChip>
                          {ver.enforced ? <ProChip tone="danger">强制</ProChip> : null}
                          <span className="text-muted tabular-nums">收件 {formatNumber(ver.recipient_count)} 人</span>
                        </div>
                        <div className="flex items-center gap-2">
                          <span className="text-muted tabular-nums">
                            {formatDateTime(ver.activated_at ?? ver.publish_requested_at)}
                          </span>
                          <Button
                            size="sm"
                            variant="ghost"
                            onPress={() => {
                              void router.navigate({
                                href: getAnnouncementStatsHref(workspace, savedAnnouncementId, ver.version_id),
                              })
                            }}
                          >
                            查看统计
                          </Button>
                        </div>
                      </li>
                    )
                  })}
                </ul>
              </Card.Content>
            </Card>
          ) : null}
        </div>

        {/* 右栏：发布设置、发送目标、协作者 */}
        <div className="flex min-w-0 flex-col gap-3 @4xl:col-span-4">
          <Card className="rounded-lg border border-separator bg-surface p-0">
            <Card.Header className="border-b border-separator px-4 py-3">
              <Card.Title className="text-sm font-semibold text-foreground">发布设置</Card.Title>
            </Card.Header>
            <Card.Content className="flex flex-col gap-4 p-4 text-xs">
              <div className="flex flex-col gap-1.5 font-medium text-foreground">
                <label htmlFor="announcement-level-select">提醒级别</label>
                <ProSelect
                  id="announcement-level-select"
                  aria-label="提醒级别"
                  disabled={!canEditForm}
                  value={level}
                  onChange={(nextValue) => {
                    const nextLevel = nextValue as NotificationLevel
                    setLevel(nextLevel)
                    if (nextLevel !== NotificationLevel.urgent) {
                      setEnforced(false)
                    } else if (!Number.isInteger(parsedMinReadSeconds) || parsedMinReadSeconds === 0) {
                      setMinReadSecondsInput(String(Math.min(DEFAULT_URGENT_MIN_READ_SECONDS, maxMinReadSeconds)))
                    }
                    setIsDirty(true)
                  }}
                  options={ANNOUNCEMENT_LEVEL_OPTIONS.map((opt) => ({
                    value: opt.value,
                    label: `${opt.label} — ${opt.hint}`,
                  }))}
                />
              </div>

              {level === NotificationLevel.urgent && !hasUrgentPerm ? (
                <Alert status="warning">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>当前账号缺少紧急发布权限</Alert.Title>
                    <Alert.Description>您可以保存草稿，但发布紧急公告需要管理员授予紧急发布权限。</Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : null}

              {level === NotificationLevel.urgent ? (
                <>
                  <Can permission={perms.publishForced} sessionManager={sessionManager}>
                    <div
                      data-testid="announcement-enforced-toggle-wrapper"
                      className="rounded-md border border-danger-border bg-danger-soft p-3"
                    >
                      <Switch
                        size="sm"
                        aria-label="开启强制模式"
                        isSelected={enforced}
                        isDisabled={!canEditForm}
                        onChange={(selected) => {
                          setEnforced(selected)
                          setIsDirty(true)
                        }}
                      >
                        <Switch.Content className="inline-flex items-center gap-2">
                          <Switch.Control>
                            <Switch.Thumb />
                          </Switch.Control>
                          <span className="text-xs font-semibold text-foreground">开启强制模式</span>
                        </Switch.Content>
                      </Switch>
                      <p className="mt-1.5 text-[11px] leading-5 text-muted">
                        开启后，生效期间收件人必须阅读并确认后才能访问其他业务功能；所有业务接口将返回强制确认拦截。
                      </p>
                    </div>
                  </Can>

                  <div className="flex flex-col gap-1.5 font-medium text-foreground">
                    <label htmlFor="announcement-min-read-seconds">最短阅读时间</label>
                    <InputGroup
                      fullWidth
                      isDisabled={!canEditForm}
                      isInvalid={
                        !Number.isInteger(parsedMinReadSeconds) ||
                        parsedMinReadSeconds < 0 ||
                        parsedMinReadSeconds > maxMinReadSeconds
                      }
                    >
                      <InputGroup.Input
                        id="announcement-min-read-seconds"
                        aria-label="最短阅读时间"
                        type="text"
                        inputMode="numeric"
                        autoComplete="off"
                        disabled={!canEditForm}
                        value={minReadSecondsInput}
                        className="min-w-0 flex-1 tabular-nums"
                        onChange={(event) => {
                          setMinReadSecondsInput(event.target.value)
                          setIsDirty(true)
                        }}
                      />
                      <InputGroup.Suffix className="shrink-0 bg-surface-secondary px-2.5 text-xs whitespace-nowrap text-muted select-none">
                        秒
                      </InputGroup.Suffix>
                    </InputGroup>
                    <span className="font-normal text-muted tabular-nums">
                      默认 {DEFAULT_URGENT_MIN_READ_SECONDS} 秒，允许范围 0–{formatNumber(maxMinReadSeconds)}{' '}
                      秒（受当前配置上限约束）。
                    </span>
                  </div>
                </>
              ) : null}

              <div className="flex flex-col gap-1.5 font-medium text-foreground">
                <label htmlFor="announcement-scheduled-at">定时发布时间（选填）</label>
                <ProDateTimePicker
                  id="announcement-scheduled-at"
                  aria-label="定时发布时间"
                  disabled={!canEditForm}
                  value={scheduledAtLocal}
                  isInvalid={Boolean(scheduledAtError)}
                  error={scheduledAtError}
                  onChange={(nextValue) => {
                    setScheduledAtLocal(nextValue)
                    setScheduledAtIncomplete(false)
                    setScheduledAtError(null)
                    setFeedback((prev) => (prev?.message === INCOMPLETE_DATETIME_ERROR ? null : prev))
                    setIsDirty(true)
                  }}
                  onIncompleteChange={(incomplete) => {
                    setScheduledAtIncomplete(incomplete)
                    if (!incomplete) {
                      setScheduledAtError(null)
                      setFeedback((prev) => (prev?.message === INCOMPLETE_DATETIME_ERROR ? null : prev))
                    }
                  }}
                />
                <span className="font-normal text-muted">留空表示提交后立即生效。</span>
              </div>

              <div className="flex flex-col gap-1.5 font-medium text-foreground">
                <label htmlFor="announcement-expires-at">
                  到期时间{level === NotificationLevel.banner ? <span className="text-danger"> *</span> : '（选填）'}
                </label>
                <ProDateTimePicker
                  id="announcement-expires-at"
                  aria-label="到期时间"
                  required={level === NotificationLevel.banner}
                  clearable={level !== NotificationLevel.banner}
                  disabled={!canEditForm}
                  value={expiresAtLocal}
                  isInvalid={Boolean(expiresAtError)}
                  error={expiresAtError}
                  onChange={(nextValue) => {
                    setExpiresAtLocal(nextValue)
                    setExpiresAtIncomplete(false)
                    setExpiresAtError(null)
                    setFeedback((prev) => (prev?.message === INCOMPLETE_DATETIME_ERROR ? null : prev))
                    setIsDirty(true)
                  }}
                  onIncompleteChange={(incomplete) => {
                    setExpiresAtIncomplete(incomplete)
                    if (!incomplete) {
                      setExpiresAtError(null)
                      setFeedback((prev) => (prev?.message === INCOMPLETE_DATETIME_ERROR ? null : prev))
                    }
                  }}
                />
                <span className="font-normal text-muted">
                  {level === NotificationLevel.banner
                    ? '横幅公告必须设置到期时间，到期后顶部横幅自动隐藏。'
                    : '到期后公告将不再拦截收件人或自动弹出提醒。'}
                </span>
              </div>

              <Switch
                size="sm"
                aria-label="置顶公告"
                isSelected={pinned}
                isDisabled={!canEditForm}
                onChange={(selected) => {
                  setPinned(selected)
                  setIsDirty(true)
                }}
              >
                <Switch.Content className="inline-flex items-center gap-2">
                  <Switch.Control>
                    <Switch.Thumb />
                  </Switch.Control>
                  <span className="text-xs font-medium text-foreground">在消息中心公告列表中置顶显示</span>
                </Switch.Content>
              </Switch>
            </Card.Content>
          </Card>

          <TargetSelectorCard
            workspace={workspace}
            tenantTargets={tenantTargets}
            platformTargets={platformTargets}
            onTenantTargetsChange={(next) => {
              setTenantTargets(next)
              setIsDirty(true)
            }}
            onPlatformTargetsChange={(next) => {
              setPlatformTargets(next)
              setIsDirty(true)
            }}
            isReadOnly={!canEditForm}
            sessionManager={sessionManager}
          />

          {workspace === 'tenant' && savedAnnouncementId && initialDetail?.can_manage_collaborators ? (
            <CollaboratorsCard
              announcementId={savedAnnouncementId}
              initialCollaborators={initialDetail.collaborators ?? []}
              sessionManager={sessionManager}
            />
          ) : null}
        </div>
      </div>

      {/* 发布确认框 */}
      <Modal.Backdrop
        isOpen={publishConfirmOpen}
        isDismissable={!publishMutation.isPending}
        isKeyboardDismissDisabled={publishMutation.isPending}
        onOpenChange={(open) => {
          if (!open && !publishMutation.isPending) {
            setPublishConfirmOpen(false)
          }
        }}
      >
        <Modal.Container placement="center">
          <Modal.Dialog className="w-full max-w-[600px] rounded-lg">
            <Modal.Header className="flex flex-row items-center gap-2 border-b border-separator pb-3">
              <span
                aria-hidden="true"
                className="flex size-8 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
              >
                <Send className="size-4" />
              </span>
              <Modal.Heading className="text-base font-semibold text-foreground">
                {isRevision ? '确认发布修订版' : '确认发布公告'}
              </Modal.Heading>
            </Modal.Header>

            <Modal.Body className="flex flex-col gap-3 py-4 text-sm">
              <div className="rounded-md border border-separator bg-surface-secondary p-3">
                <div className="flex items-center justify-between">
                  <span className="text-xs text-muted">预计收件人数</span>
                  <span
                    data-testid="publish-estimated-count"
                    className="text-base font-semibold text-foreground tabular-nums"
                  >
                    {estimatedCount !== null ? `${formatNumber(estimatedCount)} 人` : '计算中…'}
                  </span>
                </div>
                <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-muted">
                  <span>级别：{NOTIFICATION_LEVEL_META[level].label}</span>
                  <span>·</span>
                  <span>
                    {scheduledAtLocal.trim() ? `定时发布（${scheduledAtLocal.replace('T', ' ')}）` : '立即生效'}
                  </span>
                  {level === NotificationLevel.urgent ? (
                    <>
                      <span>·</span>
                      <span className="tabular-nums">
                        最短阅读 {formatNumber(Number.isInteger(parsedMinReadSeconds) ? parsedMinReadSeconds : 0)} 秒
                      </span>
                    </>
                  ) : null}
                </div>
              </div>

              {isRevision ? (
                <Alert status="warning">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>发布修订版提示</Alert.Title>
                    <Alert.Description>
                      发布修订版后将按最新目标重新生成收件快照，全部收件人需重新确认；旧版本将被标记为已替代，历史阅读与确认记录保留。
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : null}

              {level === NotificationLevel.urgent ? (
                <Alert status={enforced ? 'danger' : 'warning'}>
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title className="flex items-center gap-1.5">
                      {enforced ? (
                        <>
                          <ShieldAlert className="size-4" aria-hidden="true" />
                          已开启紧急强制模式
                        </>
                      ) : (
                        <>
                          <AlertTriangle className="size-4" aria-hidden="true" />
                          紧急级别全屏遮罩提醒
                        </>
                      )}
                    </Alert.Title>
                    <Alert.Description>
                      {enforced
                        ? '生效后在线收件人将立即弹出全屏遮罩，并在完成倒计时确认前无法访问系统其他业务功能，请再次确认范围与正文内容无误。'
                        : '生效后在线收件人将弹出全屏遮罩，需在倒计时结束后点击“我已阅读”才能关闭。'}
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : null}

              {publishError !== null ? (
                <Alert status="danger" role="alert">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>{publishError}</Alert.Title>
                  </Alert.Content>
                </Alert>
              ) : null}
            </Modal.Body>

            <Modal.Footer className="border-t border-separator pt-3">
              <Button
                variant="outline"
                isDisabled={publishMutation.isPending}
                onPress={() => {
                  setPublishConfirmOpen(false)
                }}
              >
                取消
              </Button>
              <Button
                variant={enforced ? 'danger' : 'primary'}
                isPending={publishMutation.isPending}
                onPress={() => {
                  void handleConfirmPublish()
                }}
              >
                {isRevision ? '确认发布修订版' : '确认发布'}
              </Button>
            </Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>

      <RevokeAnnouncementModal
        key={revokeModalOpen ? `revoke-editor:${savedAnnouncementId ?? ''}` : 'revoke-editor-closed'}
        workspace={workspace}
        announcementId={savedAnnouncementId}
        announcementTitle={title}
        isOpen={revokeModalOpen}
        onClose={() => {
          setRevokeModalOpen(false)
        }}
        onRevoked={(message) => {
          setRevokeModalOpen(false)
          setAnnouncementStatus(AnnouncementStatus.revoked)
          setFeedback({ status: 'success', message })
        }}
      />
    </div>
  )
}

export function AnnouncementEditorPage({
  workspace,
  mode,
  announcementId,
  sessionManager = defaultSessionManager,
}: AnnouncementEditorPageProps) {
  const router = useRouter()
  const [reloadSeed, setReloadSeed] = useState(0)

  const detailQuery = useAnnouncementDetailQuery(
    workspace,
    mode === 'edit' ? (announcementId ?? null) : null,
    sessionManager,
    { enabled: mode === 'edit' && Boolean(announcementId) },
  )

  const handleReloadLatest = useCallback(async () => {
    if (mode === 'edit') {
      await detailQuery.refetch()
      setReloadSeed((prev) => prev + 1)
    }
  }, [detailQuery, mode])

  if (mode === 'edit') {
    if (detailQuery.isPending) {
      return (
        <Card className="flex items-center justify-center gap-2 rounded-lg border border-separator bg-surface py-12">
          <Spinner size="sm" />
          <span className="text-sm text-muted">正在加载公告详情…</span>
        </Card>
      )
    }

    const detail = detailQuery.data?.status === 200 ? detailQuery.data.data : null
    if (detailQuery.isError || detail === null) {
      return (
        <Card className="rounded-lg border border-separator bg-surface p-6">
          <Alert status="danger" role="alert">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>无法加载公告详情</Alert.Title>
              <Alert.Description>该公告可能不存在或您没有访问权限。</Alert.Description>
            </Alert.Content>
          </Alert>
          <div className="mt-3">
            <Button
              size="sm"
              variant="outline"
              onPress={() => {
                void router.navigate({ href: getAnnouncementsBasePath(workspace) })
              }}
            >
              返回公告列表
            </Button>
          </div>
        </Card>
      )
    }

    return (
      <AnnouncementEditorForm
        key={`${detail.id}:${String(reloadSeed)}`}
        workspace={workspace}
        mode="edit"
        initialDetail={detail}
        sessionManager={sessionManager}
        onReloadLatest={handleReloadLatest}
      />
    )
  }

  return (
    <AnnouncementEditorForm
      key={`new:${workspace}`}
      workspace={workspace}
      mode="new"
      initialDetail={null}
      sessionManager={sessionManager}
      onReloadLatest={handleReloadLatest}
    />
  )
}
