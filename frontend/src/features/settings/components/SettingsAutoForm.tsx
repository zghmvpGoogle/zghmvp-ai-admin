import { Alert, AlertDialog, Button, Card, CloseButton, Input, InputGroup, Switch } from '@heroui/react'
import { Lock, RefreshCw, RotateCcw, Save, ShieldAlert } from 'lucide-react'
import { useMemo, useState } from 'react'

import {
  ConfigChangeAction,
  ConfigValueType,
  StricterDirection,
  TenantSettingChangeInputAction,
  type PlatformSettingChangeInput,
  type PlatformSettingItem,
  type SettingsCategoryItem,
  type TenantSettingChangeInput,
  type TenantSettingItem,
  type UpdatePlatformSettingsRequest,
  type UpdateTenantSettingsRequest,
} from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { CONFIG_EFFECT_META, CONFIG_UNIT_LABELS, STRICTER_DIRECTION_LABELS } from '@/features/settings/constants'
import {
  formatSettingValueDisplay,
  formatUnitSuffix,
  isTenantSettingItem,
  validateSettingDraftValue,
  type SettingMetadataItem,
} from '@/features/settings/utils/validation'
import { formatDateTime, formatNumber } from '@/lib/format'

type DraftEntry =
  | { kind: 'set'; value: string | boolean }
  | { kind: 'reset' }
  | { kind: 'set_secret'; secret: string }
  | { kind: 'clear_secret' }

interface BaseSettingsAutoFormProps {
  categories: readonly SettingsCategoryItem[]
  configVersion: number
  canUpdate: boolean
  isSaving: boolean
  serverFieldErrors: Readonly<Record<string, string>>
  formError: string | null
  successMessage: string | null
  versionConflict: { currentVersion?: number; message: string } | null
  onRefresh: () => void
  onDismissBanner: () => void
}

export type SettingsAutoFormProps =
  | (BaseSettingsAutoFormProps & {
      mode: 'platform'
      items: readonly PlatformSettingItem[]
      onSubmit: (payload: UpdatePlatformSettingsRequest) => Promise<boolean>
    })
  | (BaseSettingsAutoFormProps & {
      mode: 'tenant'
      items: readonly TenantSettingItem[]
      onSubmit: (payload: UpdateTenantSettingsRequest) => Promise<boolean>
    })

function toInitialControlValue(item: SettingMetadataItem, mode: 'platform' | 'tenant'): string | boolean {
  if (item.value_type === ConfigValueType.bool) {
    if (mode === 'tenant' && isTenantSettingItem(item)) {
      return Boolean(item.override_value ?? item.effective_value)
    }
    return Boolean((item as PlatformSettingItem).value)
  }
  if (mode === 'tenant' && isTenantSettingItem(item)) {
    const raw = item.override_value ?? item.effective_value
    return String(raw)
  }
  const raw = (item as PlatformSettingItem).value
  return raw === null || raw === undefined ? '' : String(raw)
}

function isPlatformDraftModified(item: PlatformSettingItem, draft: DraftEntry | undefined): boolean {
  if (draft === undefined) {
    return false
  }
  if (draft.kind === 'clear_secret') {
    return Boolean(item.secret?.configured)
  }
  if (draft.kind === 'set_secret') {
    return draft.secret.trim().length > 0
  }
  if (draft.kind === 'reset') {
    return !item.is_default
  }
  if (item.value_type === ConfigValueType.bool) {
    return Boolean(draft.value) !== Boolean(item.value)
  }
  const baseline = item.value === null || item.value === undefined ? '' : String(item.value)
  return String(draft.value).trim() !== baseline
}

function isTenantDraftModified(item: TenantSettingItem, draft: DraftEntry | undefined): boolean {
  if (draft === undefined) {
    return false
  }
  if (draft.kind === 'reset') {
    return item.override_value !== null && item.override_value !== undefined
  }
  if (draft.kind !== 'set') {
    return false
  }
  if (item.value_type === ConfigValueType.bool) {
    const baseline = Boolean(item.override_value ?? item.effective_value)
    return Boolean(draft.value) !== baseline
  }
  const baselineRaw = item.override_value ?? item.effective_value
  const baseline = String(baselineRaw)
  return String(draft.value).trim() !== baseline
}

