import { Alert, Button, Card, CloseButton, Input, Label, ProgressBar, Spinner, Tabs } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { BookOpen, KeyRound, RefreshCw, RotateCcw, Sparkles, Wifi } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  AiKeySource,
  type AiPromptVersionItem,
  type AiScene,
  ErrorCode,
  SessionType,
  type TenantAiKeyItem,
  type TenantAiSceneRouteItem,
  TenantAiSceneRouteItemSource,
  type TenantAvailableAiModelItem,
  type TestAiConnectionResponse,
} from '@/api/generated/model'
import { hasPermission } from '@/components/common/Can'
import { ProChip } from '@/components/common/ProChip'
import { ProMonthPicker } from '@/components/common/ProDateTimePicker'
import { ProSelect } from '@/components/common/ProSelect'
import {
  AI_PERMISSIONS,
  AI_PROVIDER_LABELS,
  AI_SCENE_META,
  AI_SCENE_ORDER,
  CONNECTION_TEST_RESULT_META,
  formatAiErrorMessage,
  formatCnyAmount,
  getCurrentShanghaiMonth,
} from '@/features/ai/constants'
import {
  getTenantScopedAiSettingsQueryKey,
  getTenantScopedAiUsageQueryKey,
  useDeleteTenantAiKey,
  useResetTenantAiSceneRoute,
  useTenantAiSettingsQuery,
  useTenantAiUsageQuery,
  useTestTenantAiKey,
  useUpdateTenantAiKey,
  useUpdateTenantAiSceneRoute,
} from '@/features/ai/hooks'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import type { SessionManager } from '@/lib/session-manager'

export interface TenantAiSettingsPageProps {
  sessionManager: SessionManager
}

type TenantAiTabId = 'keys' | 'routes' | 'prompts' | 'usage'

function resolveQuotaColor(percent: number): 'accent' | 'warning' | 'danger' {
  if (percent >= 95) {
    return 'danger'
  }
  if (percent >= 80) {
    return 'warning'
  }
  return 'accent'
}

