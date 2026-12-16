/**
 * 外部只读分享链接与受控 iframe 嵌入管理弹窗（P4-05 / #365）。
 *
 * 对接 getAnalysisQuotas / listAnalysisShareLinks / createAnalysisShareLink / revokeAnalysisShareLink / listAnalysisShareLinkAccessLogs：
 * - 强制读取租户 external_sharing_enabled 与 external_embed_enabled；默认关闭时顶部警示并禁用创建表单；
 * - 支持设置标题、有效期快捷天数（1/7/30 天）、最大访问次数、受控 iframe 嵌入开关及 HTTPS frame_ancestors 白名单；
 * - 创建成功后顶部高亮一次性令牌卡片展示完整外链与可选 iframe 代码片段，支持一键复制并醒目提示令牌仅展示这一次；
 * - 列表展示外链状态、令牌前缀、访问计数、到期时间，支持即时撤销与访问台账查看（严禁渲染明文令牌或 IP）。
 */

import { Alert, Button, Chip, Input, Modal, Spinner, Switch, TextArea } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import {
  Ban,
  Check,
  CheckCircle2,
  Code2,
  Copy,
  ExternalLink,
  History,
  Link2,
  RefreshCw,
  ShieldAlert,
} from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  AnalysisShareAccessOutcome,
  AnalysisShareTargetKind,
  ErrorCode,
  ShareLinkItemStatus,
  type CreateShareLinkResponse,
  type ShareLinkAccessLogItem,
  type ShareLinkItem,
} from '@/api/generated/model'
import {
  getGetAnalysisQuotasQueryKey,
  getListAnalysisShareLinkAccessLogsQueryKey,
  getListAnalysisShareLinksQueryKey,
  useCreateAnalysisShareLink,
  useGetAnalysisQuotas,
  useListAnalysisShareLinkAccessLogs,
  useListAnalysisShareLinks,
  useRevokeAnalysisShareLink,
} from '@/api/generated/react-query/analysis/analysis'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionStore } from '@/stores/session-store'

export interface ExternalShareModalProps {
  isOpen: boolean
  targetKind: AnalysisShareTargetKind
  targetId: string
  targetTitle: string
  targetVersion?: number | null
  onClose: () => void
}

const TTL_PRESET_DAYS = [1, 7, 30] as const

const TARGET_KIND_LABELS: Readonly<Record<AnalysisShareTargetKind, string>> = {
  [AnalysisShareTargetKind.report_snapshot]: '静态报告快照',
  [AnalysisShareTargetKind.dashboard]: '只读仪表盘',
}

const SHARE_STATUS_META: Readonly<
  Record<ShareLinkItemStatus, { label: string; color: 'success' | 'danger' | 'warning' | 'default' }>
> = {
  [ShareLinkItemStatus.active]: { label: '有效', color: 'success' },
  [ShareLinkItemStatus.revoked]: { label: '已撤销', color: 'danger' },
  [ShareLinkItemStatus.expired]: { label: '已过期', color: 'warning' },
  [ShareLinkItemStatus.exhausted]: { label: '已耗尽', color: 'default' },
}

const DENIED_REASON_LABELS: Readonly<Record<string, string>> = {
  invalid_token: '令牌无效',
  sharing_disabled: '租户已关闭外部分享',
  sharing_config_unavailable: '租户分享策略不可用',
  embed_disabled: '租户已关闭受控嵌入',
  link_embed_not_allowed: '该链接未开启受控嵌入',
  link_revoked: '链接已撤销',
  link_expired: '链接已过期',
  max_views_exhausted: '已达最大访问次数',
  referer_not_allowed: '嵌入来源不在 HTTPS 白名单内',
  rate_limited: '触发访问频率限流',
  creator_revoked: '创建人权限已失效',
  target_unavailable: '目标成果已不可用',
}

function formatDeniedReason(reason: string | null | undefined): string {
  if (!reason) {
    return EMPTY_DISPLAY
  }
  return DENIED_REASON_LABELS[reason] ?? reason
}