function buildTenantDirectionHint(item: TenantSettingItem): string | null {
  const unitSuffix = formatUnitSuffix(item.unit)
  if (item.value_type === ConfigValueType.bool) {
    if (item.locked) {
      return '平台已强制开启，本租户不可关闭'
    }
    if (item.stricter_direction === StricterDirection.higher) {
      return '仅可调严：允许本租户开启'
    }
    return '本租户可自由覆盖'
  }
  if (item.value_type === ConfigValueType.int) {
    const platformVal =
      typeof item.platform_value === 'number' ? formatNumber(item.platform_value) : String(item.platform_value)
    const rangeText = item.allowed_range
      ? `（可选区间 ${formatNumber(item.allowed_range.minimum)}–${formatNumber(item.allowed_range.maximum)}${unitSuffix}）`
      : ''
    if (item.stricter_direction === StricterDirection.lower) {
      return `仅可调严：不得大于平台值 ${platformVal}${unitSuffix}${rangeText}`
    }
    if (item.stricter_direction === StricterDirection.higher) {
      return `仅可调严：不得小于平台值 ${platformVal}${unitSuffix}${rangeText}`
    }
    return rangeText
      ? `可选区间 ${formatNumber(item.allowed_range?.minimum ?? 0)}–${formatNumber(item.allowed_range?.maximum ?? 0)}${unitSuffix}`
      : null
  }
  return item.pattern_hint ?? null
}

