import { Alert, Button, Card, CloseButton, Input, InputGroup, Modal, Spinner, Switch, Tabs } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { BookOpen, KeyRound, Plus, RefreshCw, ShieldCheck, Sparkles, Wifi } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  type AiPromptVersionItem,
  type AiProviderCode,
  type AiScene,
  ErrorCode,
  type PlatformAiModelItem,
  type PlatformAiProviderItem,
  type PlatformAiSceneRouteItem,
  SessionType,
  type TestAiConnectionResponse,
} from '@/api/generated/model'
import { hasPermission } from '@/components/common/Can'
import { ProChip, ProRowActions, ProStatusDot } from '@/components/common/ProChip'
import { ProMonthPicker } from '@/components/common/ProDateTimePicker'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import {
  AI_PERMISSIONS,
  AI_PROVIDER_LABELS,
  AI_SCENE_META,
  AI_SCENE_ORDER,
  CONNECTION_TEST_RESULT_META,
  formatAiErrorMessage,
  formatCnyAmount,
  getCurrentShanghaiMonth,
  routePromptOption,
} from '@/features/ai/constants'
import {
  getListPlatformAiProvidersQueryKey,
  getListPlatformAiSceneRoutesQueryKey,
  useCreatePlatformAiModel,
  usePlatformAiPromptVersionsQuery,
  usePlatformAiProvidersQuery,
  usePlatformAiSceneRoutesQuery,
  usePlatformAiUsageQuery,
  useTestPlatformAiProvider,
  useUpdatePlatformAiModel,
  useUpdatePlatformAiProvider,
  useUpdatePlatformAiSceneRoute,
} from '@/features/ai/hooks'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatDateTimeMinute, formatNumber } from '@/lib/format'
import type { SessionManager } from '@/lib/session-manager'

export interface PlatformAiProvidersPageProps {
  sessionManager: SessionManager
}

interface ProviderCardDraft {
  enabled: boolean
  apiKeyInput: string
  devBaseUrlInput: string
  testModelId: string
  testResult: TestAiConnectionResponse | null
  errorMessage: string | null
  successMessage: string | null
  versionConflict: boolean
}

interface RouteRowDraft {
  primaryModelId: string
  backupModelId: string
  promptVersion: string
  errorMessage: string | null
  successMessage: string | null
  versionConflict: boolean
}

interface ModelModalState {
  mode: 'create' | 'edit'
  modelId?: string
  providerCode: AiProviderCode
  modelName: string
  displayName: string
  inputPrice: string
  outputPrice: string
  enabled: boolean
  expectedVersion: number
}

function formatPricePerMillion(value: string): string {
  const num = Number(value)
  if (Number.isNaN(num)) {
    return EMPTY_DISPLAY
  }
  return `¥${formatNumber(num, { minimumFractionDigits: 2, maximumFractionDigits: 4 })}`
}

