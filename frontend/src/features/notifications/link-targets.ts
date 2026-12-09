import { AnnouncementSource, LinkTarget, type NotificationLink } from '@/api/generated/model'
import type { NotificationsWorkspace } from '@/features/notifications/constants'

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export interface LinkTargetMappingEntry {
  readonly requiredParams: readonly string[]
  readonly buildHref: (params: Readonly<Record<string, string>>, workspace: NotificationsWorkspace) => string | null
}

function readUuidParam(params: Readonly<Record<string, string>>, key: string): string | null {
  const value = params[key]?.trim() ?? ''
  return UUID_RE.test(value) ? value : null
}

/**
 * 与后端 `app/notifications/links.py` LinkTarget 枚举 1:1 严格对齐的路由映射表。
 * 任何后端新增 LinkTarget 枚举值都会在编译期与单测中触发显式校验，严禁任意 URL。
 */
export const NOTIFICATION_LINK_TARGET_REGISTRY: Readonly<Record<LinkTarget, LinkTargetMappingEntry>> = {
  [LinkTarget.tasksdetail]: {
    requiredParams: ['task_id'],
    buildHref: (params: Readonly<Record<string, string>>, workspace: NotificationsWorkspace) => {
      const taskId = readUuidParam(params, 'task_id')
      if (taskId === null) {
        return null
      }
      const basePath = workspace === 'platform' ? '/platform/tasks' : '/tasks'
      return `${basePath}?task_id=${encodeURIComponent(taskId)}`
    },
  },
  [LinkTarget.taskslist]: {
    requiredParams: [],
    buildHref: (_params: Readonly<Record<string, string>>, workspace: NotificationsWorkspace) =>
      workspace === 'platform' ? '/platform/tasks' : '/tasks',
  },
  [LinkTarget.approvalsdetail]: {
    requiredParams: ['approval_id'],
    buildHref: (params: Readonly<Record<string, string>>, workspace: NotificationsWorkspace) => {
      const approvalId = readUuidParam(params, 'approval_id')
      if (approvalId === null) {
        return null
      }
      const basePath = workspace === 'platform' ? '/platform/approvals' : '/system/approvals'
      return `${basePath}?approval_id=${encodeURIComponent(approvalId)}`
    },
  },
  [LinkTarget.access_reviewsdetail]: {
    requiredParams: ['campaign_id'],
    buildHref: (params: Readonly<Record<string, string>>, workspace: NotificationsWorkspace) => {
      if (workspace !== 'tenant') {
        return null
      }
      const campaignId = readUuidParam(params, 'campaign_id')
      if (campaignId === null) {
        return null
      }
      return `/system/access-reviews?campaign_id=${encodeURIComponent(campaignId)}`
    },
  },
  [LinkTarget.assessment_runsdetail]: {
    requiredParams: ['batch_id'],
    buildHref: (params: Readonly<Record<string, string>>, workspace: NotificationsWorkspace) => {
      if (workspace !== 'tenant') {
        return null
      }
      const batchId = readUuidParam(params, 'batch_id')
      if (batchId === null) {
        return null
      }
      return `/assessment/runs?batch_id=${encodeURIComponent(batchId)}`
    },
  },
}

export function resolveNotificationLinkHref(
  link: NotificationLink | null | undefined,
  workspace: NotificationsWorkspace,
): string | null {
  if (!link) {
    return null
  }
  const entry = NOTIFICATION_LINK_TARGET_REGISTRY[link.target]
  const params: Record<string, string> = link.params ?? {}
  return entry.buildHref(params, workspace)
}

export function getMessagesCenterHref(
  workspace: NotificationsWorkspace,
  tab?: 'notifications' | 'announcements',
): string {
  if (workspace === 'platform') {
    return '/platform/messages'
  }
  return tab === 'announcements' ? '/messages?tab=announcements' : '/messages'
}

export function getAnnouncementReadHref(source: AnnouncementSource, versionId: string): string {
  return `/announcements/${encodeURIComponent(source)}/${encodeURIComponent(versionId)}`
}