export function SettingsAutoForm(props: SettingsAutoFormProps) {
  const {
    mode,
    categories,
    items,
    configVersion,
    canUpdate,
    isSaving,
    serverFieldErrors,
    formError,
    successMessage,
    versionConflict,
    onRefresh,
    onDismissBanner,
  } = props

  const [drafts, setDrafts] = useState<Record<string, DraftEntry>>({})
  const [clientFieldErrors, setClientFieldErrors] = useState<Record<string, string>>({})
  const [clearSecretTarget, setClearSecretTarget] = useState<PlatformSettingItem | null>(null)

  const groupedCategories = useMemo(() => {
    const sortedCats = [...categories].sort((a, b) => a.order - b.order)
    const itemsByCategory = new Map<string, SettingMetadataItem[]>()
    for (const item of items) {
      const bucket = itemsByCategory.get(item.category) ?? []
      bucket.push(item)
      itemsByCategory.set(item.category, bucket)
    }

    const groups: Array<{ key: string; title: string; items: SettingMetadataItem[] }> = []
    const visited = new Set<string>()
    for (const cat of sortedCats) {
      const bucket = itemsByCategory.get(cat.key)
      if (bucket && bucket.length > 0) {
        groups.push({ key: cat.key, title: cat.title, items: bucket })
        visited.add(cat.key)
      }
    }
    for (const [catKey, bucket] of itemsByCategory.entries()) {
      if (!visited.has(catKey) && bucket.length > 0) {
        groups.push({ key: catKey, title: catKey, items: bucket })
      }
    }
    return groups
  }, [categories, items])

  const modifiedKeys = useMemo(() => {
    const keys: string[] = []
    for (const item of items) {
      const draft = drafts[item.key]
      const modified =
        mode === 'platform'
          ? isPlatformDraftModified(item as PlatformSettingItem, draft)
          : isTenantDraftModified(item as TenantSettingItem, draft)
      if (modified) {
        keys.push(item.key)
      }
    }
    return keys
  }, [drafts, items, mode])

  const pendingChangeCount = modifiedKeys.length

  const updateDraft = (key: string, next: DraftEntry | null) => {
    setDrafts((prev) => {
      if (next === null) {
        return Object.fromEntries(Object.entries(prev).filter(([k]) => k !== key))
      }
      return { ...prev, [key]: next }
    })
    setClientFieldErrors((prev) => {
      if (!(key in prev)) {
        return prev
      }
      return Object.fromEntries(Object.entries(prev).filter(([k]) => k !== key))
    })
  }

  const handleCancelAll = () => {
    setDrafts({})
    setClientFieldErrors({})
    onDismissBanner()
  }

  const handleSave = async () => {
    if (!canUpdate || pendingChangeCount === 0 || isSaving) {
      return
    }
    onDismissBanner()

    const validationErrors: Record<string, string> = {}
    const itemsByKey = new Map<string, SettingMetadataItem>()
    for (const item of items) {
      itemsByKey.set(item.key, item)
    }

    if (mode === 'platform') {
      const changes: PlatformSettingChangeInput[] = []
      for (const key of modifiedKeys) {
        const item = itemsByKey.get(key) as PlatformSettingItem | undefined
        const draft = drafts[key]
        if (!item || !draft) {
          continue
        }
        if (draft.kind === 'reset') {
          changes.push({ key, action: ConfigChangeAction.reset })
          continue
        }
        if (draft.kind === 'clear_secret') {
          changes.push({ key, action: ConfigChangeAction.clear_secret })
          continue
        }
        if (draft.kind === 'set_secret') {
          const checked = validateSettingDraftValue(item, draft.secret, 'platform')
          if (!checked.ok) {
            validationErrors[key] = checked.message
            continue
          }
          changes.push({
            key,
            action: ConfigChangeAction.set_secret,
            secret: String(checked.parsedValue),
          })
          continue
        }
        const checked = validateSettingDraftValue(item, draft.value, 'platform')
        if (!checked.ok) {
          validationErrors[key] = checked.message
          continue
        }
        changes.push({
          key,
          action: ConfigChangeAction.set,
          value: checked.parsedValue,
        })
      }

      if (Object.keys(validationErrors).length > 0) {
        setClientFieldErrors(validationErrors)
        return
      }
      setClientFieldErrors({})
      const ok = await props.onSubmit({
        expected_version: configVersion,
        changes,
      })
      if (ok) {
        setDrafts({})
        setClientFieldErrors({})
      }
      return
    }

    const changes: TenantSettingChangeInput[] = []
    for (const key of modifiedKeys) {
      const item = itemsByKey.get(key) as TenantSettingItem | undefined
      const draft = drafts[key]
      if (!item || !draft) {
        continue
      }
      if (draft.kind === 'reset') {
        changes.push({ key, action: TenantSettingChangeInputAction.reset })
        continue
      }
      if (draft.kind !== 'set') {
        continue
      }
      const checked = validateSettingDraftValue(item, draft.value, 'tenant')
      if (!checked.ok) {
        validationErrors[key] = checked.message
        continue
      }
      changes.push({
        key,
        action: TenantSettingChangeInputAction.set,
        value: checked.parsedValue,
      })
    }

    if (Object.keys(validationErrors).length > 0) {
      setClientFieldErrors(validationErrors)
      return
    }
    setClientFieldErrors({})
    const ok = await props.onSubmit({
      expected_version: configVersion,
      changes,
    })
    if (ok) {
      setDrafts({})
      setClientFieldErrors({})
    }
  }

  return (
    <div className="flex flex-col gap-3">
      {versionConflict !== null ? (
        <div role="alert" data-testid="settings-version-conflict">
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>参数已被他人修改，请刷新后重试</Alert.Title>
              <Alert.Description>
                {versionConflict.message}
                {versionConflict.currentVersion !== undefined
                  ? `（当前服务端版本 v${formatNumber(versionConflict.currentVersion)}）`
                  : ''}
              </Alert.Description>
            </Alert.Content>
            <Button
              variant="primary"
              onPress={() => {
                setDrafts({})
                setClientFieldErrors({})
                onDismissBanner()
                onRefresh()
              }}
            >
              <RefreshCw className="size-3.5" aria-hidden="true" />
              立即刷新
            </Button>
          </Alert>
        </div>
      ) : null}

      {formError !== null ? (
        <div role="alert" data-testid="settings-form-error">
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{formError}</Alert.Title>
            </Alert.Content>
            <CloseButton aria-label="关闭错误提示" onPress={onDismissBanner} />
          </Alert>
        </div>
      ) : null}

      {successMessage !== null ? (
        <div role="status" data-testid="settings-form-success">
          <Alert status="success">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{successMessage}</Alert.Title>
            </Alert.Content>
            <CloseButton aria-label="关闭成功提示" onPress={onDismissBanner} />
          </Alert>
        </div>
      ) : null}

      {groupedCategories.length === 0 ? (
        <Card className="rounded-lg border border-separator bg-surface p-8 text-center">
          <p className="text-sm text-muted">当前暂无可配置的系统参数</p>
        </Card>
      ) : (
        groupedCategories.map((group) => (
          <Card
            key={group.key}
            data-testid={`settings-category-${group.key}`}
            className="rounded-lg border border-separator bg-surface p-0"
          >
            <Card.Header className="flex flex-row items-center justify-between border-b border-separator px-4 py-3">
              <div className="flex items-center gap-2">
                <Card.Title className="text-sm font-semibold text-foreground">{group.title}</Card.Title>
                <span className="text-xs text-muted tabular-nums">共 {formatNumber(group.items.length)} 项</span>
              </div>
            </Card.Header>
            <Card.Content className="divide-y divide-separator p-0">
              {group.items.map((item) => {
                const draft = drafts[item.key]
                const fieldError = clientFieldErrors[item.key] ?? serverFieldErrors[item.key] ?? null
                const effectMeta = CONFIG_EFFECT_META[item.effect]
                const isModified = modifiedKeys.includes(item.key)
                const isTenant = mode === 'tenant' && isTenantSettingItem(item)
                const tenantItem = isTenant ? item : null
                const platformItem = !isTenant ? (item as PlatformSettingItem) : null
                const isLocked = tenantItem?.locked === true
                const hasOverride =
                  tenantItem !== null && tenantItem.override_value !== null && tenantItem.override_value !== undefined
                const isOverrideIneffective = hasOverride && !tenantItem.override_effective
                const unitLabel = item.unit ? CONFIG_UNIT_LABELS[item.unit] : null

                const controlValue: string | boolean =
                  draft?.kind === 'set'
                    ? draft.value
                    : draft?.kind === 'reset'
                      ? tenantItem !== null
                        ? tenantItem.value_type === ConfigValueType.bool
                          ? Boolean(tenantItem.platform_value)
                          : String(tenantItem.platform_value)
                        : platformItem?.value_type === ConfigValueType.bool
                          ? Boolean(platformItem.default_value)
                          : String(platformItem?.default_value ?? '')
                      : toInitialControlValue(item, mode)

                const canResetPlatform =
                  !isTenant &&
                  platformItem !== null &&
                  platformItem.value_type !== ConfigValueType.secret &&
                  canUpdate &&
                  (!platformItem.is_default || isModified) &&
                  draft?.kind !== 'reset'

                const canResetTenant =
                  isTenant && tenantItem !== null && canUpdate && (hasOverride || isModified) && draft?.kind !== 'reset'

                return (
                  <div
                    key={item.key}
                    data-testid={`setting-item-${item.key}`}
                    className={`flex flex-col gap-3 px-4 py-3.5 @3xl:flex-row @3xl:items-start @3xl:justify-between ${
                      fieldError !== null ? 'bg-danger-soft/30' : ''
                    }`}
                  >
                    <div className="flex min-w-0 flex-1 flex-col gap-1.5">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-sm font-medium text-foreground">{item.title}</span>
                        <code className="rounded-xs bg-surface-secondary px-1.5 py-0.5 font-mono text-[11px] text-muted">
                          {item.key}
                        </code>
                        {effectMeta.showBadge ? <ProChip tone={effectMeta.tone}>{effectMeta.label}</ProChip> : null}
                        {!isTenant && item.allow_tenant_override ? (
                          <ProChip tone={item.stricter_direction === StricterDirection.none ? 'default' : 'accent'}>
                            允许租户覆盖（{STRICTER_DIRECTION_LABELS[item.stricter_direction]}）
                          </ProChip>
                        ) : null}
                        {isTenant && isLocked ? (
                          <ProChip tone="warning">
                            <span className="inline-flex items-center gap-1">
                              <Lock className="size-3" aria-hidden="true" />
                              平台已强制开启
                            </span>
                          </ProChip>
                        ) : null}
                        {isTenant && isOverrideIneffective ? (
                          <ProChip tone="warning">覆盖已失效，当前按平台值生效</ProChip>
                        ) : null}
                        {isTenant && hasOverride && tenantItem.override_effective ? (
                          <ProChip tone="success">已覆盖</ProChip>
                        ) : null}
                        {isModified ? <ProChip tone="accent">待保存</ProChip> : null}
                      </div>

                      <p className="text-xs leading-5 text-muted">{item.description}</p>

                      {!isTenant && platformItem !== null ? (
                        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted tabular-nums">
                          {platformItem.value_type !== ConfigValueType.secret ? (
                            <span>
                              默认值：
                              <strong className="font-medium text-foreground">
                                {formatSettingValueDisplay(
                                  platformItem.default_value,
                                  platformItem.value_type,
                                  platformItem.unit,
                                )}
                              </strong>
                            </span>
                          ) : null}
                          {platformItem.value_type === ConfigValueType.int &&
                          platformItem.minimum !== null &&
                          platformItem.minimum !== undefined &&
                          platformItem.maximum !== null &&
                          platformItem.maximum !== undefined ? (
                            <span>
                              允许范围：{formatNumber(platformItem.minimum)}–{formatNumber(platformItem.maximum)}
                              {formatUnitSuffix(platformItem.unit)}
                            </span>
                          ) : null}
                          {platformItem.pattern_hint ? <span>格式要求：{platformItem.pattern_hint}</span> : null}
                          {platformItem.updated_at ? (
                            <span>
                              最近修改：{platformItem.updated_by ?? '系统'} · {formatDateTime(platformItem.updated_at)}
                            </span>
                          ) : null}
                        </div>
                      ) : null}

                      {isTenant && tenantItem !== null ? (
                        <div className="flex flex-col gap-1 text-xs text-muted tabular-nums">
                          <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
                            <span>
                              平台值：
                              <strong className="font-medium text-foreground">
                                {formatSettingValueDisplay(
                                  tenantItem.platform_value,
                                  tenantItem.value_type,
                                  tenantItem.unit,
                                )}
                              </strong>
                            </span>
                            <span>
                              本租户覆盖值：
                              <strong className="font-medium text-foreground">
                                {hasOverride
                                  ? formatSettingValueDisplay(
                                      tenantItem.override_value,
                                      tenantItem.value_type,
                                      tenantItem.unit,
                                    )
                                  : '未覆盖（跟随平台）'}
                              </strong>
                            </span>
                            <span>
                              当前生效值：
                              <strong className="font-medium text-accent-soft-foreground">
                                {formatSettingValueDisplay(
                                  tenantItem.effective_value,
                                  tenantItem.value_type,
                                  tenantItem.unit,
                                )}
                              </strong>
                            </span>
                          </div>

                          {(() => {
                            const hint = buildTenantDirectionHint(tenantItem)
                            return hint ? <p className="text-xs text-muted">{hint}</p> : null
                          })()}

                          {isOverrideIneffective ? (
                            <p className="flex items-center gap-1 text-xs font-medium text-warning-soft-foreground">
                              <ShieldAlert className="size-3.5 shrink-0" aria-hidden="true" />
                              本租户覆盖已失效，当前按更严的平台值生效
                            </p>
                          ) : null}
                        </div>
                      ) : null}
                    </div>

                    <div className="flex shrink-0 flex-col items-start gap-1.5 @3xl:w-80 @3xl:items-end">
                      <div className="flex w-full flex-wrap items-center justify-start gap-2 @3xl:justify-end">
                        {item.value_type === ConfigValueType.int ? (
                          unitLabel ? (
                            <InputGroup
                              isDisabled={!canUpdate || isSaving}
                              isInvalid={fieldError !== null}
                              className="w-40"
                            >
                              <InputGroup.Input
                                aria-label={item.title}
                                aria-invalid={fieldError !== null || undefined}
                                type="text"
                                inputMode="numeric"
                                value={typeof controlValue === 'string' ? controlValue : ''}
                                disabled={!canUpdate || isSaving}
                                className="min-w-0 flex-1 tabular-nums"
                                onChange={(event) => {
                                  updateDraft(item.key, { kind: 'set', value: event.target.value })
                                }}
                              />
                              <InputGroup.Suffix className="shrink-0 bg-surface-secondary px-2.5 text-xs text-muted select-none">
                                {unitLabel}
                              </InputGroup.Suffix>
                            </InputGroup>
                          ) : (
                            <Input
                              aria-label={item.title}
                              aria-invalid={fieldError !== null || undefined}
                              type="text"
                              inputMode="numeric"
                              value={typeof controlValue === 'string' ? controlValue : ''}
                              disabled={!canUpdate || isSaving}
                              className="w-40 tabular-nums"
                              onChange={(event) => {
                                updateDraft(item.key, { kind: 'set', value: event.target.value })
                              }}
                            />
                          )
                        ) : null}

                        {item.value_type === ConfigValueType.bool ? (
                          <Switch
                            aria-label={item.title}
                            isSelected={Boolean(controlValue)}
                            isDisabled={!canUpdate || isSaving || isLocked}
                            onChange={(selected) => {
                              updateDraft(item.key, { kind: 'set', value: selected })
                            }}
                          >
                            <Switch.Content
                              data-testid={`setting-switch-${item.key}`}
                              className="inline-flex items-center gap-2 text-xs font-medium text-foreground"
                            >
                              <Switch.Control>
                                <Switch.Thumb />
                              </Switch.Control>
                              <span>{controlValue ? '开启' : '关闭'}</span>
                            </Switch.Content>
                          </Switch>
                        ) : null}

                        {item.value_type === ConfigValueType.str ? (
                          <Input
                            aria-label={item.title}
                            type="text"
                            value={typeof controlValue === 'string' ? controlValue : ''}
                            disabled={!canUpdate || isSaving}
                            className="w-full max-w-full sm:w-60"
                            onChange={(event) => {
                              updateDraft(item.key, { kind: 'set', value: event.target.value })
                            }}
                          />
                        ) : null}

                        {item.value_type === ConfigValueType.secret && platformItem !== null ? (
                          <div className="flex w-full flex-col items-start gap-2 @3xl:items-end">
                            {draft?.kind === 'set_secret' ? (
                              <div className="flex w-full flex-wrap items-center justify-end gap-2">
                                <Input
                                  aria-label={`输入新的${item.title}`}
                                  type="password"
                                  autoComplete="new-password"
                                  placeholder="请输入新值（不会回显）"
                                  value={draft.secret}
                                  disabled={!canUpdate || isSaving}
                                  className="min-w-48 flex-1"
                                  onChange={(event) => {
                                    updateDraft(item.key, { kind: 'set_secret', secret: event.target.value })
                                  }}
                                />
                                <Button
                                  variant="outline"
                                  isDisabled={isSaving}
                                  onPress={() => {
                                    updateDraft(item.key, null)
                                  }}
                                >
                                  取消更换
                                </Button>
                              </div>
                            ) : draft?.kind === 'clear_secret' ? (
                              <div className="flex items-center gap-2">
                                <ProChip tone="danger">待清除（保存后生效）</ProChip>
                                <Button
                                  variant="outline"
                                  isDisabled={isSaving}
                                  onPress={() => {
                                    updateDraft(item.key, null)
                                  }}
                                >
                                  撤销
                                </Button>
                              </div>
                            ) : (
                              <div className="flex flex-wrap items-center gap-2">
                                <span
                                  data-testid={`secret-status-${item.key}`}
                                  className="rounded-sm border border-separator bg-surface-secondary px-2 py-1 font-mono text-xs text-foreground"
                                >
                                  {platformItem.secret?.configured
                                    ? `已配置 ••••${platformItem.secret.last4 ?? '****'}`
                                    : '未配置'}
                                </span>
                                {canUpdate ? (
                                  <>
                                    <Button
                                      variant="outline"
                                      isDisabled={isSaving}
                                      onPress={() => {
                                        updateDraft(item.key, { kind: 'set_secret', secret: '' })
                                      }}
                                    >
                                      更换
                                    </Button>
                                    {platformItem.secret?.configured ? (
                                      <Button
                                        variant="danger"
                                        isDisabled={isSaving}
                                        onPress={() => {
                                          setClearSecretTarget(platformItem)
                                        }}
                                      >
                                        清除
                                      </Button>
                                    ) : null}
                                  </>
                                ) : null}
                              </div>
                            )}
                          </div>
                        ) : null}

                        {canResetPlatform ? (
                          <Button
                            variant="ghost"
                            isDisabled={isSaving}
                            onPress={() => {
                              updateDraft(item.key, { kind: 'reset' })
                            }}
                          >
                            <RotateCcw className="size-3.5" aria-hidden="true" />
                            恢复默认
                          </Button>
                        ) : null}

                        {canResetTenant ? (
                          <Button
                            variant="ghost"
                            isDisabled={isSaving}
                            onPress={() => {
                              updateDraft(item.key, { kind: 'reset' })
                            }}
                          >
                            <RotateCcw className="size-3.5" aria-hidden="true" />
                            恢复平台默认
                          </Button>
                        ) : null}
                      </div>

                      {draft?.kind === 'reset' ? (
                        <span className="text-xs text-accent-soft-foreground">
                          {isTenant ? '已标记为恢复平台默认（保存后生效）' : '已标记为恢复默认值（保存后生效）'}
                        </span>
                      ) : null}

                      {fieldError !== null ? (
                        <p
                          role="alert"
                          data-testid={`setting-error-${item.key}`}
                          className="text-xs leading-4 text-danger"
                        >
                          {fieldError}
                        </p>
                      ) : null}
                    </div>
                  </div>
                )
              })}
            </Card.Content>
          </Card>
        ))
      )}

      {canUpdate && pendingChangeCount > 0 ? (
        <div
          data-testid="settings-save-bar"
          className="sticky bottom-3 z-10 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-accent-border bg-surface px-4 py-3 shadow-overlay"
        >
          <span className="text-sm font-medium text-foreground tabular-nums">
            已修改 {formatNumber(pendingChangeCount)} 项参数
          </span>
          <div className="flex items-center gap-2">
            <Button variant="outline" isDisabled={isSaving} onPress={handleCancelAll}>
              取消
            </Button>
            <Button
              variant="primary"
              isPending={isSaving}
              onPress={() => {
                void handleSave()
              }}
            >
              <Save className="size-3.5" aria-hidden="true" />
              保存
            </Button>
          </div>
        </div>
      ) : null}

      <AlertDialog.Backdrop
        isOpen={clearSecretTarget !== null}
        isDismissable={!isSaving}
        isKeyboardDismissDisabled={isSaving}
        onOpenChange={(open) => {
          if (!open) {
            setClearSecretTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px]">
            {clearSecretTarget !== null ? (
              <>
                <AlertDialog.Header>
                  <AlertDialog.Icon status="danger" />
                  <AlertDialog.Heading>确认清除敏感配置</AlertDialog.Heading>
                </AlertDialog.Header>
                <AlertDialog.Body>
                  <p className="text-sm leading-6 text-foreground">
                    确定要清除「{clearSecretTarget.title}
                    」吗？确认后将标记为待清除，点击底部「保存」后立即生效并关闭相关上报或能力。
                  </p>
                </AlertDialog.Body>
                <AlertDialog.Footer>
                  <Button
                    variant="outline"
                    onPress={() => {
                      setClearSecretTarget(null)
                    }}
                  >
                    取消
                  </Button>
                  <Button
                    variant="danger"
                    onPress={() => {
                      updateDraft(clearSecretTarget.key, { kind: 'clear_secret' })
                      setClearSecretTarget(null)
                    }}
                  >
                    确认清除
                  </Button>
                </AlertDialog.Footer>
              </>
            ) : null}
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </div>
  )
}