function TenantKeyCard({
  keyItem,
  providerModels,
  canEdit,
  onSaved,
}: {
  keyItem: TenantAiKeyItem
  providerModels: readonly TenantAvailableAiModelItem[]
  canEdit: boolean
  onSaved: () => Promise<void>
}) {
  const updateKeyMutation = useUpdateTenantAiKey({ mutation: { gcTime: 0 } })
  const deleteKeyMutation = useDeleteTenantAiKey()
  const testKeyMutation = useTestTenantAiKey()
  const resetUpdateKey = updateKeyMutation.reset

  useEffect(() => {
    return () => {
      resetUpdateKey()
    }
  }, [resetUpdateKey])

  const defaultModelId = providerModels[0]?.model_id ?? ''
  const [apiKeyInput, setApiKeyInput] = useState('')
  const [testModelId, setTestModelId] = useState(defaultModelId)
  const [testResult, setTestResult] = useState<TestAiConnectionResponse | null>(null)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [successMessage, setSuccessMessage] = useState<string | null>(null)
  const [versionConflict, setVersionConflict] = useState(false)

  const effectiveTestModelId = providerModels.some((m) => m.model_id === testModelId) ? testModelId : defaultModelId

  const handleSaveKey = async () => {
    const trimmed = apiKeyInput.trim()
    if (trimmed.length < 12) {
      setErrorMessage('API 密钥长度不足，至少需要 12 个字符')
      return
    }
    setErrorMessage(null)
    setSuccessMessage(null)
    setVersionConflict(false)
    try {
      await updateKeyMutation.mutateAsync({
        providerCode: keyItem.provider_code,
        data: {
          api_key: trimmed,
          expected_version: keyItem.version,
        },
      })
      setApiKeyInput('')
      setSuccessMessage('已保存本租户自有密钥')
      await onSaved()
    } catch (err) {
      if (isGloballyHandledClientError(err)) {
        return
      }
      setVersionConflict(err instanceof ApiError && err.code === ErrorCode.OBJECT_VERSION_CONFLICT)
      setErrorMessage(formatAiErrorMessage(err, '保存租户自有密钥失败，请稍后重试'))
    } finally {
      updateKeyMutation.reset()
    }
  }

  const handleClearKey = async () => {
    setErrorMessage(null)
    setSuccessMessage(null)
    setVersionConflict(false)
    try {
      await deleteKeyMutation.mutateAsync({
        providerCode: keyItem.provider_code,
      })
      setApiKeyInput('')
      setTestResult(null)
      setSuccessMessage('已清除本租户自有密钥')
      await onSaved()
    } catch (err) {
      if (isGloballyHandledClientError(err)) {
        return
      }
      setErrorMessage(formatAiErrorMessage(err, '清除租户自有密钥失败，请稍后重试'))
    }
  }

  const handleTestKey = async () => {
    if (!effectiveTestModelId) {
      setErrorMessage('当前供应商暂无可用模型，无法执行连接测试')
      return
    }
    setErrorMessage(null)
    setSuccessMessage(null)
    setTestResult(null)
    try {
      const resp = await testKeyMutation.mutateAsync({
        providerCode: keyItem.provider_code,
        data: { model_id: effectiveTestModelId },
      })
      if (resp.status === 200) {
        setTestResult(resp.data)
      }
    } catch (err) {
      if (isGloballyHandledClientError(err)) {
        return
      }
      setErrorMessage(formatAiErrorMessage(err, '自有密钥连接测试失败，请稍后重试'))
    }
  }

  const testResultMeta = testResult ? CONNECTION_TEST_RESULT_META[testResult.result_kind] : null

  return (
    <Card
      data-testid={`tenant-ai-key-card-${keyItem.provider_code}`}
      className="flex flex-col gap-3 rounded-lg border border-separator bg-surface p-4"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <div className="flex items-center gap-2">
            <h2 className="text-sm font-semibold text-foreground">{keyItem.provider_name}</h2>
            <ProChip tone="accent">{keyItem.provider_code}</ProChip>
          </div>
          <p className="mt-0.5 text-xs text-muted tabular-nums">
            版本 v{formatNumber(keyItem.version)}
            {keyItem.updated_at ? ` · 更新于 ${formatDateTimeMinute(keyItem.updated_at)}` : ' · 尚未配置'}
          </p>
        </div>

        <ProChip tone={keyItem.configured ? 'success' : 'default'}>
          {keyItem.configured ? `已配置 ••••${keyItem.last4 ?? '****'}` : '未配置'}
        </ProChip>
      </div>

      {canEdit ? (
        <div className="flex flex-col gap-2">
          <div className="flex items-center gap-1.5 text-xs text-muted">
            <KeyRound className="size-3.5" aria-hidden="true" />
            <span>仅用于核准固定接口地址；密钥提交后加密落库且接口永不回显。</span>
          </div>
          <Input
            type="password"
            fullWidth
            autoComplete="new-password"
            aria-label={`配置 ${keyItem.provider_name} 租户自有密钥`}
            data-testid={`tenant-key-input-${keyItem.provider_code}`}
            value={apiKeyInput}
            onChange={(e) => {
              setApiKeyInput(e.target.value)
            }}
            placeholder={
              keyItem.configured ? '输入新密钥以更换（至少 12 位）' : '输入本租户自有 API 密钥（至少 12 位）'
            }
            className="text-xs"
          />
          <div className="flex flex-wrap items-center gap-2">
            <Button
              type="button"
              size="sm"
              variant="primary"
              data-testid={`tenant-key-save-${keyItem.provider_code}`}
              isPending={updateKeyMutation.isPending}
              onPress={() => {
                void handleSaveKey()
              }}
            >
              {keyItem.configured ? '更换密钥' : '保存密钥'}
            </Button>
            {keyItem.configured ? (
              <Button
                type="button"
                size="sm"
                variant="outline"
                data-testid={`tenant-key-clear-${keyItem.provider_code}`}
                isPending={deleteKeyMutation.isPending}
                onPress={() => {
                  void handleClearKey()
                }}
              >
                清除密钥
              </Button>
            ) : null}
          </div>
        </div>
      ) : null}

      {canEdit ? (
        <div className="flex flex-wrap items-center gap-2 border-t border-separator pt-2.5">
          <ProSelect
            aria-label={`选择 ${keyItem.provider_name} 测试模型`}
            data-testid={`tenant-key-test-model-${keyItem.provider_code}`}
            value={effectiveTestModelId}
            disabled={providerModels.length === 0 || !keyItem.configured}
            placeholder="暂无可用模型"
            className="min-w-[140px] flex-1"
            onChange={(nextValue) => {
              setTestModelId(nextValue)
            }}
            options={
              providerModels.length === 0
                ? [{ value: '', label: '暂无可用模型' }]
                : providerModels.map((m) => ({
                    value: m.model_id,
                    label: `${m.display_name}（${m.model_name}）`,
                  }))
            }
          />
          <Button
            type="button"
            size="sm"
            variant="outline"
            data-testid={`tenant-key-test-btn-${keyItem.provider_code}`}
            isDisabled={!keyItem.configured || !effectiveTestModelId}
            isPending={testKeyMutation.isPending}
            onPress={() => {
              void handleTestKey()
            }}
          >
            <Wifi className="size-3.5" aria-hidden="true" />
            测试连接
          </Button>
        </div>
      ) : null}

      {testResultMeta && testResult ? (
        <div
          data-testid={`tenant-key-test-result-${keyItem.provider_code}`}
          className="flex items-center justify-between rounded-md border border-separator bg-surface-secondary px-2.5 py-1.5 text-xs"
        >
          <ProChip tone={testResultMeta.tone}>{testResultMeta.label}</ProChip>
          <span className="text-muted tabular-nums">耗时 {formatNumber(testResult.latency_ms)} ms</span>
        </div>
      ) : null}

      {successMessage ? (
        <Alert status="success" role="status">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title className="text-xs">{successMessage}</Alert.Title>
          </Alert.Content>
          <CloseButton
            aria-label="关闭成功提示"
            onPress={() => {
              setSuccessMessage(null)
            }}
          />
        </Alert>
      ) : null}

      {errorMessage ? (
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title className="text-xs">{errorMessage}</Alert.Title>
            {versionConflict ? (
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="mt-1.5"
                onPress={() => {
                  void onSaved()
                }}
              >
                刷新最新数据
              </Button>
            ) : null}
          </Alert.Content>
          <CloseButton
            aria-label="关闭错误提示"
            onPress={() => {
              setErrorMessage(null)
              setVersionConflict(false)
            }}
          />
        </Alert>
      ) : null}
    </Card>
  )
}