function escapeHtmlAttr(value: string): string {
  return value.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

function buildPublicShareUrl(created: CreateShareLinkResponse, sessionTenantCode: string | null): string {
  const origin = window.location.origin
  if (created.public_path.startsWith('/share/')) {
    return `${origin}${created.public_path}`
  }
  const tenantSegment = sessionTenantCode?.trim() || 'tenant'
  return `${origin}/share/${encodeURIComponent(tenantSegment)}/${encodeURIComponent(created.share_token)}`
}

function parseFrameAncestorsInput(raw: string): { ok: true; origins: string[] } | { ok: false; error: string } {
  const lines = raw
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean)

  if (lines.length === 0) {
    return { ok: false, error: '开启受控 iframe 嵌入时，请至少填写 1 条 HTTPS 来源域名（每行一个）。' }
  }
  if (lines.length > 10) {
    return { ok: false, error: '受控 iframe 嵌入来源白名单最多允许配置 10 条 HTTPS 来源。' }
  }

  const normalized: string[] = []
  for (const line of lines) {
    let parsed: URL
    try {
      parsed = new URL(line)
    } catch {
      return {
        ok: false,
        error: `来源地址格式无效：${line}，请使用完整的 https:// 域名（如 https://portal.example.com）。`,
      }
    }
    if (parsed.protocol !== 'https:' || !parsed.hostname) {
      return { ok: false, error: `受控嵌入白名单仅允许 HTTPS 协议来源：${line}` }
    }
    if (!normalized.includes(parsed.origin)) {
      normalized.push(parsed.origin)
    }
  }
  return { ok: true, origins: normalized }
}

function resolveShareError(error: unknown, context: 'create' | 'revoke' | 'list' | 'logs'): string | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.PERMISSION_DENIED:
        return context === 'create'
          ? '当前租户未开启外部只读分享/嵌入策略，或当前账号缺少创建外链权限。'
          : '当前账号缺少管理该外部分享链接或查看台账的权限。'
      case ErrorCode.PLAN_LIMIT_EXCEEDED:
        return '当前租户有效外部分享链接数量已达到套餐上限，请先撤销闲置链接或联系管理员调整套餐。'
      case ErrorCode.VALIDATION_FAILED:
        return '外链配置未通过校验（请检查有效期上限、最大访问次数与 HTTPS 来源白名单），请修改后重试。'
      case ErrorCode.NOT_FOUND:
        return context === 'create'
          ? '目标成果不存在或尚未发布静态报告快照版本，无法创建外链。'
          : '目标分享链接不存在或已不可访问。'
      case ErrorCode.RATE_LIMITED:
        return '外链操作过于频繁，请稍后再试。'
      default:
        return context === 'create'
          ? '创建外部只读分享链接失败，请稍后重试。'
          : context === 'revoke'
            ? '撤销分享链接失败，请稍后重试。'
            : '加载分享链接数据失败，请稍后重试。'
    }
  }
  return '网络异常，未能完成外链操作，请重试。'
}

export function ExternalShareModal(props: ExternalShareModalProps) {
  if (!props.isOpen) {
    return null
  }
  return <ExternalShareModalContent key={`${props.targetKind}:${props.targetId}`} {...props} />
}

