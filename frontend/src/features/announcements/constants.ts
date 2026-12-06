import {
  AnnouncementStatus,
  AnnouncementVersionStatus,
  NotificationLevel,
  RecipientReadStatusFilter,
} from '@/api/generated/model'
import type { ProChipColor } from '@/components/common'

export type AnnouncementsWorkspace = 'tenant' | 'platform'

export interface AnnouncementPermissionSet {
  readonly read: string
  readonly edit: string
  readonly publish: string
  readonly publishUrgent: string
  readonly publishForced: string
  readonly revoke: string
  readonly export: string
  readonly manage: string | null
}

export const ANNOUNCEMENT_PERMISSIONS: Readonly<Record<AnnouncementsWorkspace, AnnouncementPermissionSet>> = {
  tenant: {
    read: 'announcement:item:read',
    edit: 'announcement:draft:edit',
    publish: 'announcement:item:publish',
    publishUrgent: 'announcement:item:publish_urgent',
    publishForced: 'announcement:item:publish_forced',
    revoke: 'announcement:item:revoke',
    export: 'announcement:item:export',
    manage: 'announcement:item:manage',
  },
  platform: {
    read: 'platform:announcement:read',
    edit: 'platform:announcement:edit',
    publish: 'platform:announcement:publish',
    publishUrgent: 'platform:announcement:publish_urgent',
    publishForced: 'platform:announcement:publish_forced',
    revoke: 'platform:announcement:revoke',
    export: 'platform:announcement:export',
    manage: null,
  },
}

export const ANNOUNCEMENT_STATUS_META: Readonly<
  Record<AnnouncementStatus, { readonly label: string; readonly tone: ProChipColor }>
> = {
  [AnnouncementStatus.draft]: { label: '草稿', tone: 'default' },
  [AnnouncementStatus.published]: { label: '已发布', tone: 'success' },
  [AnnouncementStatus.revoked]: { label: '已撤回', tone: 'danger' },
}

export const ANNOUNCEMENT_VERSION_STATUS_META: Readonly<
  Record<AnnouncementVersionStatus, { readonly label: string; readonly tone: ProChipColor }>
> = {
  [AnnouncementVersionStatus.scheduled]: { label: '定时待发', tone: 'accent' },
  [AnnouncementVersionStatus.publishing]: { label: '发布中', tone: 'warning' },
  [AnnouncementVersionStatus.active]: { label: '生效中', tone: 'success' },
  [AnnouncementVersionStatus.superseded]: { label: '已被替代', tone: 'default' },
  [AnnouncementVersionStatus.revoked]: { label: '已撤回', tone: 'danger' },
}

export const ANNOUNCEMENT_LEVEL_OPTIONS: ReadonlyArray<{
  readonly value: NotificationLevel
  readonly label: string
  readonly hint: string
}> = [
  { value: NotificationLevel.urgent, label: '紧急', hint: '全屏遮罩 + 倒计时确认，可选强制门禁' },
  { value: NotificationLevel.important, label: '重要', hint: '居中弹窗提醒，可手动关闭' },
  { value: NotificationLevel.banner, label: '横幅', hint: '顶部通栏提示条，必须设置到期时间' },
  { value: NotificationLevel.normal, label: '普通', hint: '右上角通知卡片并进入消息中心' },
  { value: NotificationLevel.silent, label: '静默', hint: '仅更新未读数并进入消息中心' },
]

export const RECIPIENT_STATUS_OPTIONS: ReadonlyArray<{
  readonly value: RecipientReadStatusFilter
  readonly label: string
}> = [
  { value: RecipientReadStatusFilter.all, label: '全部状态' },
  { value: RecipientReadStatusFilter.unviewed, label: '未查看' },
  { value: RecipientReadStatusFilter.viewed, label: '已查看' },
  { value: RecipientReadStatusFilter.acknowledged, label: '已确认' },
  { value: RecipientReadStatusFilter.unacknowledged, label: '未确认' },
]

export const ANNOUNCEMENTS_DEFAULT_PAGE = 1
export const ANNOUNCEMENTS_DEFAULT_PAGE_SIZE = 20
export const ANNOUNCEMENTS_PAGE_SIZE_OPTIONS = [10, 20, 50] as const
export const DEFAULT_URGENT_MIN_READ_SECONDS = 5
export const FALLBACK_MAX_MIN_READ_SECONDS = 60

export function getAnnouncementsBasePath(workspace: AnnouncementsWorkspace): string {
  return workspace === 'platform' ? '/platform/announcements' : '/system/announcements'
}

export function getAnnouncementNewHref(workspace: AnnouncementsWorkspace): string {
  return `${getAnnouncementsBasePath(workspace)}/new`
}

export function getAnnouncementEditHref(workspace: AnnouncementsWorkspace, announcementId: string): string {
  return `${getAnnouncementsBasePath(workspace)}/${encodeURIComponent(announcementId)}`
}

export function getAnnouncementStatsHref(
  workspace: AnnouncementsWorkspace,
  announcementId: string,
  versionId?: string | null,
): string {
  const base = `${getAnnouncementsBasePath(workspace)}/${encodeURIComponent(announcementId)}/stats`
  if (versionId) {
    return `${base}?version_id=${encodeURIComponent(versionId)}`
  }
  return base
}

export function formatIsoToDateTimeLocal(iso: string | null | undefined): string {
  if (!iso) {
    return ''
  }
  const parsed = new Date(iso)
  if (Number.isNaN(parsed.getTime())) {
    return ''
  }
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${String(parsed.getFullYear())}-${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())}T${pad(parsed.getHours())}:${pad(parsed.getMinutes())}`
}

export function parseDateTimeLocalToIso(localValue: string): string | null {
  const trimmed = localValue.trim()
  if (!trimmed) {
    return null
  }
  const parsed = new Date(trimmed)
  if (Number.isNaN(parsed.getTime())) {
    return null
  }
  return parsed.toISOString()
}

export function parseContentDispositionFileName(headerValue: string | null): string | null {
  if (!headerValue) {
    return null
  }
  const utf8Match = /filename\*=UTF-8''([^;]+)/i.exec(headerValue)
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1].trim())
    } catch {
      return utf8Match[1].trim()
    }
  }
  const plainMatch = /filename="?([^";]+)"?/i.exec(headerValue)
  return plainMatch?.[1]?.trim() ?? null
}

export function triggerBrowserBlobDownload(blob: Blob, fileName: string): void {
  if (typeof URL.createObjectURL !== 'function' || typeof document === 'undefined') {
    return
  }
  const objectUrl = URL.createObjectURL(blob)
  try {
    const anchor = document.createElement('a')
    anchor.href = objectUrl
    anchor.download = fileName
    anchor.style.display = 'none'
    document.body.appendChild(anchor)
    anchor.click()
    document.body.removeChild(anchor)
  } finally {
    setTimeout(() => {
      URL.revokeObjectURL(objectUrl)
    }, 0)
  }
}

export function formatRatePercent(rate: number): string {
  const clamped = Math.max(0, Math.min(1, rate))
  return `${(clamped * 100).toFixed(1)}%`
}