function TenantSceneRouteCard({
  route,
  availableModels,
  configuredTenantKeyProviders,
  scenePrompts,
  canEdit,
  onSaved,
}: {
  route: TenantAiSceneRouteItem
  availableModels: readonly TenantAvailableAiModelItem[]
  configuredTenantKeyProviders: ReadonlySet<string>
  scenePrompts: readonly AiPromptVersionItem[]
  canEdit: boolean
  onSaved: () => Promise<void>
}) {
  const updateRouteMutation = useUpdateTenantAiSceneRoute()
  const resetRouteMutation = useResetTenantAiSceneRoute()
  const sceneMeta = AI_SCENE_META[route.scene]

  const [keySource, setKeySource] = useState<AiKeySource>(route.key_source)
  const [primaryModelId, setPrimaryModelId] = useState(route.primary_model_id ?? '')
  const [backupModelId, setBackupModelId] = useState(route.backup_model_id ?? '')
  const [promptVersion, setPromptVersion] = useState(route.prompt_version)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [successMessage, setSuccessMessage] = useState<string | null>(null)
  const [versionConflict, setVersionConflict] = useState(false)
  const [syncedSignature, setSyncedSignature] = useState(
    `${route.source}:${String(route.version)}:${route.primary_model_id ?? ''}:${route.backup_model_id ?? ''}:${route.prompt_version}:${route.key_source}`,
  )

  const currentSignature = `${route.source}:${String(route.version)}:${route.primary_model_id ?? ''}:${route.backup_model_id ?? ''}:${route.prompt_version}:${route.key_source}`
  if (syncedSignature !== currentSignature) {
    setSyncedSignature(currentSignature)
    setKeySource(route.key_source)
    setPrimaryModelId(route.primary_model_id ?? '')
    setBackupModelId(route.backup_model_id ?? '')
    setPromptVersion(route.prompt_version)
    setVersionConflict(false)
  }

  const candidateModels = useMemo(() => {
    if (keySource === AiKeySource.tenant) {
      return availableModels.filter((m) => m.allows_tenant_key)
    }
    return availableModels
  }, [availableModels, keySource])

  const selectedPrimary = availableModels.find((m) => m.model_id === primaryModelId) ?? null
  const missingTenantKeyHint =
    keySource === AiKeySource.tenant &&
    selectedPrimary !== null &&
    !configuredTenantKeyProviders.has(selectedPrimary.provider_code)

  const handleSave = async () => {
    if (!primaryModelId) {
      setErrorMessage('请选择主用模型')
      return
    }
    if (backupModelId && backupModelId === primaryModelId) {
      setErrorMessage('备用模型不能与主用模型相同')
      return
    }
    setErrorMessage(null)
    setSuccessMessage(null)
    setVersionConflict(false)
    try {
      await updateRouteMutation.mutateAsync({
        scene: route.scene,
        data: {
          key_source: keySource,
          primary_model_id: primaryModelId,
          backup_model_id: backupModelId || null,
          prompt_version: promptVersion,
          expected_version: route.version,
        },
      })
      setSuccessMessage('已保存租户场景路由覆盖')
      await onSaved()
    } catch (err) {
      if (isGloballyHandledClientError(err)) {
        return
      }
      setVersionConflict(err instanceof ApiError && err.code === ErrorCode.OBJECT_VERSION_CONFLICT)
      setErrorMessage(formatAiErrorMessage(err, '保存场景模型路由失败，请稍后重试'))
    }
  }

  const handleReset = async () => {
    setErrorMessage(null)
    setSuccessMessage(null)
    setVersionConflict(false)
    try {
      await resetRouteMutation.mutateAsync({ scene: route.scene })
      setSuccessMessage('已恢复跟随平台默认路由')
      await onSaved()
    } catch (err) {
      if (isGloballyHandledClientError(err)) {
        return
      }
      setErrorMessage(formatAiErrorMessage(err, '恢复默认路由失败，请稍后重试'))
    }
  }

  return (
    <Card
      data-testid={`tenant-scene-route-${route.scene}`}
      className="flex flex-col gap-3 rounded-lg border border-separator bg-surface p-4"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-sm font-semibold text-foreground">{sceneMeta.title}</h2>
            <ProChip tone={route.source === TenantAiSceneRouteItemSource.tenant ? 'accent' : 'default'}>
              {route.source === TenantAiSceneRouteItemSource.tenant ? '租户覆盖' : '跟随平台默认'}
            </ProChip>
            <ProChip tone={route.configured ? 'success' : 'warning'}>{route.configured ? '已就绪' : '未配置'}</ProChip>
          </div>
          <p className="mt-0.5 text-xs text-muted">{sceneMeta.description}</p>
        </div>

        {canEdit && route.source === TenantAiSceneRouteItemSource.tenant ? (
          <Button
            type="button"
            size="sm"
            variant="outline"
            data-testid={`tenant-route-reset-${route.scene}`}
            isPending={resetRouteMutation.isPending}
            onPress={() => {
              void handleReset()
            }}
          >
            <RotateCcw className="size-3.5" aria-hidden="true" />
            恢复跟随平台默认
          </Button>
        ) : null}
      </div>

      <div className="grid grid-cols-1 gap-3 @lg:grid-cols-2 @4xl:grid-cols-5">
        <div className="flex flex-col gap-1">
          <label htmlFor={`tenant-keysource-${route.scene}`} className="text-xs font-medium text-muted">
            密钥与计费口径
          </label>
          <ProSelect
            id={`tenant-keysource-${route.scene}`}
            aria-label="密钥与计费口径"
            data-testid={`tenant-route-keysource-${route.scene}`}
            value={keySource}
            disabled={!canEdit}
            onChange={(nextValue) => {
              setKeySource(nextValue as AiKeySource)
            }}
            options={[
              { value: AiKeySource.platform, label: '使用平台额度' },
              { value: AiKeySource.tenant, label: '使用本租户密钥' },
            ]}
          />
        </div>

        <div className="flex flex-col gap-1">
          <label htmlFor={`tenant-primary-${route.scene}`} className="text-xs font-medium text-muted">
            主用模型
          </label>
          <ProSelect
            id={`tenant-primary-${route.scene}`}
            aria-label="主用模型"
            data-testid={`tenant-route-primary-${route.scene}`}
            placeholder="请选择主用模型"
            value={primaryModelId}
            disabled={!canEdit}
            onChange={(nextValue) => {
              setPrimaryModelId(nextValue)
            }}
            options={candidateModels.map((m) => ({
              value: m.model_id,
              label: `${m.display_name}（${m.provider_name}）`,
            }))}
          />
        </div>

        <div className="flex flex-col gap-1">
          <label htmlFor={`tenant-backup-${route.scene}`} className="text-xs font-medium text-muted">
            备用模型（可选）
          </label>
          <ProSelect
            id={`tenant-backup-${route.scene}`}
            aria-label="备用模型（可选）"
            data-testid={`tenant-route-backup-${route.scene}`}
            value={backupModelId}
            disabled={!canEdit}
            onChange={(nextValue) => {
              setBackupModelId(nextValue)
            }}
            options={[
              { value: '', label: '不设置备用模型' },
              ...candidateModels
                .filter((m) => m.model_id !== primaryModelId)
                .map((m) => ({
                  value: m.model_id,
                  label: `${m.display_name}（${m.provider_name}）`,
                })),
            ]}
          />
        </div>

        <div className="flex flex-col gap-1">
          <label htmlFor={`tenant-prompt-${route.scene}`} className="text-xs font-medium text-muted">
            提示词版本
          </label>
          <ProSelect
            id={`tenant-prompt-${route.scene}`}
            aria-label="提示词版本"
            data-testid={`tenant-route-prompt-${route.scene}`}
            value={promptVersion}
            disabled={!canEdit}
            onChange={(nextValue) => {
              setPromptVersion(nextValue)
            }}
            options={
              scenePrompts.length === 0
                ? [{ value: promptVersion, label: promptVersion }]
                : scenePrompts.map((p) => ({
                    value: p.version,
                    label: `${p.version} · ${p.title}`,
                  }))
            }
          />
        </div>

        <div className="flex flex-wrap items-end justify-between gap-2">
          <span className="text-xs text-muted tabular-nums">v{formatNumber(route.version)}</span>
          {canEdit ? (
            <Button
              type="button"
              size="sm"
              variant="primary"
              data-testid={`tenant-route-save-${route.scene}`}
              isPending={updateRouteMutation.isPending}
              onPress={() => {
                void handleSave()
              }}
            >
              保存路由
            </Button>
          ) : null}
        </div>
      </div>

      {missingTenantKeyHint ? (
        <Alert status="warning">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title className="text-xs">
              所选主用模型所属供应商尚未配置本租户自有密钥，保存前请先在「自有密钥」页签完成配置。
            </Alert.Title>
          </Alert.Content>
        </Alert>
      ) : null}

      {successMessage ? (
        <Alert status="success" role="status">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title className="text-xs">{successMessage}</Alert.Title>
          </Alert.Content>
        </Alert>
      ) : null}

      {errorMessage ? (
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title className="text-xs">{errorMessage}</Alert.Title>
            {versionConflict ? (
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="mt-1.5"
                onPress={() => {
                  void onSaved()
                }}
              >
                刷新最新数据
              </Button>
            ) : null}
          </Alert.Content>
        </Alert>
      ) : null}
    </Card>
  )
}