function ExternalShareModalContent({
  targetKind,
  targetId,
  targetTitle,
  targetVersion,
  onClose,
}: ExternalShareModalProps) {
  const queryClient = useQueryClient()
  const sessionTenantCode = useStore(sessionStore, (state) => state.session?.tenant?.code ?? null)

  const [linkTitle, setLinkTitle] = useState('')
  const [ttlDays, setTtlDays] = useState<number>(7)
  const [maxViews, setMaxViews] = useState<number | null>(null)
  const [allowEmbed, setAllowEmbed] = useState(false)
  const [frameAncestorsText, setFrameAncestorsText] = useState('')
  const [formValidationError, setFormValidationError] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const [actionSuccess, setActionSuccess] = useState<string | null>(null)
  const [createdShare, setCreatedShare] = useState<CreateShareLinkResponse | null>(null)
  const [copiedTarget, setCopiedTarget] = useState<'url' | 'iframe' | null>(null)
  const [revokingId, setRevokingId] = useState<string | null>(null)
  const [selectedLogLinkId, setSelectedLogLinkId] = useState<string | null>(null)

  const listParams = { target_kind: targetKind, target_id: targetId, include_revoked: true }

  const quotasQuery = useGetAnalysisQuotas({
    query: {
      enabled: true,
    },
  })

  const linksQuery = useListAnalysisShareLinks(listParams, {
    query: {
      enabled: Boolean(targetId),
    },
  })

  const accessLogsQuery = useListAnalysisShareLinkAccessLogs(selectedLogLinkId ?? '', {
    query: {
      enabled: Boolean(selectedLogLinkId),
    },
  })

  const createMutation = useCreateAnalysisShareLink()
  const revokeMutation = useRevokeAnalysisShareLink()

  const quotasData = quotasQuery.data?.status === 200 ? quotasQuery.data.data : null
  const linksData = linksQuery.data?.status === 200 ? linksQuery.data.data : null

  const externalSharingEnabled = quotasData?.external_sharing_enabled ?? false
  const externalEmbedEnabled = quotasData?.external_embed_enabled ?? false
  const sharingExplicitlyDisabled = quotasData !== null && !quotasData.external_sharing_enabled
  const maxTtlDays = linksData?.max_ttl_days ?? 30
  const shareLinks: ShareLinkItem[] = linksData?.items ?? []
  const accessLogs: ShareLinkAccessLogItem[] =
    accessLogsQuery.data?.status === 200 ? accessLogsQuery.data.data.items : []

  const effectiveAllowEmbed = externalSharingEnabled && externalEmbedEnabled && allowEmbed
  const busy = createMutation.isPending || revokeMutation.isPending
  const formDisabled = !externalSharingEnabled || quotasQuery.isLoading || busy

  const createdShareUrl = useMemo(() => {
    if (!createdShare) {
      return null
    }
    return buildPublicShareUrl(createdShare, sessionTenantCode)
  }, [createdShare, sessionTenantCode])

  const createdIframeSnippet = useMemo(() => {
    if (!createdShare || !createdShare.item.allow_embed || !createdShareUrl) {
      return null
    }
    const embedUrl = `${createdShareUrl}?embed=true`
    return `<iframe src="${escapeHtmlAttr(embedUrl)}" title="${escapeHtmlAttr(createdShare.item.title)}" width="100%" height="640" style="border:0" referrerpolicy="no-referrer"></iframe>`
  }, [createdShare, createdShareUrl])

  const refreshAll = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: getListAnalysisShareLinksQueryKey(listParams) }),
      queryClient.invalidateQueries({ queryKey: getGetAnalysisQuotasQueryKey() }),
      ...(selectedLogLinkId
        ? [queryClient.invalidateQueries({ queryKey: getListAnalysisShareLinkAccessLogsQueryKey(selectedLogLinkId) })]
        : []),
    ])
  }

  const handleCopyText = async (text: string, target: 'url' | 'iframe') => {
    try {
      await navigator.clipboard.writeText(text)
      setCopiedTarget(target)
      window.setTimeout(() => {
        setCopiedTarget((current) => (current === target ? null : current))
      }, 2000)
    } catch {
      setActionError('浏览器剪贴板写入受限，请手动全选并复制上方链接。')
    }
  }

  const handleCreateShareLink = async () => {
    if (formDisabled) {
      return
    }
    setFormValidationError(null)
    setActionError(null)
    setActionSuccess(null)

    if (maxViews !== null && (!Number.isInteger(maxViews) || maxViews < 1)) {
      setFormValidationError('最大访问次数必须为正整数，或留空表示不限次数。')
      return
    }

    let frameAncestors: string[] | undefined
    if (effectiveAllowEmbed) {
      const parsed = parseFrameAncestorsInput(frameAncestorsText)
      if (!parsed.ok) {
        setFormValidationError(parsed.error)
        return
      }
      frameAncestors = parsed.origins
    }

    const effectiveDays = Math.min(ttlDays, Math.max(1, maxTtlDays))
    const expiresAtIso = new Date(Date.now() + effectiveDays * 86_400_000).toISOString()

    try {
      const response = await createMutation.mutateAsync({
        data: {
          target_kind: targetKind,
          target_id: targetId,
          ...(targetVersion != null ? { target_version: targetVersion } : {}),
          ...(linkTitle.trim() ? { title: linkTitle.trim() } : {}),
          expires_at: expiresAtIso,
          ...(maxViews !== null ? { max_views: maxViews } : {}),
          allow_embed: effectiveAllowEmbed,
          ...(frameAncestors ? { frame_ancestors: frameAncestors } : {}),
        },
      })
      if (response.status !== 200) {
        setActionError('创建外部只读分享链接失败，请稍后重试。')
        return
      }
      setCreatedShare(response.data)
      setLinkTitle('')
      setMaxViews(null)
      setAllowEmbed(false)
      setFrameAncestorsText('')
      setCopiedTarget(null)
      await refreshAll()
    } catch (error: unknown) {
      const msg = resolveShareError(error, 'create')
      if (msg) {
        setActionError(msg)
      }
    }
  }

  const handleRevokeShareLink = async (link: ShareLinkItem) => {
    if (busy || !link.is_active) {
      return
    }
    setActionError(null)
    setActionSuccess(null)
    setRevokingId(link.id)
    try {
      const response = await revokeMutation.mutateAsync({
        shareLinkId: link.id,
        data: { reason: '手动即时撤销外链' },
      })
      if (response.status !== 200) {
        setActionError('撤销分享链接失败，请稍后重试。')
        return
      }
      setActionSuccess(`已即时撤销外链（前缀 ${link.token_prefix}），原令牌立即失效。`)
      await refreshAll()
    } catch (error: unknown) {
      const msg = resolveShareError(error, 'revoke')
      if (msg) {
        setActionError(msg)
      }
    } finally {
      setRevokingId(null)
    }
  }

  const listErrorMessage = linksQuery.error ? resolveShareError(linksQuery.error, 'list') : null
  const logsErrorMessage = accessLogsQuery.error ? resolveShareError(accessLogsQuery.error, 'logs') : null

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !busy) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog
          // React Flow 约定类名，避免底层画布拦截弹窗内的键盘输入
          // eslint-disable-next-line better-tailwindcss/no-unknown-classes
          className="nokey flex max-h-[min(85dvh,840px)] w-full max-w-[880px] flex-col overflow-hidden rounded-lg"
        >
          <Modal.CloseTrigger isDisabled={busy} />
          <Modal.Header className="shrink-0">
            <div className="flex items-center justify-between gap-2 pe-6">
              <div className="flex min-w-0 items-center gap-2.5">
                <Link2 className="size-5 shrink-0 text-accent" aria-hidden="true" />
                <div className="min-w-0">
                  <Modal.Heading className="truncate">外部只读分享 · {targetTitle}</Modal.Heading>
                  <p className="mt-0.5 text-xs text-muted">
                    仅允许分享{TARGET_KIND_LABELS[targetKind]}
                    的限时只读视图，所有外链均带过期时间与访问审计台账，支持随时一键撤销。
                  </p>
                </div>
              </div>
              <Button
                size="sm"
                variant="ghost"
                isDisabled={linksQuery.isFetching || quotasQuery.isFetching || busy}
                aria-label="刷新外链清单"
                onPress={() => {
                  void refreshAll()
                }}
              >
                <RefreshCw className="size-3.5" aria-hidden="true" />
                刷新
              </Button>
            </div>
          </Modal.Header>

          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-sm">
            <div className="grid min-w-0 gap-4">
              {/* 默认关闭警示横幅 */}
              {sharingExplicitlyDisabled ? (
                <Alert status="warning" data-testid="external-sharing-disabled-banner">
                  <Alert.Indicator>
                    <ShieldAlert className="size-4" aria-hidden="true" />
                  </Alert.Indicator>
                  <Alert.Content>
                    <Alert.Title>外部只读分享默认关闭</Alert.Title>
                    <Alert.Description>
                      当前租户未开启外部只读分享策略，暂不可创建新的公开访问链接或嵌入凭证。如需启用，请联系租户管理员在「系统设置」中显式开启。
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : null}

              {/* 创建成功后的一次性明文令牌高亮卡片 */}
              {createdShare && createdShareUrl ? (
                <section
                  aria-label="新创建的外部只读链接"
                  data-testid="share-link-once-card"
                  className="grid gap-3 rounded-lg border border-accent-border bg-accent-soft p-4 text-xs"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <CheckCircle2 className="size-4 shrink-0 text-accent-soft-foreground" aria-hidden="true" />
                      <h3 className="font-semibold text-foreground">外部只读分享链接已生成</h3>
                    </div>
                    <Chip size="sm" variant="soft" color="warning">
                      令牌仅展示这一次，关闭后无法再次查看明文
                    </Chip>
                  </div>

                  <p className="font-medium text-warning-soft-foreground">
                    请立即复制保存完整访问地址。出于安全规范，系统仅存储令牌哈希，令牌仅展示这一次，关闭后无法再次查看明文。
                  </p>

                  <div className="grid gap-1.5">
                    <span className="font-medium text-foreground">完整只读访问链接</span>
                    <div className="flex flex-wrap items-center gap-2 rounded-md border border-separator bg-surface px-3 py-2">
                      <code
                        data-testid="share-link-full-url"
                        className="min-w-0 flex-1 font-mono text-xs break-all text-foreground"
                      >
                        {createdShareUrl}
                      </code>
                      <Button
                        size="sm"
                        variant="primary"
                        data-testid="copy-share-link-btn"
                        onPress={() => {
                          void handleCopyText(createdShareUrl, 'url')
                        }}
                      >
                        {copiedTarget === 'url' ? (
                          <Check className="size-3.5" aria-hidden="true" />
                        ) : (
                          <Copy className="size-3.5" aria-hidden="true" />
                        )}
                        {copiedTarget === 'url' ? '已复制' : '复制链接'}
                      </Button>
                    </div>
                  </div>

                  {createdIframeSnippet ? (
                    <div className="grid gap-1.5">
                      <div className="flex items-center justify-between gap-2">
                        <span className="inline-flex items-center gap-1 font-medium text-foreground">
                          <Code2 className="size-3.5 text-accent" aria-hidden="true" />
                          <span>受控 iframe 嵌入代码</span>
                        </span>
                        <Button
                          size="sm"
                          variant="outline"
                          data-testid="copy-share-iframe-btn"
                          onPress={() => {
                            void handleCopyText(createdIframeSnippet, 'iframe')
                          }}
                        >
                          {copiedTarget === 'iframe' ? (
                            <Check className="size-3.5" aria-hidden="true" />
                          ) : (
                            <Copy className="size-3.5" aria-hidden="true" />
                          )}
                          {copiedTarget === 'iframe' ? '已复制代码' : '复制嵌入代码'}
                        </Button>
                      </div>
                      <pre
                        data-testid="share-link-iframe-snippet"
                        className="overflow-auto rounded-md border border-separator bg-surface p-2.5 font-mono text-[11px] break-all whitespace-pre-wrap text-foreground"
                      >
                        {createdIframeSnippet}
                      </pre>
                    </div>
                  ) : null}
                </section>
              ) : null}

              {/* 错误与操作反馈 */}
              {actionError || listErrorMessage || formValidationError ? (
                <Alert status="danger" role="alert" data-testid="external-share-error">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>操作未完成</Alert.Title>
                    <Alert.Description>{formValidationError ?? actionError ?? listErrorMessage}</Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : null}

              {actionSuccess ? (
                <Alert status="success" data-testid="external-share-success">
                  <Alert.Indicator>
                    <CheckCircle2 className="size-4" aria-hidden="true" />
                  </Alert.Indicator>
                  <Alert.Content>
                    <Alert.Title>{actionSuccess}</Alert.Title>
                  </Alert.Content>
                </Alert>
              ) : null}

              {/* 创建新外链表单 */}
              <section
                aria-label="创建外部只读分享链接"
                data-testid="external-share-create-form"
                className="grid gap-3 rounded-lg border border-separator bg-surface-secondary p-3.5 text-xs"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="font-semibold text-foreground">新建外部只读链接</h3>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Chip size="sm" variant="soft" color="accent">
                      {TARGET_KIND_LABELS[targetKind]}
                    </Chip>
                    {targetVersion != null ? (
                      <Chip size="sm" variant="soft" className="tabular-nums">
                        绑定版本 v{formatNumber(targetVersion)}
                      </Chip>
                    ) : null}
                  </div>
                </div>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <label className="grid gap-1">
                    <span className="font-medium text-foreground">链接标题（可选）</span>
                    <Input
                      aria-label="链接标题"
                      fullWidth
                      maxLength={120}
                      disabled={formDisabled}
                      placeholder={targetTitle}
                      value={linkTitle}
                      data-testid="share-title-input"
                      onChange={(e) => {
                        setLinkTitle(e.target.value)
                      }}
                    />
                  </label>

                  <ProNumberInput
                    label="最大访问次数（可选）"
                    aria-label="最大访问次数"
                    min={1}
                    max={100_000}
                    step={1}
                    placeholder="留空表示不限次数"
                    value={maxViews}
                    disabled={formDisabled}
                    data-testid="share-max-views-input"
                    onChange={(next) => {
                      setMaxViews(next === null ? null : Math.max(1, Math.floor(next)))
                    }}
                  />
                </div>

                {/* 有效期天数快捷选择 */}
                <div className="grid gap-1.5">
                  <span className="font-medium text-foreground">有效期天数</span>
                  <div className="flex flex-wrap items-center gap-2" role="group" aria-label="有效期快捷选择">
                    {TTL_PRESET_DAYS.map((days) => {
                      const exceedsLimit = days > maxTtlDays
                      const selected = ttlDays === days
                      return (
                        <Button
                          key={days}
                          size="sm"
                          variant={selected ? 'primary' : 'outline'}
                          aria-pressed={selected}
                          isDisabled={formDisabled || exceedsLimit}
                          data-testid={`share-ttl-${String(days)}d`}
                          onPress={() => {
                            setTtlDays(days)
                          }}
                        >
                          {formatNumber(days)} 天
                        </Button>
                      )
                    })}
                    <span className="text-[11px] text-muted tabular-nums">
                      租户最长有效期限制：{formatNumber(maxTtlDays)} 天
                    </span>
                  </div>
                </div>

                {/* 受控 iframe 嵌入开关与 HTTPS 来源白名单 */}
                <div className="grid gap-2 rounded-md border border-separator bg-surface p-3">
                  <Switch
                    isSelected={effectiveAllowEmbed}
                    isDisabled={formDisabled || !externalEmbedEnabled}
                    data-testid="share-allow-embed-switch"
                    onChange={(selected) => {
                      setAllowEmbed(selected)
                      if (!selected) {
                        setFormValidationError(null)
                      }
                    }}
                  >
                    <Switch.Content>
                      <Switch.Control>
                        <Switch.Thumb />
                      </Switch.Control>
                      <span className="font-medium text-foreground">启用受控 iframe 嵌入</span>
                    </Switch.Content>
                  </Switch>

                  {!externalEmbedEnabled ? (
                    <p className="text-[11px] text-muted">
                      当前租户未开启受控 iframe 嵌入能力（需租户管理员在系统设置中开启后方可勾选）。
                    </p>
                  ) : effectiveAllowEmbed ? (
                    <label className="grid gap-1 pt-1">
                      <span className="font-medium text-foreground">
                        允许嵌入的 HTTPS 来源白名单（每行一个，如 https://portal.example.com）
                      </span>
                      <TextArea
                        aria-label="HTTPS 来源白名单"
                        rows={3}
                        fullWidth
                        disabled={formDisabled}
                        placeholder={'https://portal.example.com\nhttps://bi.partner.example.com'}
                        value={frameAncestorsText}
                        data-testid="share-frame-ancestors-input"
                        onChange={(e) => {
                          setFrameAncestorsText(e.target.value)
                        }}
                      />
                    </label>
                  ) : null}
                </div>

                <div className="flex items-center justify-end">
                  <Button
                    size="sm"
                    variant="primary"
                    isDisabled={formDisabled}
                    isPending={createMutation.isPending}
                    data-testid="create-share-link-btn"
                    onPress={() => {
                      void handleCreateShareLink()
                    }}
                  >
                    <ExternalLink className="size-3.5" aria-hidden="true" />
                    {createMutation.isPending ? '正在生成外链…' : '创建外部只读链接'}
                  </Button>
                </div>
              </section>

              {/* 现有外链清单与访问台账 */}
              <section aria-label="外部只读链接清单" className="grid gap-2.5">
                <h3 className="text-xs font-semibold text-foreground tabular-nums">
                  已创建外链（共 {formatNumber(shareLinks.length)} 条）
                </h3>

                {linksQuery.isLoading ? (
                  <div className="flex items-center gap-2 rounded-lg border border-separator bg-surface-secondary px-3.5 py-5 text-xs text-muted">
                    <Spinner size="sm" />
                    <span>正在加载外链列表…</span>
                  </div>
                ) : shareLinks.length === 0 ? (
                  <p className="rounded-lg border border-separator bg-surface-secondary px-3.5 py-5 text-xs text-muted">
                    暂无外部分享链接记录。
                  </p>
                ) : (
                  <ul className="grid gap-2.5" data-testid="share-links-list">
                    {shareLinks.map((link) => {
                      const statusMeta = SHARE_STATUS_META[link.status]
                      const isLogsOpen = selectedLogLinkId === link.id
                      const isRevoking = revokeMutation.isPending && revokingId === link.id

                      return (
                        <li
                          key={link.id}
                          data-testid={`share-link-item-${link.id}`}
                          className="grid gap-2.5 rounded-lg border border-separator bg-surface p-3.5 text-xs"
                        >
                          <div className="flex flex-wrap items-start justify-between gap-2">
                            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                              <Chip
                                size="sm"
                                variant="soft"
                                color={statusMeta.color}
                                data-testid={`share-link-status-${link.id}`}
                              >
                                {statusMeta.label}
                              </Chip>
                              <span className="truncate font-semibold text-foreground">{link.title}</span>
                              <Chip size="sm" variant="soft" className="tabular-nums">
                                v{formatNumber(link.target_version)}
                              </Chip>
                              {link.allow_embed ? (
                                <Chip size="sm" variant="soft" color="accent">
                                  受控嵌入
                                </Chip>
                              ) : null}
                            </div>

                            <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                              <Button
                                size="sm"
                                variant={isLogsOpen ? 'secondary' : 'outline'}
                                aria-expanded={isLogsOpen}
                                data-testid={`toggle-access-logs-btn-${link.id}`}
                                onPress={() => {
                                  setSelectedLogLinkId((prev) => (prev === link.id ? null : link.id))
                                }}
                              >
                                <History className="size-3.5" aria-hidden="true" />
                                {isLogsOpen ? '收起台账' : '访问台账'}
                              </Button>

                              {link.is_active ? (
                                <Button
                                  size="sm"
                                  variant="danger-soft"
                                  isDisabled={busy}
                                  isPending={isRevoking}
                                  data-testid={`revoke-share-link-btn-${link.id}`}
                                  onPress={() => {
                                    void handleRevokeShareLink(link)
                                  }}
                                >
                                  <Ban className="size-3.5" aria-hidden="true" />
                                  {isRevoking ? '撤销中…' : '撤销外链'}
                                </Button>
                              ) : null}
                            </div>
                          </div>

                          <dl className="grid grid-cols-1 gap-2 rounded-md bg-surface-secondary px-3 py-2 sm:grid-cols-3">
                            <div>
                              <dt className="text-muted">令牌前缀</dt>
                              <dd className="mt-0.5 font-mono font-medium text-foreground">{link.token_prefix}…</dd>
                            </div>
                            <div>
                              <dt className="text-muted">访问计数</dt>
                              <dd className="mt-0.5 font-medium text-foreground tabular-nums">
                                {formatNumber(link.view_count)} /{' '}
                                {link.max_views != null ? formatNumber(link.max_views) : '不限'}
                              </dd>
                            </div>
                            <div>
                              <dt className="text-muted">到期时间</dt>
                              <dd className="mt-0.5 text-foreground tabular-nums">{formatDateTime(link.expires_at)}</dd>
                            </div>
                          </dl>

                          {link.revoke_reason ? (
                            <p className="text-[11px] text-muted">
                              撤销原因：{link.revoke_reason}
                              {link.revoked_at ? `（${formatDateTime(link.revoked_at)}）` : ''}
                            </p>
                          ) : null}

                          {/* 展开的访问台账面板（严格脱敏：零明文令牌、零 IP） */}
                          {isLogsOpen ? (
                            <div
                              data-testid={`share-access-logs-panel-${link.id}`}
                              className="grid gap-2 rounded-md border border-separator bg-surface-secondary p-3"
                            >
                              <div className="flex items-center justify-between gap-2">
                                <span className="font-semibold text-foreground">
                                  近期访问审计台账（已脱敏，不展示明文令牌与 IP）
                                </span>
                                <span className="text-[11px] text-muted tabular-nums">
                                  共 {formatNumber(accessLogs.length)} 条
                                </span>
                              </div>

                              {accessLogsQuery.isLoading ? (
                                <div className="flex items-center gap-2 py-2 text-muted">
                                  <Spinner size="sm" />
                                  <span>正在加载访问台账…</span>
                                </div>
                              ) : logsErrorMessage ? (
                                <p role="alert" className="text-danger-soft-foreground">
                                  {logsErrorMessage}
                                </p>
                              ) : accessLogs.length === 0 ? (
                                <p className="text-muted">暂无公开访问或拒绝记录。</p>
                              ) : (
                                <ul className="grid gap-1.5" data-testid={`share-access-logs-list-${link.id}`}>
                                  {accessLogs.map((log) => {
                                    const isAllowed = log.outcome === AnalysisShareAccessOutcome.allowed
                                    return (
                                      <li
                                        key={log.id}
                                        className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface px-2.5 py-1.5"
                                      >
                                        <div className="flex flex-wrap items-center gap-1.5">
                                          <Chip size="sm" variant="soft" color={isAllowed ? 'success' : 'danger'}>
                                            {isAllowed ? '允许访问' : '已拒绝'}
                                          </Chip>
                                          <Chip size="sm" variant="soft">
                                            {log.is_embed ? 'iframe 嵌入' : '直链访问'}
                                          </Chip>
                                          {!isAllowed && log.denied_reason ? (
                                            <span className="text-danger-soft-foreground">
                                              拒绝原因：{formatDeniedReason(log.denied_reason)}
                                            </span>
                                          ) : null}
                                        </div>
                                        <span className="text-[11px] text-muted tabular-nums">
                                          {formatDateTime(log.accessed_at)}
                                        </span>
                                      </li>
                                    )
                                  })}
                                </ul>
                              )}
                            </div>
                          ) : null}
                        </li>
                      )
                    })}
                  </ul>
                )}
              </section>
            </div>
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button variant="ghost" isDisabled={busy} onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

export default ExternalShareModal
