import { Alert, Card, CloseButton, Spinner, Switch } from '@heroui/react'
import { BellRing, Info } from 'lucide-react'
import { useState } from 'react'
import { useStore } from 'zustand'

import { NotificationLevel, SessionType, type NotificationPreferenceItem } from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import {
  useNotificationPreferencesQuery,
  useUpdateNotificationPreferencesMutation,
} from '@/features/notifications/hooks'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface NotificationPreferencesCardProps {
  sessionManager?: SessionManager
}

interface ConfigurableLevelMeta {
  readonly level: typeof NotificationLevel.normal | typeof NotificationLevel.silent
  readonly title: string
  readonly description: string
}

const CONFIGURABLE_LEVELS: readonly ConfigurableLevelMeta[] = [
  {
    level: NotificationLevel.normal,
    title: '普通站内通知',
    description: '异步导出完成、审批结果等常规提醒（右上角通知卡片并记入消息中心）。',
  },
  {
    level: NotificationLevel.silent,
    title: '静默站内通知',
    description: '低打扰提示（不弹卡片，仅更新顶栏消息铃铛未读数并记入消息中心）。',
  },
]

const RESERVED_CHANNELS = ['钉钉工作通知', '邮件', '短信'] as const

function readPreferenceEnabled(items: readonly NotificationPreferenceItem[], level: string, channel: string): boolean {
  const matched = items.find((item) => item.level === level && item.channel === channel)
  return matched ? matched.enabled : true
}

export function NotificationPreferencesCard({
  sessionManager = defaultSessionManager,
}: NotificationPreferencesCardProps) {
  const sessionType = useStore(sessionManager.store, (state) => state.session?.session_type)
  const isSupportSession = useStore(sessionManager.store, (state) => state.session?.support != null)
  const isEligible = sessionType === SessionType.tenant && !isSupportSession

  const preferencesQuery = useNotificationPreferencesQuery(sessionManager, { enabled: isEligible })
  const updateMutation = useUpdateNotificationPreferencesMutation()

  const [pendingLevel, setPendingLevel] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  if (!isEligible) {
    return null
  }

  const items: readonly NotificationPreferenceItem[] =
    preferencesQuery.data?.status === 200 ? preferencesQuery.data.data.items : []

  const handleToggle = async (level: ConfigurableLevelMeta['level'], enabled: boolean) => {
    setFeedback(null)
    setPendingLevel(level)
    try {
      await updateMutation.mutateAsync({
        items: [{ level, channel: 'in_app', enabled }],
      })
      setFeedback({
        status: 'success',
        message: `${level === NotificationLevel.normal ? '普通站内通知' : '静默站内通知'}已${enabled ? '开启' : '关闭'}`,
      })
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }
      if (error instanceof ApiError) {
        setFeedback({ status: 'danger', message: error.response.message || '保存通知偏好失败，请稍后重试' })
      } else {
        setFeedback({ status: 'danger', message: '网络异常，保存通知偏好失败' })
      }
    } finally {
      setPendingLevel(null)
    }
  }

  return (
    <Card
      data-testid="profile-notification-preferences-card"
      className="rounded-lg border border-separator bg-surface p-0"
    >
      <Card.Header className="flex flex-row flex-wrap items-center justify-between gap-2 border-b border-separator px-4 py-3">
        <div className="flex items-center gap-2">
          <BellRing className="size-4 text-accent" aria-hidden="true" />
          <Card.Title className="text-sm font-semibold text-foreground">通知偏好</Card.Title>
        </div>
        <span className="text-xs text-muted">仅作用于当前单位工作区</span>
      </Card.Header>

      <Card.Content className="flex flex-col gap-3 p-4">
        {feedback !== null ? (
          <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
            <Alert status={feedback.status}>
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title>{feedback.message}</Alert.Title>
              </Alert.Content>
              <CloseButton
                aria-label="关闭通知偏好提示"
                onPress={() => {
                  setFeedback(null)
                }}
              />
            </Alert>
          </div>
        ) : null}

        {preferencesQuery.isPending ? (
          <div className="flex items-center gap-2 py-4 text-sm text-muted">
            <Spinner size="sm" />
            <span>正在加载通知偏好…</span>
          </div>
        ) : preferencesQuery.isError ? (
          <Alert status="danger" role="alert">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>加载通知偏好失败</Alert.Title>
              <Alert.Description>请刷新页面后重试。</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : (
          <>
            <div className="divide-y divide-separator rounded-md border border-separator">
              {CONFIGURABLE_LEVELS.map((meta) => {
                const isSelected = readPreferenceEnabled(items, meta.level, 'in_app')
                const isUpdating = pendingLevel === meta.level && updateMutation.isPending
                return (
                  <div key={meta.level} className="flex flex-wrap items-center justify-between gap-3 px-3.5 py-3">
                    <div className="min-w-0 flex-1">
                      <p className="text-sm font-medium text-foreground">{meta.title}</p>
                      <p className="mt-0.5 text-xs text-muted">{meta.description}</p>
                    </div>
                    <Switch
                      size="sm"
                      aria-label={`开关${meta.title}`}
                      isSelected={isSelected}
                      isDisabled={updateMutation.isPending}
                      onChange={(nextSelected) => {
                        void handleToggle(meta.level, nextSelected)
                      }}
                    >
                      <Switch.Content
                        data-testid={`notification-pref-switch-${meta.level}`}
                        className="inline-flex items-center gap-2"
                      >
                        <Switch.Control>
                          <Switch.Thumb />
                        </Switch.Control>
                        <span className="text-xs text-muted">
                          {isUpdating ? '保存中…' : isSelected ? '已开启' : '已关闭'}
                        </span>
                      </Switch.Content>
                    </Switch>
                  </div>
                )
              })}
            </div>

            <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface-secondary px-3.5 py-2.5 text-xs text-muted">
              <div className="flex items-start gap-2">
                <Info className="mt-0.5 size-3.5 shrink-0 text-muted" aria-hidden="true" />
                <p className="leading-5">
                  紧急、重要及横幅级系统提醒属于关键通知，不支持个人关闭，以确保审批、合规与系统重要变更能够及时送达。
                </p>
              </div>
              <div className="flex flex-wrap items-center gap-1.5 pl-5">
                <span>扩展渠道（敬请期待）：</span>
                {RESERVED_CHANNELS.map((channel) => (
                  <ProChip key={channel} tone="default">
                    {channel}
                  </ProChip>
                ))}
              </div>
            </div>
          </>
        )}
      </Card.Content>
    </Card>
  )
}