export function TenantAiSettingsPage({ sessionManager }: TenantAiSettingsPageProps) {
  const queryClient = useQueryClient()
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const isTenantSession = useStore(sessionManager.store, (state) => state.session?.session_type === SessionType.tenant)

  const canReadSettings = hasPermission(permissions, AI_PERMISSIONS.settingRead)
  const canEditSettings = hasPermission(permissions, AI_PERMISSIONS.settingEdit)
  const canReadUsage = hasPermission(permissions, AI_PERMISSIONS.usageRead)

  const defaultTab: TenantAiTabId = canReadSettings ? 'keys' : 'usage'
  const [activeTab, setActiveTab] = useState<TenantAiTabId>(defaultTab)
  const [usageMonth, setUsageMonth] = useState<string>(() => getCurrentShanghaiMonth())
  const [selectedPromptVersions, setSelectedPromptVersions] = useState<Partial<Record<AiScene, string>>>({})

  const settingsQuery = useTenantAiSettingsQuery(sessionManager, { enabled: isTenantSession && canReadSettings })
  const usageQuery = useTenantAiUsageQuery({ month: usageMonth }, sessionManager, {
    enabled: isTenantSession && canReadUsage && activeTab === 'usage',
  })

  const settings = settingsQuery.data?.status === 200 ? settingsQuery.data.data : null
  const usage = usageQuery.data?.status === 200 ? usageQuery.data.data : null

  const configuredTenantKeyProviders = useMemo(() => {
    const set = new Set<string>()
    for (const keyItem of settings?.keys ?? []) {
      if (keyItem.configured) {
        set.add(keyItem.provider_code)
      }
    }
    return set
  }, [settings])

  const promptsByScene = useMemo(() => {
    const map = new Map<AiScene, AiPromptVersionItem[]>()
    for (const item of settings?.prompt_versions ?? []) {
      const list = map.get(item.scene) ?? []
      list.push(item)
      map.set(item.scene, list)
    }
    return map
  }, [settings])

  const routesByScene = useMemo(() => {
    const map = new Map<AiScene, TenantAiSceneRouteItem>()
    for (const item of settings?.scene_routes ?? []) {
      map.set(item.scene, item)
    }
    return map
  }, [settings])

  const invalidateSettings = async () => {
    await queryClient.invalidateQueries({ queryKey: getTenantScopedAiSettingsQueryKey(tenantId) })
  }

  const invalidateUsage = async () => {
    await queryClient.invalidateQueries({ queryKey: getTenantScopedAiUsageQueryKey(tenantId, { month: usageMonth }) })
  }

  const consumedTokens = usage ? usage.used_tokens + usage.reserved_tokens : 0
  const quotaPercent =
    usage && usage.quota_tokens > 0 ? Math.min(100, Math.round((consumedTokens / usage.quota_tokens) * 100)) : 0

  return (
    <div data-testid="tenant-ai-settings-page" className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2.5">
          <span
            aria-hidden="true"
            className="flex size-8 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
          >
            <Sparkles className="size-4" />
          </span>
          <div>
            <h1 className="text-base font-semibold text-foreground">AI 管理</h1>
            <p className="text-xs text-muted">
              管理本单位核准供应商自有密钥、5 类 AI 场景模型路由、提示词版本查阅及月度额度与用量统计。
            </p>
          </div>
        </div>
        <Button
          type="button"
          size="sm"
          variant="outline"
          onPress={() => {
            if (canReadSettings) {
              void invalidateSettings()
            }
            if (canReadUsage && activeTab === 'usage') {
              void invalidateUsage()
            }
          }}
        >
          <RefreshCw className="size-3.5" aria-hidden="true" />
          刷新
        </Button>
      </div>

      <Tabs
        selectedKey={activeTab}
        onSelectionChange={(key) => {
          setActiveTab(String(key) as TenantAiTabId)
        }}
      >
        <Tabs.ListContainer>
          <Tabs.List
            aria-label="租户 AI 管理页签"
            className="max-sm:[&_[role=tab]]:px-1.5 max-sm:[&_[role=tab]]:text-xs"
          >
            {canReadSettings ? (
              <Tabs.Tab id="keys">
                自有密钥
                <Tabs.Indicator />
              </Tabs.Tab>
            ) : null}
            {canReadSettings ? (
              <Tabs.Tab id="routes">
                场景模型路由
                <Tabs.Indicator />
              </Tabs.Tab>
            ) : null}
            {canReadSettings ? (
              <Tabs.Tab id="prompts">
                提示词版本
                <Tabs.Indicator />
              </Tabs.Tab>
            ) : null}
            {canReadUsage ? (
              <Tabs.Tab id="usage">
                用量与额度
                <Tabs.Indicator />
              </Tabs.Tab>
            ) : null}
          </Tabs.List>
        </Tabs.ListContainer>

        {canReadSettings ? (
          <Tabs.Panel id="keys" className="mt-4 flex flex-col gap-4">
            {settingsQuery.isLoading ? (
              <div className="flex items-center justify-center gap-2 py-10 text-xs text-muted">
                <Spinner size="sm" />
                <span>正在加载自有密钥配置…</span>
              </div>
            ) : settingsQuery.isError ? (
              <Alert status="danger">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title className="text-xs">
                    {formatAiErrorMessage(settingsQuery.error, '加载租户 AI 配置失败')}
                  </Alert.Title>
                </Alert.Content>
              </Alert>
            ) : settings ? (
              <div className="grid grid-cols-1 gap-4 @3xl:grid-cols-2">
                {settings.keys.map((keyItem) => (
                  <TenantKeyCard
                    key={keyItem.provider_code}
                    keyItem={keyItem}
                    providerModels={settings.available_models.filter(
                      (m) => m.provider_code === keyItem.provider_code && m.allows_tenant_key,
                    )}
                    canEdit={canEditSettings}
                    onSaved={invalidateSettings}
                  />
                ))}
              </div>
            ) : null}
          </Tabs.Panel>
        ) : null}

        {canReadSettings ? (
          <Tabs.Panel id="routes" className="mt-4 flex flex-col gap-3">
            {settingsQuery.isLoading ? (
              <div className="flex items-center justify-center gap-2 py-10 text-xs text-muted">
                <Spinner size="sm" />
                <span>正在加载场景模型路由…</span>
              </div>
            ) : settingsQuery.isError ? (
              <Alert status="danger">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title className="text-xs">
                    {formatAiErrorMessage(settingsQuery.error, '加载场景模型路由失败')}
                  </Alert.Title>
                </Alert.Content>
              </Alert>
            ) : settings ? (
              AI_SCENE_ORDER.map((scene) => {
                const route = routesByScene.get(scene)
                if (!route) {
                  return null
                }
                return (
                  <TenantSceneRouteCard
                    key={scene}
                    route={route}
                    availableModels={settings.available_models}
                    configuredTenantKeyProviders={configuredTenantKeyProviders}
                    scenePrompts={promptsByScene.get(scene) ?? []}
                    canEdit={canEditSettings}
                    onSaved={invalidateSettings}
                  />
                )
              })
            ) : null}
          </Tabs.Panel>
        ) : null}

        {canReadSettings ? (
          <Tabs.Panel id="prompts" className="mt-4 flex flex-col gap-3">
            <Alert status="default">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title className="text-xs">
                  提示词版本随代码发布并经安全评审，此处仅供只读查阅；如需切换版本请在「场景模型路由」页签选择。
                </Alert.Title>
              </Alert.Content>
            </Alert>
            {settingsQuery.isLoading ? (
              <div className="flex items-center justify-center gap-2 py-10 text-xs text-muted">
                <Spinner size="sm" />
                <span>正在加载提示词版本清单…</span>
              </div>
            ) : (
              AI_SCENE_ORDER.map((scene) => {
                const list = promptsByScene.get(scene) ?? []
                const activeVersion = selectedPromptVersions[scene] ?? list[0]?.version ?? ''
                const detail = list.find((p) => p.version === activeVersion) ?? list[0] ?? null
                return (
                  <Card
                    key={scene}
                    data-testid={`tenant-prompt-card-${scene}`}
                    className="flex flex-col gap-2.5 rounded-lg border border-separator bg-surface p-4"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <BookOpen className="size-4 text-accent" aria-hidden="true" />
                        <h2 className="text-sm font-semibold text-foreground">{AI_SCENE_META[scene].title}</h2>
                      </div>
                      <div className="flex flex-wrap gap-1.5">
                        {list.map((p) => (
                          <Button
                            key={p.version}
                            type="button"
                            size="sm"
                            variant={detail?.version === p.version ? 'primary' : 'outline'}
                            onPress={() => {
                              setSelectedPromptVersions((prev) => ({ ...prev, [scene]: p.version }))
                            }}
                          >
                            {p.version}
                            {p.is_default ? '（默认）' : ''}
                          </Button>
                        ))}
                      </div>
                    </div>
                    {detail ? (
                      <>
                        <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted">
                          <span>{detail.title}</span>
                          <span className="tabular-nums">发布日期：{detail.released_at}</span>
                        </div>
                        <pre className="max-h-60 overflow-auto overscroll-contain rounded-md border border-separator bg-surface-secondary p-3 font-mono text-xs leading-relaxed whitespace-pre-wrap text-foreground">
                          {detail.instructions}
                        </pre>
                      </>
                    ) : (
                      <p className="text-xs text-muted">暂无已登记提示词版本</p>
                    )}
                  </Card>
                )
              })
            )}
          </Tabs.Panel>
        ) : null}

        {canReadUsage ? (
          <Tabs.Panel id="usage" className="mt-4 flex flex-col gap-4">
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-separator bg-surface p-3 shadow-surface">
              <div className="flex items-center gap-2">
                <label htmlFor="tenant-ai-usage-month" className="text-xs font-medium text-muted">
                  统计月份
                </label>
                <ProMonthPicker
                  id="tenant-ai-usage-month"
                  aria-label="统计月份"
                  value={usageMonth}
                  onChange={(nextMonth) => {
                    setUsageMonth(nextMonth)
                  }}
                />
              </div>
              <span className="text-xs text-muted">统计口径：Asia/Shanghai 自然月</span>
            </div>

            {usageQuery.isLoading ? (
              <div className="flex items-center justify-center gap-2 py-10 text-xs text-muted">
                <Spinner size="sm" />
                <span>正在汇总月度用量与额度…</span>
              </div>
            ) : usageQuery.isError ? (
              <Alert status="danger">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title className="text-xs">
                    {formatAiErrorMessage(usageQuery.error, '加载租户月度 AI 用量失败')}
                  </Alert.Title>
                </Alert.Content>
              </Alert>
            ) : usage ? (
              <>
                {/* 平台月度额度进度条 */}
                <Card
                  data-testid="tenant-ai-quota-card"
                  className="flex flex-col gap-3 rounded-lg border border-separator bg-surface p-4"
                >
                  <ProgressBar
                    value={quotaPercent}
                    color={resolveQuotaColor(quotaPercent)}
                    aria-label="本月平台 AI 额度使用进度"
                  >
                    <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 text-xs">
                      <Label className="font-semibold text-foreground">本月平台额度使用进度</Label>
                      <span className="text-muted tabular-nums">
                        已占 {formatNumber(consumedTokens)} / 上限 {formatNumber(usage.quota_tokens)} Token（
                        {formatNumber(quotaPercent)}%）
                      </span>
                    </div>
                    <ProgressBar.Track>
                      <ProgressBar.Fill />
                    </ProgressBar.Track>
                  </ProgressBar>

                  <div className="grid grid-cols-2 gap-3 pt-1 @xl:grid-cols-3 @4xl:grid-cols-5">
                    <div className="flex flex-col">
                      <span className="text-xs text-muted">套餐月度额度</span>
                      <span className="text-base font-semibold text-foreground tabular-nums">
                        {formatNumber(usage.quota_tokens)}
                      </span>
                    </div>
                    <div className="flex flex-col">
                      <span className="text-xs text-muted">本月已用</span>
                      <span className="text-base font-semibold text-foreground tabular-nums">
                        {formatNumber(usage.used_tokens)}
                      </span>
                    </div>
                    <div className="flex flex-col">
                      <span className="text-xs text-muted">预留中</span>
                      <span className="text-base font-semibold text-foreground tabular-nums">
                        {formatNumber(usage.reserved_tokens)}
                      </span>
                    </div>
                    <div className="flex flex-col">
                      <span className="text-xs text-muted">剩余可用</span>
                      <span className="text-base font-semibold text-foreground tabular-nums">
                        {formatNumber(usage.remaining_tokens)}
                      </span>
                    </div>
                    <div className="flex flex-col">
                      <span className="text-xs text-muted">平台额度费用</span>
                      <span className="text-base font-semibold text-foreground tabular-nums">
                        {formatCnyAmount(usage.used_cost_cny)}
                      </span>
                    </div>
                  </div>
                </Card>

                {/* 平台额度 vs 本租户密钥分列统计 */}
                <div className="grid grid-cols-1 gap-4 @3xl:grid-cols-2">
                  <Card
                    data-testid="tenant-ai-usage-platform-bucket"
                    className="flex min-w-0 flex-col gap-2 rounded-lg border border-separator bg-surface p-4"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <h2 className="text-sm font-semibold text-foreground">平台额度口径</h2>
                      <ProChip tone="accent">计入月度套餐额度</ProChip>
                    </div>
                    <div className="grid grid-cols-1 gap-2 text-xs sm:grid-cols-3">
                      <div>
                        <span className="block text-muted">总 Token</span>
                        <span className="font-semibold tabular-nums">
                          {formatNumber(usage.platform_key.total_tokens)}
                        </span>
                      </div>
                      <div>
                        <span className="block text-muted">调用 / 备切 / 失败</span>
                        <span className="font-semibold tabular-nums">
                          {formatNumber(usage.platform_key.call_count)} /{' '}
                          {formatNumber(usage.platform_key.fallback_count)} /{' '}
                          {formatNumber(usage.platform_key.failed_count)}
                        </span>
                      </div>
                      <div>
                        <span className="block text-muted">费用</span>
                        <span className="font-semibold tabular-nums">
                          {formatCnyAmount(usage.platform_key.cost_cny)}
                        </span>
                      </div>
                    </div>
                  </Card>

                  <Card
                    data-testid="tenant-ai-usage-tenant-bucket"
                    className="flex min-w-0 flex-col gap-2 rounded-lg border border-separator bg-surface p-4"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <h2 className="text-sm font-semibold text-foreground">本租户自有密钥口径</h2>
                      <ProChip tone="success">不扣平台额度</ProChip>
                    </div>
                    <div className="grid grid-cols-1 gap-2 text-xs sm:grid-cols-3">
                      <div>
                        <span className="block text-muted">总 Token</span>
                        <span className="font-semibold tabular-nums">
                          {formatNumber(usage.tenant_key.total_tokens)}
                        </span>
                      </div>
                      <div>
                        <span className="block text-muted">调用 / 备切 / 失败</span>
                        <span className="font-semibold tabular-nums">
                          {formatNumber(usage.tenant_key.call_count)} / {formatNumber(usage.tenant_key.fallback_count)}{' '}
                          / {formatNumber(usage.tenant_key.failed_count)}
                        </span>
                      </div>
                      <div>
                        <span className="block text-muted">折算费用</span>
                        <span className="font-semibold tabular-nums">{formatCnyAmount(usage.tenant_key.cost_cny)}</span>
                      </div>
                    </div>
                  </Card>
                </div>

                {/* 按场景 / 模型 / 日期明细表 */}
                <div className="grid grid-cols-1 gap-4 @4xl:grid-cols-2">
                  <Card className="min-w-0 rounded-lg border border-separator bg-surface p-4">
                    <h2 className="mb-2.5 text-sm font-semibold text-foreground">按场景统计</h2>
                    {usage.by_scene.length === 0 ? (
                      <p className="py-4 text-center text-xs text-muted">本月暂无调用记录</p>
                    ) : (
                      <div className="overflow-x-auto">
                        <table className="w-full border-collapse text-left text-xs">
                          <thead>
                            <tr className="border-b border-separator bg-surface-secondary text-foreground">
                              <th className="px-2 py-1.5 font-semibold whitespace-nowrap">场景</th>
                              <th className="px-2 py-1.5 font-semibold whitespace-nowrap">Token</th>
                              <th className="px-2 py-1.5 font-semibold whitespace-nowrap">调用 / 备切</th>
                              <th className="px-2 py-1.5 font-semibold whitespace-nowrap">费用</th>
                            </tr>
                          </thead>
                          <tbody>
                            {usage.by_scene.map((item) => (
                              <tr
                                key={item.scene}
                                className="border-b border-separator transition-colors last:border-b-0 hover:bg-surface-secondary motion-reduce:transition-none"
                              >
                                <td className="px-2 py-1.5">{AI_SCENE_META[item.scene].title}</td>
                                <td className="px-2 py-1.5 tabular-nums">{formatNumber(item.total_tokens)}</td>
                                <td className="px-2 py-1.5 tabular-nums">
                                  {formatNumber(item.call_count)} / {formatNumber(item.fallback_count)}
                                </td>
                                <td className="px-2 py-1.5 tabular-nums">{formatCnyAmount(item.cost_cny)}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}
                  </Card>

                  <Card className="min-w-0 rounded-lg border border-separator bg-surface p-4">
                    <h2 className="mb-2.5 text-sm font-semibold text-foreground">按模型统计</h2>
                    {usage.by_model.length === 0 ? (
                      <p className="py-4 text-center text-xs text-muted">本月暂无调用记录</p>
                    ) : (
                      <div className="overflow-x-auto">
                        <table className="w-full border-collapse text-left text-xs">
                          <thead>
                            <tr className="border-b border-separator bg-surface-secondary text-foreground">
                              <th className="px-2 py-1.5 font-semibold whitespace-nowrap">供应商 / 模型</th>
                              <th className="px-2 py-1.5 font-semibold whitespace-nowrap">Token</th>
                              <th className="px-2 py-1.5 font-semibold whitespace-nowrap">调用 / 备切</th>
                              <th className="px-2 py-1.5 font-semibold whitespace-nowrap">费用</th>
                            </tr>
                          </thead>
                          <tbody>
                            {usage.by_model.map((item) => (
                              <tr
                                key={`${item.provider_code}:${item.model_name}`}
                                className="border-b border-separator transition-colors last:border-b-0 hover:bg-surface-secondary motion-reduce:transition-none"
                              >
                                <td className="px-2 py-1.5">
                                  <span className="font-mono">{item.model_name}</span>
                                  <span className="ml-1 text-muted">({AI_PROVIDER_LABELS[item.provider_code]})</span>
                                </td>
                                <td className="px-2 py-1.5 tabular-nums">{formatNumber(item.total_tokens)}</td>
                                <td className="px-2 py-1.5 tabular-nums">
                                  {formatNumber(item.call_count)} / {formatNumber(item.fallback_count)}
                                </td>
                                <td className="px-2 py-1.5 tabular-nums">{formatCnyAmount(item.cost_cny)}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}
                  </Card>
                </div>

                <Card className="rounded-lg border border-separator bg-surface p-4">
                  <h2 className="mb-2.5 text-sm font-semibold text-foreground">按日期明细</h2>
                  {usage.by_day.length === 0 ? (
                    <p className="py-4 text-center text-xs text-muted">本月暂无按日明细</p>
                  ) : (
                    <div className="overflow-x-auto">
                      <table className="w-full min-w-[540px] border-collapse text-left text-xs">
                        <thead>
                          <tr className="border-b border-separator bg-surface-secondary text-foreground">
                            <th className="px-2 py-1.5 font-semibold whitespace-nowrap">日期</th>
                            <th className="px-2 py-1.5 font-semibold whitespace-nowrap">密钥口径</th>
                            <th className="px-2 py-1.5 font-semibold whitespace-nowrap">Token</th>
                            <th className="px-2 py-1.5 font-semibold whitespace-nowrap">调用 / 备切 / 失败</th>
                            <th className="px-2 py-1.5 font-semibold whitespace-nowrap">费用</th>
                          </tr>
                        </thead>
                        <tbody>
                          {usage.by_day.map((item) => (
                            <tr
                              key={`${item.day}:${item.key_source}`}
                              className="border-b border-separator transition-colors last:border-b-0 hover:bg-surface-secondary motion-reduce:transition-none"
                            >
                              <td className="px-2 py-1.5 whitespace-nowrap tabular-nums">{item.day}</td>
                              <td className="px-2 py-1.5 whitespace-nowrap">
                                <ProChip tone={item.key_source === AiKeySource.tenant ? 'success' : 'accent'}>
                                  {item.key_source === AiKeySource.tenant ? '本租户密钥' : '平台额度'}
                                </ProChip>
                              </td>
                              <td className="px-2 py-1.5 whitespace-nowrap tabular-nums">
                                {formatNumber(item.total_tokens)}
                              </td>
                              <td className="px-2 py-1.5 whitespace-nowrap tabular-nums">
                                {formatNumber(item.call_count)} / {formatNumber(item.fallback_count)} /{' '}
                                {formatNumber(item.failed_count)}
                              </td>
                              <td className="px-2 py-1.5 whitespace-nowrap tabular-nums">
                                {formatCnyAmount(item.cost_cny)}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </Card>
              </>
            ) : null}
          </Tabs.Panel>
        ) : null}
      </Tabs>
    </div>
  )
}
