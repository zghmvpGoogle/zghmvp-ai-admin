import { Alert, Button, Card, Spinner } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { RefreshCw, SlidersHorizontal } from 'lucide-react'
import { useEffect, useState } from 'react'
import { useStore } from 'zustand'

import { ErrorCode, type UpdateTenantSettingsRequest } from '@/api/generated/model'
import { hasPermission } from '@/components/common/Can'
import { SettingsAutoForm } from '@/features/settings/components/SettingsAutoForm'
import { SETTINGS_PERMISSIONS } from '@/features/settings/constants'
import {
  getGetTenantSettingsQueryKey,
  useTenantSettingsQuery,
  useUpdateTenantSettingsMutation,
} from '@/features/settings/hooks'
import { mapSettingsServerValidationErrors } from '@/features/settings/utils/validation'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface TenantSettingsPageProps {
  sessionManager?: SessionManager
}

export function TenantSettingsPage({ sessionManager = defaultSessionManager }: TenantSettingsPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canUpdate = hasPermission(permissions, SETTINGS_PERMISSIONS.tenantUpdate)

  const settingsQuery = useTenantSettingsQuery(sessionManager)
  const updateMutation = useUpdateTenantSettingsMutation(sessionManager)
  const resetUpdateMutation = updateMutation.reset

  useEffect(() => {
    return () => {
      resetUpdateMutation()
    }
  }, [resetUpdateMutation])

  const [serverFieldErrors, setServerFieldErrors] = useState<Record<string, string>>({})
  const [formError, setFormError] = useState<string | null>(null)
  const [successMessage, setSuccessMessage] = useState<string | null>(null)
  const [versionConflict, setVersionConflict] = useState<{ currentVersion?: number; message: string } | null>(null)

  const settingsData = settingsQuery.data?.status === 200 ? settingsQuery.data.data : null

  const clearFeedback = () => {
    setServerFieldErrors({})
    setFormError(null)
    setSuccessMessage(null)
    setVersionConflict(null)
  }

  const handleRefresh = () => {
    clearFeedback()
    void queryClient.invalidateQueries({ queryKey: getGetTenantSettingsQueryKey() })
    void settingsQuery.refetch()
  }

  const handleSubmit = async (payload: UpdateTenantSettingsRequest): Promise<boolean> => {
    clearFeedback()
    try {
      await updateMutation.mutateAsync({ data: payload })
      await queryClient.invalidateQueries({ queryKey: getGetTenantSettingsQueryKey() })
      await settingsQuery.refetch()
      try {
        await sessionManager.syncCurrentSession()
      } catch (syncError) {
        if (isGloballyHandledClientError(syncError)) {
          return true
        }
      }
      setSuccessMessage('本租户系统参数已保存并实时生效')
      return true
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return false
      }
      const validation = mapSettingsServerValidationErrors(error, payload.changes)
      if (validation !== null) {
        setServerFieldErrors(validation.fieldErrors)
        if (validation.unmatchedMessages.length > 0) {
          setFormError(validation.unmatchedMessages.join('；'))
        } else if (Object.keys(validation.fieldErrors).length === 0) {
          setFormError('参数校验未通过，请检查表单项后重试')
        }
        return false
      }
      if (error instanceof ApiError && error.code === ErrorCode.OBJECT_VERSION_CONFLICT) {
        const rawCurrent = error.detail?.current_version
        setVersionConflict({
          currentVersion: typeof rawCurrent === 'number' ? rawCurrent : undefined,
          message: error.response.message || '租户配置版本已变化，请刷新后重试',
        })
        return false
      }
      if (error instanceof ApiError) {
        setFormError(error.response.message || '保存租户系统参数失败，请稍后重试')
        return false
      }
      setFormError('网络连接异常，保存租户系统参数失败')
      return false
    } finally {
      updateMutation.reset()
    }
  }

  return (
    <div className="flex flex-col gap-3">
      <Card className="rounded-lg border border-separator bg-surface p-0">
        <Card.Content className="flex flex-row flex-wrap items-center justify-between gap-3 px-4 py-3.5">
          <div className="flex min-w-0 items-center gap-3">
            <span
              aria-hidden="true"
              className="flex size-9 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
            >
              <SlidersHorizontal className="size-4" />
            </span>
            <div className="flex min-w-0 flex-col gap-0.5">
              <div className="flex items-center gap-2">
                <h1 className="text-base font-semibold text-foreground">系统参数</h1>
                {settingsData !== null ? (
                  <span className="rounded-sm border border-separator bg-surface-secondary px-1.5 py-0.5 text-xs text-muted tabular-nums">
                    配置版本 v{formatNumber(settingsData.config_version)}
                  </span>
                ) : null}
              </div>
              <p className="text-xs text-muted">
                按单向收紧规则覆盖本租户参数：安全与导出阈值仅可调严，不能比平台基线更宽松
              </p>
            </div>
          </div>

          <Button size="sm" variant="outline" isDisabled={settingsQuery.isFetching} onPress={handleRefresh}>
            <RefreshCw className={`size-3.5 ${settingsQuery.isFetching ? 'animate-spin' : ''}`} aria-hidden="true" />
            刷新
          </Button>
        </Card.Content>
      </Card>

      {settingsQuery.isPending ? (
        <Card className="flex items-center justify-center gap-2 rounded-lg border border-separator bg-surface py-12">
          <Spinner size="sm" />
          <span className="text-sm text-muted">正在加载本租户系统参数…</span>
        </Card>
      ) : settingsQuery.isError || settingsData === null ? (
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>加载租户系统参数失败</Alert.Title>
            <Alert.Description>请点击刷新按钮重试，或检查当前账号是否具备查看权限。</Alert.Description>
          </Alert.Content>
        </Alert>
      ) : (
        <SettingsAutoForm
          mode="tenant"
          categories={settingsData.categories}
          items={settingsData.items}
          configVersion={settingsData.config_version}
          canUpdate={canUpdate}
          isSaving={updateMutation.isPending}
          serverFieldErrors={serverFieldErrors}
          formError={formError}
          successMessage={successMessage}
          versionConflict={versionConflict}
          onRefresh={handleRefresh}
          onDismissBanner={clearFeedback}
          onSubmit={handleSubmit}
        />
      )}
    </div>
  )
}