function PlatformProviderCard({
  provider,
  canEdit,
  onSaved,
}: {
  provider: PlatformAiProviderItem
  canEdit: boolean
  onSaved: () => Promise<void>
}) {
  const updateProviderMutation = useUpdatePlatformAiProvider({ mutation: { gcTime: 0 } })
  const testProviderMutation = useTestPlatformAiProvider()
  const resetUpdateProvider = updateProviderMutation.reset

  useEffect(() => {
    return () => {
      resetUpdateProvider()
    }
  }, [resetUpdateProvider])

  const models = provider.models ?? []
  const defaultTestModelId = models[0]?.model_id ?? ''

  const [draft, setDraft] = useState<ProviderCardDraft>({
    enabled: provider.enabled,
    apiKeyInput: '',
    devBaseUrlInput: provider.dev_base_url ?? '',
    testModelId: defaultTestModelId,
    testResult: null,
    errorMessage: null,
    successMessage: null,
    versionConflict: false,
  })
  const [syncedVersion, setSyncedVersion] = useState(provider.version)

  if (syncedVersion !== provider.version) {
    setSyncedVersion(provider.version)
    setDraft((prev) => ({
      ...prev,
      enabled: provider.enabled,
      devBaseUrlInput: provider.dev_base_url ?? '',
      testModelId: prev.testModelId || defaultTestModelId,
      versionConflict: false,
    }))
  }

  const effectiveTestModelId = models.some((m) => m.model_id === draft.testModelId)
    ? draft.testModelId
    : defaultTestModelId

  const handleSave = async (clearKey: boolean) => {
    setDraft((prev) => ({ ...prev, errorMessage: null, successMessage: null, versionConflict: false }))
    const trimmedKey = draft.apiKeyInput.trim()
    try {
      await updateProviderMutation.mutateAsync({
        providerCode: provider.provider_code,
        data: {
          enabled: draft.enabled,
          api_key: clearKey ? null : trimmedKey ? trimmedKey : null,
          clear_api_key: clearKey,
          dev_base_url: provider.dev_only ? draft.devBaseUrlInput.trim() || null : undefined,
          expected_version: provider.version,
        },
      })
      setDraft((prev) => ({
        ...prev,
        apiKeyInput: '',
        successMessage: clearKey ? '已清除平台 API 密钥' : '已保存供应商配置',
      }))
      await onSaved()
    } catch (err) {
      if (isGloballyHandledClientError(err)) {
        return
      }
      const isConflict = err instanceof ApiError && err.code === ErrorCode.OBJECT_VERSION_CONFLICT
      setDraft((prev) => ({
        ...prev,
        versionConflict: isConflict,
        errorMessage: formatAiErrorMessage(err, '保存供应商配置失败，请稍后重试'),
      }))
    } finally {
      updateProviderMutation.reset()
    }
  }

  const handleTestConnection = async () => {
    if (!effectiveTestModelId) {
      setDraft((prev) => ({ ...prev, errorMessage: '请先为该供应商登记至少一个模型后再测试连接' }))
      return
    }
    setDraft((prev) => ({ ...prev, errorMessage: null, successMessage: null, testResult: null }))
    try {
      const resp = await testProviderMutation.mutateAsync({
        providerCode: provider.provider_code,
        data: { model_id: effectiveTestModelId },
      })
      if (resp.status === 200) {
        setDraft((prev) => ({ ...prev, testResult: resp.data }))
      }
    } catch (err) {
      if (isGloballyHandledClientError(err)) {
        return
      }
      setDraft((prev) => ({
        ...prev,
        errorMessage: formatAiErrorMessage(err, '连接测试失败，请稍后重试'),
      }))
    }
  }

  const testResultMeta = draft.testResult ? CONNECTION_TEST_RESULT_META[draft.testResult.result_kind] : null

  return (
    <Card
      data-testid={`platform-ai-provider-card-${provider.provider_code}`}
      className="flex flex-col gap-3 rounded-lg border border-separator bg-surface p-4"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="flex flex-col gap-1">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-sm font-semibold text-foreground">{provider.name}</h2>
            <ProChip tone={provider.dev_only ? 'warning' : 'accent'}>{provider.provider_code}</ProChip>
            {provider.dev_only ? <ProChip tone="warning">仅开发环境</ProChip> : null}
          </div>
          <p className="text-xs text-muted tabular-nums">
            版本 v{formatNumber(provider.version)}
            {provider.updated_at ? ` · 更新于 ${formatDateTimeMinute(provider.updated_at)}` : ' · 尚未配置'}
          </p>
        </div>

        <Switch
          aria-label={`启用供应商 ${provider.name}`}
          isSelected={draft.enabled}
          isDisabled={!canEdit || updateProviderMutation.isPending}
          onChange={(selected) => {
            setDraft((prev) => ({ ...prev, enabled: selected }))
          }}
        >
          <Switch.Content className="inline-flex items-center gap-2 text-xs text-foreground">
            <Switch.Control>
              <Switch.Thumb />
            </Switch.Control>
            <span>{draft.enabled ? '已启用' : '已停用'}</span>
          </Switch.Content>
        </Switch>
      </div>

      {/* 核准固定接口地址（只读）或开发测试模型地址（仅 dev_only） */}
      <div className="flex flex-col gap-1">
        <span className="text-xs font-medium text-muted">
          {provider.dev_only ? '开发测试接口地址（仅允许 https:// 或回环 http://）' : '核准固定接口地址（只读）'}
        </span>
        {provider.dev_only ? (
          <Input
            type="url"
            fullWidth
            aria-label={`${provider.name}接口地址`}
            data-testid={`provider-dev-url-${provider.provider_code}`}
            value={draft.devBaseUrlInput}
            disabled={!canEdit}
            onChange={(e) => {
              setDraft((prev) => ({ ...prev, devBaseUrlInput: e.target.value }))
            }}
            placeholder="http://127.0.0.1:19100/v1"
            className="font-mono text-xs"
          />
        ) : (
          <div className="flex items-center gap-1.5 rounded-md border border-separator bg-surface-secondary px-2.5 py-1.5 font-mono text-xs text-muted">
            <ShieldCheck className="size-3.5 shrink-0 text-accent" aria-hidden="true" />
            <span className="truncate">{provider.fixed_base_url ?? EMPTY_DISPLAY}</span>
          </div>
        )}
      </div>

      {/* 密钥状态与更换/清除 */}
      <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface-secondary p-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="inline-flex items-center gap-1.5 text-xs font-medium text-foreground">
            <KeyRound className="size-3.5 text-muted" aria-hidden="true" />
            平台 API 密钥
          </span>
          <ProChip tone={provider.key.configured ? 'success' : 'default'}>
            {provider.key.configured ? `已配置 ••••${provider.key.last4 ?? '****'}` : '未配置'}
          </ProChip>
        </div>

        {canEdit ? (
          <div className="flex flex-col gap-2">
            <Input
              type="password"
              fullWidth
              autoComplete="new-password"
              aria-label={`更换 ${provider.name} 平台密钥`}
              data-testid={`provider-key-input-${provider.provider_code}`}
              value={draft.apiKeyInput}
              onChange={(e) => {
                setDraft((prev) => ({ ...prev, apiKeyInput: e.target.value }))
              }}
              placeholder={
                provider.key.configured ? '输入新密钥以更换（留空则保留原密钥）' : '输入平台 API 密钥（至少 12 位）'
              }
              className="text-xs"
            />
            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                variant="primary"
                data-testid={`provider-save-btn-${provider.provider_code}`}
                isPending={updateProviderMutation.isPending}
                onPress={() => {
                  void handleSave(false)
                }}
              >
                保存配置
              </Button>
              {provider.key.configured ? (
                <Button
                  type="button"
                  variant="outline"
                  data-testid={`provider-clear-key-btn-${provider.provider_code}`}
                  isDisabled={updateProviderMutation.isPending}
                  onPress={() => {
                    void handleSave(true)
                  }}
                >
                  清除密钥
                </Button>
              ) : null}
            </div>
          </div>
        ) : null}
      </div>

      {/* 安全测试连接（仅展示结果标签与耗时，不回显上游响应正文） */}
      {canEdit ? (
        <div className="flex flex-wrap items-center gap-2 border-t border-separator pt-2.5">
          <ProSelect
            aria-label={`选择 ${provider.name} 测试模型`}
            data-testid={`provider-test-model-${provider.provider_code}`}
            value={effectiveTestModelId}
            disabled={models.length === 0}
            placeholder="暂无已登记模型"
            className="min-w-[140px] flex-1"
            onChange={(nextValue) => {
              setDraft((prev) => ({ ...prev, testModelId: nextValue }))
            }}
            options={
              models.length === 0
                ? [{ value: '', label: '暂无已登记模型' }]
                : models.map((m) => ({
                    value: m.model_id,
                    label: `${m.display_name}（${m.model_name}）`,
                  }))
            }
          />
          <Button
            type="button"
            variant="outline"
            data-testid={`provider-test-btn-${provider.provider_code}`}
            isDisabled={!effectiveTestModelId}
            isPending={testProviderMutation.isPending}
            onPress={() => {
              void handleTestConnection()
            }}
          >
            <Wifi className="size-3.5" aria-hidden="true" />
            测试连接
          </Button>
        </div>
      ) : null}

      {testResultMeta && draft.testResult ? (
        <div
          data-testid={`provider-test-result-${provider.provider_code}`}
          className="flex items-center justify-between rounded-md border border-separator bg-surface-secondary px-2.5 py-1.5 text-xs"
        >
          <ProChip tone={testResultMeta.tone}>{testResultMeta.label}</ProChip>
          <span className="text-muted tabular-nums">耗时 {formatNumber(draft.testResult.latency_ms)} ms</span>
        </div>
      ) : null}

      {draft.successMessage ? (
        <Alert status="success" role="status">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title className="text-xs">{draft.successMessage}</Alert.Title>
          </Alert.Content>
          <CloseButton
            aria-label="关闭成功提示"
            onPress={() => {
              setDraft((prev) => ({ ...prev, successMessage: null }))
            }}
          />
        </Alert>
      ) : null}

      {draft.errorMessage ? (
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title className="text-xs">{draft.errorMessage}</Alert.Title>
            {draft.versionConflict ? (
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
              setDraft((prev) => ({ ...prev, errorMessage: null, versionConflict: false }))
            }}
          />
        </Alert>
      ) : null}
    </Card>
  )
}

