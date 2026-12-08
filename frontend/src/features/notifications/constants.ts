import { AnnouncementSource, NotificationLevel } from '@/api/generated/model'
import type { ProChipColor } from '@/components/common/ProChip'

export type NotificationsWorkspace = 'tenant' | 'platform'

export interface NotificationLevelMeta {
  readonly label: string
  readonly shortLabel: string
  readonly description: string
  readonly chipTone: ProChipColor
}

export const NOTIFICATION_LEVEL_META: Readonly<Record<NotificationLevel, NotificationLevelMeta>> = {
  [NotificationLevel.urgent]: {
    label: '紧急',
    shortLabel: '紧急',
    description: '全屏遮罩展示，阅读倒计时结束后必须确认',
    chipTone: 'danger',
  },
  [NotificationLevel.important]: {
    label: '重要',
    shortLabel: '重要',
    description: '居中弹窗提醒，可手动关闭',
    chipTone: 'warning',
  },
  [NotificationLevel.banner]: {
    label: '横幅',
    shortLabel: '横幅',
    description: '顶部通栏提示条，可收起且到期自动隐藏',
    chipTone: 'accent',
  },
  [NotificationLevel.normal]: {
    label: '普通',
    shortLabel: '普通',
    description: '右上角通知卡片并进入消息中心',
    chipTone: 'default',
  },
  [NotificationLevel.silent]: {
    label: '静默',
    shortLabel: '静默',
    description: '仅更新消息铃铛未读数并进入消息中心',
    chipTone: 'default',
  },
}

export const ANNOUNCEMENT_SOURCE_LABELS: Readonly<Record<AnnouncementSource, string>> = {
  [AnnouncementSource.tenant]: '单位公告',
  [AnnouncementSource.platform]: '平台公告',
}

export const TOAST_AUTO_DISMISS_MS = 5_000
export const MESSAGES_DEFAULT_PAGE = 1
export const MESSAGES_DEFAULT_PAGE_SIZE = 20
export const MESSAGES_PAGE_SIZE_OPTIONS = [10, 20, 50] as const