function PlatformSceneRouteRow({
  route,
  allModels,
  enabledProviderCodes,
  scenePrompts,
  canEdit,
  onOpenPrompts,
  onSaved,
}: {
  route: PlatformAiSceneRouteItem
  allModels: readonly PlatformAiModelItem[]
  enabledProviderCodes: ReadonlySet<AiProviderCode>
  scenePrompts: readonly AiPromptVersionItem[]
  canEdit: boolean
  onOpenPrompts: (scene: AiScene) => void
  onSaved: () => Promise<void>
}) {
  const updateRouteMutation = useUpdatePlatformAiSceneRoute()
  const sceneMeta = AI_SCENE_META[route.scene]

  const selectableModels = useMemo(
    () =>
      allModels.filter(
        (m) =>
          (m.enabled && enabledProviderCodes.has(m.provider_code)) ||
          m.model_id === route.primary_model_id ||
          m.model_id === route.backup_model_id,
      ),
    [allModels, enabledProviderCodes, route.backup_model_id, route.primary_model_id],
  )

  const [draft, setDraft] = useState<RouteRowDraft>({
    primaryModelId: route.primary_model_id ?? '',
    backupModelId: route.backup_model_id ?? '',
    promptVersion: route.prompt_version,
    errorMessage: null,
    successMessage: null,
    versionConflict: false,
  })
  const [syncedVersion, setSyncedVersion] = useState(route.version)

  if (syncedVersion !== route.version) {
    setSyncedVersion(route.version)
    setDraft((prev) => ({
      ...prev,
      primaryModelId: route.primary_model_id ?? '',
      backupModelId: route.backup_model_id ?? '',
      promptVersion: route.prompt_version,
      errorMessage: null,
      versionConflict: false,
    }))
  }

  const handleSave = async () => {
    if (!draft.primaryModelId) {
      setDraft((prev) => ({ ...prev, errorMessage: '请选择主用模型' }))
      return
    }
    if (draft.backupModelId && draft.backupModelId === draft.primaryModelId) {
      setDraft((prev) => ({ ...prev, errorMessage: '备用模型不能与主用模型相同' }))
      return
    }
    setDraft((prev) => ({ ...prev, errorMessage: null, successMessage: null, versionConflict: false }))
    try {
      await updateRouteMutation.mutateAsync({
        scene: route.scene,
        data: {
          primary_model_id: draft.primaryModelId,
          backup_model_id: draft.backupModelId || null,
          prompt_version: draft.promptVersion,
          expected_version: route.version,
        },
      })
      setDraft((prev) => ({ ...prev, successMessage: '已保存默认路由' }))
      await onSaved()
    } catch (err) {
      if (isGloballyHandledClientError(err)) {
        return
      }
      const isConflict = err instanceof ApiError && err.code === ErrorCode.OBJECT_VERSION_CONFLICT
      setDraft((prev) => ({
        ...prev,
        versionConflict: isConflict,
        errorMessage: formatAiErrorMessage(err, '保存场景默认路由失败，请稍后重试'),
      }))
    }
  }

  return (
    <Card
      data-testid={`platform-scene-route-${route.scene}`}
      className="flex flex-col gap-3 rounded-lg border border-separator bg-surface p-4"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <div className="flex items-center gap-2">
            <h2 className="text-sm font-semibold text-foreground">{sceneMeta.title}</h2>
            <ProChip tone={route.configured ? 'success' : 'warning'}>{route.configured ? '已配置' : '未配置'}</ProChip>
          </div>
          <p className="mt-0.5 text-xs text-muted">{sceneMeta.description}</p>
        </div>
        <Button
          type="button"
          variant="outline"
          data-testid={`platform-view-prompt-${route.scene}`}
          onPress={() => {
            onOpenPrompts(route.scene)
          }}
        >
          <BookOpen className="size-3.5" aria-hidden="true" />
          查看提示词
        </Button>
      </div>

      <div className="grid grid-cols-1 gap-3 @lg:grid-cols-2 @4xl:grid-cols-4">
        <div className="flex flex-col gap-1">
          <label htmlFor={`platform-primary-${route.scene}`} className="text-xs font-medium text-muted">
            主用模型
          </label>
          <ProSelect
            id={`platform-primary-${route.scene}`}
            aria-label="主用模型"
            data-testid={`platform-route-primary-${route.scene}`}
            placeholder="请选择主用模型"
            value={draft.primaryModelId}
            disabled={!canEdit}
            onChange={(nextValue) => {
              setDraft((prev) => ({ ...prev, primaryModelId: nextValue }))
            }}
            options={selectableModels.map((m) => ({
              value: m.model_id,
              label: `${m.display_name}（${m.provider_code}）`,
            }))}
          />
        </div>

        <div className="flex flex-col gap-1">
          <label htmlFor={`platform-backup-${route.scene}`} className="text-xs font-medium text-muted">
            备用模型（可选）
          </label>
          <ProSelect
            id={`platform-backup-${route.scene}`}
            aria-label="备用模型（可选）"
            data-testid={`platform-route-backup-${route.scene}`}
            value={draft.backupModelId}
            disabled={!canEdit}
            onChange={(nextValue) => {
              setDraft((prev) => ({ ...prev, backupModelId: nextValue }))
            }}
            options={[
              { value: '', label: '不设置备用模型' },
              ...selectableModels
                .filter((m) => m.model_id !== draft.primaryModelId)
                .map((m) => ({
                  value: m.model_id,
                  label: `${m.display_name}（${m.provider_code}）`,
                })),
            ]}
          />
        </div>

        <div className="flex flex-col gap-1">
          <label htmlFor={`platform-prompt-${route.scene}`} className="text-xs font-medium text-muted">
            提示词版本
          </label>
          <ProSelect
            id={`platform-prompt-${route.scene}`}
            aria-label="提示词版本"
            data-testid={`platform-route-prompt-${route.scene}`}
            value={draft.promptVersion}
            disabled={!canEdit}
            onChange={(nextValue) => {
              setDraft((prev) => ({ ...prev, promptVersion: nextValue }))
            }}
            options={
              scenePrompts.length === 0
                ? [{ value: draft.promptVersion, label: draft.promptVersion }]
                : scenePrompts.map(routePromptOption)
            }
          />
        </div>

        <div className="flex flex-wrap items-end justify-between gap-2">
          <span className="text-xs text-muted tabular-nums">v{formatNumber(route.version)}</span>
          {canEdit ? (
            <Button
              type="button"
              variant="primary"
              data-testid={`platform-route-save-${route.scene}`}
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

      {draft.successMessage ? (
        <Alert status="success" role="status">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title className="text-xs">{draft.successMessage}</Alert.Title>
          </Alert.Content>
        </Alert>
      ) : null}

      {draft.errorMessage ? (
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title className="text-xs">{draft.errorMessage}</Alert.Title>
            {draft.versionConflict ? (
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

export function PlatformAiProvidersPage({ sessionManager }: PlatformAiProvidersPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const isPlatformSession = useStore(
    sessionManager.store,
    (state) => state.session?.session_type === SessionType.platform,
  )
  const canEdit = hasPermission(permissions, AI_PERMISSIONS.platformEdit)

  const [activeTab, setActiveTab] = useState<'providers' | 'routes' | 'usage'>('providers')
  const [usageMonth, setUsageMonth] = useState<string>(() => getCurrentShanghaiMonth())
  const [modelModal, setModelModal] = useState<ModelModalState | null>(null)
  const [modelModalError, setModelModalError] = useState<string | null>(null)
  const [promptModalScene, setPromptModalScene] = useState<AiScene | null>(null)
  const [selectedPromptVersion, setSelectedPromptVersion] = useState<string>('')

  const providersQuery = usePlatformAiProvidersQuery({ enabled: isPlatformSession })
  const routesQuery = usePlatformAiSceneRoutesQuery({ enabled: isPlatformSession })
  const promptsQuery = usePlatformAiPromptVersionsQuery({ enabled: isPlatformSession })
  const usageQuery = usePlatformAiUsageQuery(
    { month: usageMonth },
    { enabled: isPlatformSession && activeTab === 'usage' },
  )

  const createModelMutation = useCreatePlatformAiModel()
  const updateModelMutation = useUpdatePlatformAiModel()

  const providers = useMemo(
    () => (providersQuery.data?.status === 200 ? providersQuery.data.data.items : []),
    [providersQuery.data],
  )
  const allModels = useMemo<PlatformAiModelItem[]>(
    () => providers.flatMap((provider) => provider.models ?? []),
    [providers],
  )
  const enabledProviderCodes = useMemo(
    () => new Set(providers.filter((p) => p.enabled).map((p) => p.provider_code)),
    [providers],
  )
  const routesByScene = useMemo(() => {
    const map = new Map<AiScene, PlatformAiSceneRouteItem>()
    const routeItems = routesQuery.data?.status === 200 ? routesQuery.data.data.items : []
    for (const item of routeItems) {
      map.set(item.scene, item)
    }
    return map
  }, [routesQuery.data])

  const promptsByScene = useMemo(() => {
    const map = new Map<AiScene, AiPromptVersionItem[]>()
    const promptItems = promptsQuery.data?.status === 200 ? promptsQuery.data.data.items : []
    for (const item of promptItems) {
      const list = map.get(item.scene) ?? []
      list.push(item)
      map.set(item.scene, list)
    }
    return map
  }, [promptsQuery.data])

  const invalidateProvidersAndRoutes = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: getListPlatformAiProvidersQueryKey() }),
      queryClient.invalidateQueries({ queryKey: getListPlatformAiSceneRoutesQueryKey() }),
    ])
  }

  const openCreateModelModal = () => {
    const defaultProvider = providers[0]?.provider_code
    if (!defaultProvider) {
      return
    }
    setModelModalError(null)
    setModelModal({
      mode: 'create',
      providerCode: defaultProvider,
      modelName: '',
      displayName: '',
      inputPrice: '0',
      outputPrice: '0',
      enabled: true,
      expectedVersion: 1,
    })
  }

  const openEditModelModal = (model: PlatformAiModelItem) => {
    setModelModalError(null)
    setModelModal({
      mode: 'edit',
      modelId: model.model_id,
      providerCode: model.provider_code,
      modelName: model.model_name,
      displayName: model.display_name,
      inputPrice: model.input_price_per_million,
      outputPrice: model.output_price_per_million,
      enabled: model.enabled,
      expectedVersion: model.version,
    })
  }

  const handleSubmitModelModal = async () => {
    if (!modelModal) {
      return
    }
    setModelModalError(null)
    if (!modelModal.displayName.trim()) {
      setModelModalError('请填写模型中文展示名称')
      return
    }
    if (modelModal.mode === 'create' && !modelModal.modelName.trim()) {
      setModelModalError('请填写上游模型标识名')
      return
    }
    const normalizedInputPrice = modelModal.inputPrice.trim() || '0'
    const normalizedOutputPrice = modelModal.outputPrice.trim() || '0'
    const pricePattern = /^\d+(?:\.\d{1,4})?$/
    if (!pricePattern.test(normalizedInputPrice)) {
      setModelModalError('输入单价须为非负数字，最多保留 4 位小数')
      return
    }
    if (!pricePattern.test(normalizedOutputPrice)) {
      setModelModalError('输出单价须为非负数字，最多保留 4 位小数')
      return
    }
    try {
      if (modelModal.mode === 'create') {
        await createModelMutation.mutateAsync({
          providerCode: modelModal.providerCode,
          data: {
            model_name: modelModal.modelName.trim(),
            display_name: modelModal.displayName.trim(),
            input_price_per_million: normalizedInputPrice,
            output_price_per_million: normalizedOutputPrice,
            enabled: modelModal.enabled,
          },
        })
      } else if (modelModal.modelId) {
        await updateModelMutation.mutateAsync({
          modelId: modelModal.modelId,
          data: {
            display_name: modelModal.displayName.trim(),
            input_price_per_million: normalizedInputPrice,
            output_price_per_million: normalizedOutputPrice,
            enabled: modelModal.enabled,
            expected_version: modelModal.expectedVersion,
          },
        })
      }
      setModelModal(null)
      await invalidateProvidersAndRoutes()
    } catch (err) {
      if (isGloballyHandledClientError(err)) {
        return
      }
      setModelModalError(formatAiErrorMessage(err, '保存模型配置失败，请稍后重试'))
    }
  }

  const modelColumns = useMemo<readonly ProTableColumn<PlatformAiModelItem>[]>(
    () => [
      {
        id: 'provider_code',
        header: '核准供应商',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => <span className="text-xs text-foreground">{AI_PROVIDER_LABELS[row.provider_code]}</span>,
      },
      {
        id: 'model_name',
        header: '模型标识名',
        isRowHeader: true,
        cellClassName: 'whitespace-nowrap',
        cell: (row) => <span className="font-mono text-xs text-foreground">{row.model_name}</span>,
      },
      {
        id: 'display_name',
        header: '中文名称',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => <span className="text-xs font-medium text-foreground">{row.display_name}</span>,
      },
      {
        id: 'input_price_per_million',
        header: '输入单价（/百万 Token）',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (row) => (
          <span className="text-xs tabular-nums">{formatPricePerMillion(row.input_price_per_million)}</span>
        ),
      },
      {
        id: 'output_price_per_million',
        header: '输出单价（/百万 Token）',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (row) => (
          <span className="text-xs tabular-nums">{formatPricePerMillion(row.output_price_per_million)}</span>
        ),
      },
      {
        id: 'enabled',
        header: '状态',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => (
          <ProStatusDot tone={row.enabled ? 'success' : 'muted'} label={row.enabled ? '已启用' : '已停用'} />
        ),
      },
      {
        id: 'updated_at',
        header: '更新时间',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (row) => <span className="text-xs text-muted tabular-nums">{formatDateTimeMinute(row.updated_at)}</span>,
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (row) =>
          canEdit ? (
            <ProRowActions
              items={[
                {
                  key: 'edit',
                  label: '编辑',
                  onPress: () => {
                    openEditModelModal(row)
                  },
                },
              ]}
            />
          ) : (
            <span className="text-xs whitespace-nowrap text-muted">只读</span>
          ),
      },
    ],
    [canEdit],
  )

  const modalPrompts = promptModalScene ? (promptsByScene.get(promptModalScene) ?? []) : []
  const activePromptDetail = modalPrompts.find((p) => p.version === selectedPromptVersion) ?? modalPrompts[0] ?? null

  const usage = usageQuery.data?.status === 200 ? usageQuery.data.data : null

  return (
    <div data-testid="platform-ai-providers-page" className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2.5">
          <span
            aria-hidden="true"
            className="flex size-8 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
          >
            <Sparkles className="size-4" />
          </span>
          <div>
            <h1 className="text-base font-semibold text-foreground">AI 供应商与模型</h1>
            <p className="text-xs text-muted">
              仅支持平台核准清单内的国内合规供应商与固定接口地址；所有提示词版本随代码发布，页面仅提供只读查阅。
            </p>
          </div>
        </div>
        <Button
          type="button"
          variant="outline"
          onPress={() => {
            void invalidateProvidersAndRoutes()
            if (activeTab === 'usage') {
              void usageQuery.refetch()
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
          setActiveTab(String(key) as 'providers' | 'routes' | 'usage')
        }}
      >
        <Tabs.ListContainer>
          <Tabs.List aria-label="平台 AI 管理页签">
            <Tabs.Tab id="providers">
              供应商与模型
              <Tabs.Indicator />
            </Tabs.Tab>
            <Tabs.Tab id="routes">
              场景默认路由
              <Tabs.Indicator />
            </Tabs.Tab>
            <Tabs.Tab id="usage">
              月度用量统计
              <Tabs.Indicator />
            </Tabs.Tab>
          </Tabs.List>
        </Tabs.ListContainer>

        <Tabs.Panel id="providers" className="mt-4 flex flex-col gap-4">
          {providersQuery.isLoading ? (
            <div className="flex items-center justify-center gap-2 py-10 text-xs text-muted">
              <Spinner size="sm" />
              <span>正在加载核准供应商清单…</span>
            </div>
          ) : providersQuery.isError ? (
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title className="text-xs">
                  {formatAiErrorMessage(providersQuery.error, '加载平台供应商清单失败')}
                </Alert.Title>
              </Alert.Content>
            </Alert>
          ) : (
            <>
              <div className="grid grid-cols-1 gap-4 @3xl:grid-cols-2 @5xl:grid-cols-3">
                {providers.map((provider) => (
                  <PlatformProviderCard
                    key={provider.provider_code}
                    provider={provider}
                    canEdit={canEdit}
                    onSaved={invalidateProvidersAndRoutes}
                  />
                ))}
              </div>

              <ProTable
                title="平台已登记模型"
                description="停用正在被平台默认路由或租户场景路由引用的模型会被拦截，请先切换引用。"
                ariaLabel="平台 AI 模型列表"
                columns={modelColumns}
                data={allModels}
                getRowId={(row) => row.model_id}
                total={allModels.length}
                isLoading={providersQuery.isLoading}
                isFetching={providersQuery.isFetching}
                onRefresh={() => {
                  void invalidateProvidersAndRoutes()
                }}
                primaryActions={
                  canEdit ? (
                    <Button
                      type="button"
                      variant="primary"
                      data-testid="platform-add-model-btn"
                      isDisabled={providers.length === 0}
                      onPress={openCreateModelModal}
                    >
                      <Plus className="size-3.5" aria-hidden="true" />
                      新增模型
                    </Button>
                  ) : undefined
                }
                emptyState={<p className="py-6 text-center text-xs text-muted">暂无已登记模型</p>}
              />
            </>
          )}
        </Tabs.Panel>

        <Tabs.Panel id="routes" className="mt-4 flex flex-col gap-3">
          {routesQuery.isLoading ? (
            <div className="flex items-center justify-center gap-2 py-10 text-xs text-muted">
              <Spinner size="sm" />
              <span>正在加载各场景的默认路由…</span>
            </div>
          ) : routesQuery.isError ? (
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title className="text-xs">
                  {formatAiErrorMessage(routesQuery.error, '加载场景默认路由失败')}
                </Alert.Title>
              </Alert.Content>
            </Alert>
          ) : (
            AI_SCENE_ORDER.map((scene) => {
              const route = routesByScene.get(scene)
              if (!route) {
                return null
              }
              return (
                <PlatformSceneRouteRow
                  key={scene}
                  route={route}
                  allModels={allModels}
                  enabledProviderCodes={enabledProviderCodes}
                  scenePrompts={promptsByScene.get(scene) ?? []}
                  canEdit={canEdit}
                  onOpenPrompts={(targetScene) => {
                    const list = promptsByScene.get(targetScene) ?? []
                    setPromptModalScene(targetScene)
                    setSelectedPromptVersion(route.prompt_version || list[0]?.version || '')
                  }}
                  onSaved={invalidateProvidersAndRoutes}
                />
              )
            })
          )}
        </Tabs.Panel>

        <Tabs.Panel id="usage" className="mt-4 flex flex-col gap-4">
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-separator bg-surface p-3 shadow-surface">
            <div className="flex items-center gap-2">
              <label htmlFor="platform-ai-usage-month" className="text-xs font-medium text-muted">
                统计月份
              </label>
              <ProMonthPicker
                id="platform-ai-usage-month"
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
              <span>正在汇总月度 AI 用量…</span>
            </div>
          ) : usageQuery.isError ? (
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title className="text-xs">
                  {formatAiErrorMessage(usageQuery.error, '加载平台月度 AI 用量失败')}
                </Alert.Title>
              </Alert.Content>
            </Alert>
          ) : usage ? (
            <>
              <div className="grid grid-cols-1 gap-3 @lg:grid-cols-2 @4xl:grid-cols-4">
                <Card className="rounded-lg border border-separator bg-surface p-3.5">
                  <span className="text-xs text-muted">本月已用平台额度</span>
                  <span className="mt-1 text-xl font-semibold text-foreground tabular-nums">
                    {formatNumber(usage.total_used_tokens)}
                  </span>
                  <span className="text-xs text-muted">Token</span>
                </Card>
                <Card className="rounded-lg border border-separator bg-surface p-3.5">
                  <span className="text-xs text-muted">当前预留中</span>
                  <span className="mt-1 text-xl font-semibold text-foreground tabular-nums">
                    {formatNumber(usage.total_reserved_tokens)}
                  </span>
                  <span className="text-xs text-muted">Token（在途调用预占）</span>
                </Card>
                <Card className="rounded-lg border border-separator bg-surface p-3.5">
                  <span className="text-xs text-muted">本月总费用</span>
                  <span className="mt-1 text-xl font-semibold text-foreground tabular-nums">
                    {formatCnyAmount(usage.total_cost_cny)}
                  </span>
                  <span className="text-xs text-muted">按平台定价折算</span>
                </Card>
                <Card className="rounded-lg border border-separator bg-surface p-3.5">
                  <span className="text-xs text-muted">总调用 / 备切次数</span>
                  <span className="mt-1 text-xl font-semibold text-foreground tabular-nums">
                    {formatNumber(usage.total_calls)} / {formatNumber(usage.total_fallbacks)}
                  </span>
                  <span className="text-xs text-muted">次调用 / 次主备切换</span>
                </Card>
              </div>

              {/* 各租户明细表 */}
              <Card className="rounded-lg border border-separator bg-surface p-4">
                <h2 className="mb-3 text-sm font-semibold text-foreground">各租户额度与用量</h2>
                {usage.tenants.length === 0 ? (
                  <p className="py-4 text-center text-xs text-muted">本月暂无租户用量记录</p>
                ) : (
                  <div className="overflow-x-auto">
                    <table className="w-full min-w-[680px] border-collapse text-left text-xs">
                      <thead>
                        <tr className="border-b border-separator bg-surface-secondary text-muted">
                          <th className="px-2.5 py-2 font-semibold whitespace-nowrap text-foreground">租户名称</th>
                          <th className="px-2.5 py-2 font-semibold whitespace-nowrap text-foreground">月度额度</th>
                          <th className="px-2.5 py-2 font-semibold whitespace-nowrap text-foreground">已用平台额度</th>
                          <th className="px-2.5 py-2 font-semibold whitespace-nowrap text-foreground">预留中</th>
                          <th className="px-2.5 py-2 font-semibold whitespace-nowrap text-foreground">租户自有密钥</th>
                          <th className="px-2.5 py-2 font-semibold whitespace-nowrap text-foreground">调用 / 备切</th>
                          <th className="px-2.5 py-2 font-semibold whitespace-nowrap text-foreground">平台费用</th>
                        </tr>
                      </thead>
                      <tbody>
                        {usage.tenants.map((t) => (
                          <tr
                            key={t.tenant_id}
                            className="border-b border-separator transition-colors last:border-b-0 hover:bg-surface-secondary motion-reduce:transition-none"
                          >
                            <td className="px-2.5 py-2 font-medium whitespace-nowrap text-foreground">
                              {t.tenant_name} <span className="font-mono text-muted">({t.tenant_code})</span>
                            </td>
                            <td className="px-2.5 py-2 whitespace-nowrap tabular-nums">
                              {formatNumber(t.quota_tokens)}
                            </td>
                            <td className="px-2.5 py-2 whitespace-nowrap tabular-nums">
                              {formatNumber(t.used_tokens)}
                            </td>
                            <td className="px-2.5 py-2 whitespace-nowrap tabular-nums">
                              {formatNumber(t.reserved_tokens)}
                            </td>
                            <td className="px-2.5 py-2 whitespace-nowrap tabular-nums">
                              {formatNumber(t.tenant_key_tokens)}
                            </td>
                            <td className="px-2.5 py-2 whitespace-nowrap tabular-nums">
                              {formatNumber(t.call_count)} / {formatNumber(t.fallback_count)}
                            </td>
                            <td className="px-2.5 py-2 whitespace-nowrap tabular-nums">
                              {formatCnyAmount(t.used_cost_cny)}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </Card>

              <div className="grid grid-cols-1 gap-4 @4xl:grid-cols-3">
                {/* 按供应商 */}
                <Card className="min-w-0 rounded-lg border border-separator bg-surface p-4">
                  <h2 className="mb-2.5 text-sm font-semibold text-foreground">按供应商分布</h2>
                  {usage.by_provider.length === 0 ? (
                    <p className="py-4 text-center text-xs text-muted">暂无数据</p>
                  ) : (
                    <div className="overflow-x-auto">
                      <table className="w-full border-collapse text-left text-xs">
                        <thead>
                          <tr className="border-b border-separator bg-surface-secondary text-foreground">
                            <th className="px-2 py-1.5 font-semibold whitespace-nowrap">供应商</th>
                            <th className="px-2 py-1.5 font-semibold whitespace-nowrap">Token</th>
                            <th className="px-2 py-1.5 font-semibold whitespace-nowrap">费用</th>
                          </tr>
                        </thead>
                        <tbody>
                          {usage.by_provider.map((item) => (
                            <tr
                              key={item.provider_code}
                              className="border-b border-separator transition-colors last:border-b-0 hover:bg-surface-secondary motion-reduce:transition-none"
                            >
                              <td className="px-2 py-1.5">{AI_PROVIDER_LABELS[item.provider_code]}</td>
                              <td className="px-2 py-1.5 tabular-nums">{formatNumber(item.total_tokens)}</td>
                              <td className="px-2 py-1.5 tabular-nums">{formatCnyAmount(item.cost_cny)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </Card>

                {/* 按模型 */}
                <Card className="min-w-0 rounded-lg border border-separator bg-surface p-4">
                  <h2 className="mb-2.5 text-sm font-semibold text-foreground">按模型分布</h2>
                  {usage.by_model.length === 0 ? (
                    <p className="py-4 text-center text-xs text-muted">暂无数据</p>
                  ) : (
                    <div className="overflow-x-auto">
                      <table className="w-full border-collapse text-left text-xs">
                        <thead>
                          <tr className="border-b border-separator bg-surface-secondary text-foreground">
                            <th className="px-2 py-1.5 font-semibold whitespace-nowrap">模型</th>
                            <th className="px-2 py-1.5 font-semibold whitespace-nowrap">Token</th>
                            <th className="px-2 py-1.5 font-semibold whitespace-nowrap">调用</th>
                          </tr>
                        </thead>
                        <tbody>
                          {usage.by_model.map((item) => (
                            <tr
                              key={`${item.provider_code}:${item.model_name}`}
                              className="border-b border-separator transition-colors last:border-b-0 hover:bg-surface-secondary motion-reduce:transition-none"
                            >
                              <td className="px-2 py-1.5 font-mono">{item.model_name}</td>
                              <td className="px-2 py-1.5 tabular-nums">{formatNumber(item.total_tokens)}</td>
                              <td className="px-2 py-1.5 tabular-nums">{formatNumber(item.call_count)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </Card>

                {/* 按场景 */}
                <Card className="min-w-0 rounded-lg border border-separator bg-surface p-4">
                  <h2 className="mb-2.5 text-sm font-semibold text-foreground">按场景分布</h2>
                  {usage.by_scene.length === 0 ? (
                    <p className="py-4 text-center text-xs text-muted">暂无数据</p>
                  ) : (
                    <div className="overflow-x-auto">
                      <table className="w-full border-collapse text-left text-xs">
                        <thead>
                          <tr className="border-b border-separator bg-surface-secondary text-foreground">
                            <th className="px-2 py-1.5 font-semibold whitespace-nowrap">场景</th>
                            <th className="px-2 py-1.5 font-semibold whitespace-nowrap">Token</th>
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
                              <td className="px-2 py-1.5 tabular-nums">{formatCnyAmount(item.cost_cny)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </Card>
              </div>
            </>
          ) : null}
        </Tabs.Panel>
      </Tabs>

      {/* 新增/编辑模型居中弹窗 */}
      <Modal.Backdrop
        isOpen={modelModal !== null}
        onOpenChange={(open) => {
          if (!open) {
            setModelModal(null)
            setModelModalError(null)
          }
        }}
      >
        <Modal.Container placement="center">
          <Modal.Dialog className="w-full max-w-[600px]">
            <Modal.CloseTrigger />
            <Modal.Header className="border-b border-separator pb-3">
              <Modal.Heading className="text-base font-semibold text-foreground">
                {modelModal?.mode === 'create' ? '新增平台模型' : '编辑平台模型'}
              </Modal.Heading>
            </Modal.Header>
            <Modal.Body className="flex flex-col gap-3 py-3">
              {modelModalError ? (
                <Alert status="danger" role="alert">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title className="text-xs">{modelModalError}</Alert.Title>
                  </Alert.Content>
                </Alert>
              ) : null}

              {modelModal ? (
                <>
                  <div className="flex flex-col gap-1">
                    <label htmlFor="model-modal-provider" className="text-xs font-medium text-muted">
                      所属核准供应商
                    </label>
                    <ProSelect
                      id="model-modal-provider"
                      aria-label="所属核准供应商"
                      data-testid="model-modal-provider"
                      value={modelModal.providerCode}
                      disabled={modelModal.mode === 'edit'}
                      onChange={(nextValue) => {
                        setModelModal((prev) => (prev ? { ...prev, providerCode: nextValue as AiProviderCode } : null))
                      }}
                      options={providers.map((p) => ({
                        value: p.provider_code,
                        label: `${p.name}（${p.provider_code}）`,
                      }))}
                    />
                  </div>

                  <div className="flex flex-col gap-1">
                    <label htmlFor="model-modal-name" className="text-xs font-medium text-muted">
                      上游模型标识名
                    </label>
                    <Input
                      id="model-modal-name"
                      data-testid="model-modal-name"
                      fullWidth
                      type="text"
                      value={modelModal.modelName}
                      disabled={modelModal.mode === 'edit'}
                      onChange={(e) => {
                        setModelModal((prev) => (prev ? { ...prev, modelName: e.target.value } : null))
                      }}
                      placeholder="例如 deepseek-chat / qwen-plus"
                      className="font-mono text-xs"
                    />
                  </div>

                  <div className="flex flex-col gap-1">
                    <label htmlFor="model-modal-display-name" className="text-xs font-medium text-muted">
                      中文展示名称
                    </label>
                    <Input
                      id="model-modal-display-name"
                      data-testid="model-modal-display-name"
                      fullWidth
                      type="text"
                      value={modelModal.displayName}
                      onChange={(e) => {
                        setModelModal((prev) => (prev ? { ...prev, displayName: e.target.value } : null))
                      }}
                      placeholder="例如 DeepSeek 对话标准版"
                      className="text-xs"
                    />
                  </div>

                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <div className="flex flex-col gap-1">
                      <label htmlFor="model-modal-input-price" className="text-xs font-medium text-muted">
                        输入单价
                      </label>
                      <InputGroup fullWidth>
                        <InputGroup.Input
                          id="model-modal-input-price"
                          aria-label="输入单价"
                          type="text"
                          inputMode="decimal"
                          autoComplete="off"
                          placeholder="0"
                          value={modelModal.inputPrice}
                          onChange={(e) => {
                            setModelModal((prev) => (prev ? { ...prev, inputPrice: e.target.value } : null))
                          }}
                          className="min-w-0 flex-1 text-xs tabular-nums"
                        />
                        <InputGroup.Suffix className="shrink-0 bg-surface-secondary px-2.5 text-xs whitespace-nowrap text-muted select-none">
                          元/百万 Token
                        </InputGroup.Suffix>
                      </InputGroup>
                    </div>

                    <div className="flex flex-col gap-1">
                      <label htmlFor="model-modal-output-price" className="text-xs font-medium text-muted">
                        输出单价
                      </label>
                      <InputGroup fullWidth>
                        <InputGroup.Input
                          id="model-modal-output-price"
                          aria-label="输出单价"
                          type="text"
                          inputMode="decimal"
                          autoComplete="off"
                          placeholder="0"
                          value={modelModal.outputPrice}
                          onChange={(e) => {
                            setModelModal((prev) => (prev ? { ...prev, outputPrice: e.target.value } : null))
                          }}
                          className="min-w-0 flex-1 text-xs tabular-nums"
                        />
                        <InputGroup.Suffix className="shrink-0 bg-surface-secondary px-2.5 text-xs whitespace-nowrap text-muted select-none">
                          元/百万 Token
                        </InputGroup.Suffix>
                      </InputGroup>
                    </div>
                  </div>

                  <Switch
                    aria-label="模型启用状态"
                    isSelected={modelModal.enabled}
                    onChange={(selected) => {
                      setModelModal((prev) => (prev ? { ...prev, enabled: selected } : null))
                    }}
                  >
                    <Switch.Content className="inline-flex items-center gap-2 text-xs text-foreground">
                      <Switch.Control>
                        <Switch.Thumb />
                      </Switch.Control>
                      <span>{modelModal.enabled ? '启用该模型' : '停用该模型'}</span>
                    </Switch.Content>
                  </Switch>
                </>
              ) : null}
            </Modal.Body>
            <Modal.Footer className="flex justify-end gap-2 border-t border-separator pt-3">
              <Button
                type="button"
                variant="outline"
                onPress={() => {
                  setModelModal(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                variant="primary"
                data-testid="model-modal-submit-btn"
                isPending={createModelMutation.isPending || updateModelMutation.isPending}
                onPress={() => {
                  void handleSubmitModelModal()
                }}
              >
                保存
              </Button>
            </Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>

      {/* 提示词版本只读居中弹窗 */}
      <Modal.Backdrop
        isOpen={promptModalScene !== null}
        onOpenChange={(open) => {
          if (!open) {
            setPromptModalScene(null)
          }
        }}
      >
        <Modal.Container placement="center">
          <Modal.Dialog className="w-full max-w-[760px]">
            <Modal.CloseTrigger />
            <Modal.Header className="border-b border-separator pb-3">
              <Modal.Heading className="text-base font-semibold text-foreground">
                提示词版本（只读）
                {promptModalScene ? ` · ${AI_SCENE_META[promptModalScene].title}` : ''}
              </Modal.Heading>
            </Modal.Header>
            <Modal.Body className="flex flex-col gap-3 py-3">
              <p className="text-xs text-muted">
                提示词随后端代码版本发布并经安全评审，页面仅支持只读查阅与路由版本选择，不提供在线编辑或发布。
              </p>
              {modalPrompts.length === 0 ? (
                <p className="py-6 text-center text-xs text-muted">暂无已登记提示词版本</p>
              ) : (
                <>
                  <div className="flex flex-wrap gap-1.5">
                    {modalPrompts.map((p) => (
                      <Button
                        key={p.version}
                        type="button"
                        size="sm"
                        variant={activePromptDetail?.version === p.version ? 'primary' : 'outline'}
                        onPress={() => {
                          setSelectedPromptVersion(p.version)
                        }}
                      >
                        {p.version}
                        {p.is_default ? '（默认）' : ''}
                      </Button>
                    ))}
                  </div>
                  {activePromptDetail ? (
                    <div className="flex flex-col gap-2 rounded-lg border border-separator bg-surface-secondary p-3">
                      <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                        <span className="font-semibold text-foreground">{activePromptDetail.title}</span>
                        <span className="text-muted tabular-nums">发布日期：{activePromptDetail.released_at}</span>
                      </div>
                      <pre
                        data-testid="prompt-readonly-content"
                        className="max-h-[420px] overflow-auto overscroll-contain rounded-md border border-separator bg-surface p-3 font-mono text-xs leading-relaxed whitespace-pre-wrap text-foreground"
                      >
                        {activePromptDetail.instructions}
                      </pre>
                    </div>
                  ) : null}
                </>
              )}
            </Modal.Body>
            <Modal.Footer className="flex justify-end border-t border-separator pt-3">
              <Button
                type="button"
                variant="outline"
                onPress={() => {
                  setPromptModalScene(null)
                }}
              >
                关闭
              </Button>
            </Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>
    </div>
  )
}
