import { Alert, AlertDialog, Button, Input, Modal, Spinner, TextArea } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { KeyRound, Plus, ShieldBan } from 'lucide-react'
import { useCallback, useState } from 'react'

import { ServiceAccountKeyStatus, type ServiceAccountKeyItem } from '@/api/generated/model'
import { FormField } from '@/components/common/FormField'
import { ProChip, ProStatusDot } from '@/components/common/ProChip'
import { INCOMPLETE_DATETIME_ERROR, ProDateTimePicker } from '@/components/common/ProDateTimePicker'
import type { OneTimeServiceAccountKeyMeta } from '@/features/service-accounts/components/OneTimeServiceAccountKeyModal'
import {
  MAX_ACTIVE_KEYS_PER_ACCOUNT,
  SERVICE_ACCOUNT_KEY_STATUS_META,
  SERVICE_ACCOUNT_STATUS_META,
} from '@/features/service-accounts/constants'
import {
  getGetServiceAccountQueryKey,
  getListServiceAccountsQueryKey,
  useCreateServiceAccountKeyZeroCache,
  useRevokeServiceAccountKey,
  useServiceAccountDetailQuery,
} from '@/features/service-accounts/hooks'
import {
  extractValidationFieldErrors,
  parseAllowedCidrsInput,
  resolveServiceAccountActionError,
} from '@/features/service-accounts/utils/service-account-helpers'
import { formatDateTime, parseShanghaiDateTimeLocalToIso } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface ServiceAccountKeysModalProps {
  serviceAccountId: string | null
  canManageKeys: boolean
  sessionManager?: SessionManager
  onClose: () => void
  onKeyIssued: (meta: OneTimeServiceAccountKeyMeta, rawKey: string) => void
}

interface KeyFormErrors {
  name?: string
  allowed_cidrs?: string
  expires_at?: string
}

function resolveKeyDisplayStatus(key: ServiceAccountKeyItem): ServiceAccountKeyStatus | 'expired' {
  if (key.status === ServiceAccountKeyStatus.revoked) {
    return ServiceAccountKeyStatus.revoked
  }
  if (key.expired) {
    return 'expired'
  }
  return ServiceAccountKeyStatus.active
}

function ServiceAccountKeysModalContent({
  serviceAccountId,
  canManageKeys,
  sessionManager = defaultSessionManager,
  onClose,
  onKeyIssued,
  onRequestRevoke,
  banner,
  onBannerChange,
}: Omit<ServiceAccountKeysModalProps, 'serviceAccountId'> & {
  serviceAccountId: string
  onRequestRevoke: (key: ServiceAccountKeyItem) => void
  banner: { status: 'success' | 'danger'; message: string } | null
  onBannerChange: (next: { status: 'success' | 'danger'; message: string } | null) => void
}) {
  const queryClient = useQueryClient()
  const detailQuery = useServiceAccountDetailQuery(serviceAccountId, sessionManager)
  const createKeyMutation = useCreateServiceAccountKeyZeroCache()

  const [showCreateForm, setShowCreateForm] = useState(false)
  const [keyName, setKeyName] = useState('')
  const [cidrsText, setCidrsText] = useState('')
  const [expiresAtLocal, setExpiresAtLocal] = useState('')
  const [expiresAtIncomplete, setExpiresAtIncomplete] = useState(false)
  const [formErrors, setFormErrors] = useState<KeyFormErrors>({})

  const detail = detailQuery.data?.status === 200 ? detailQuery.data.data : null
  const keys = detail?.keys ?? []
  const activeKeyCount = detail?.active_key_count ?? 0
  const reachedKeyLimit = activeKeyCount >= MAX_ACTIVE_KEYS_PER_ACCOUNT

  const refreshData = useCallback(async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: getGetServiceAccountQueryKey(serviceAccountId) }),
      queryClient.invalidateQueries({ queryKey: getListServiceAccountsQueryKey() }),
    ])
  }, [queryClient, serviceAccountId])

  const resetForm = () => {
    setKeyName('')
    setCidrsText('')
    setExpiresAtLocal('')
    setExpiresAtIncomplete(false)
    setFormErrors({})
  }

  const handleExpiresIncompleteChange = useCallback((incomplete: boolean) => {
    setExpiresAtIncomplete(incomplete)
    if (!incomplete) {
      setFormErrors((prev) =>
        prev.expires_at === INCOMPLETE_DATETIME_ERROR ? { ...prev, expires_at: undefined } : prev,
      )
    }
  }, [])

  const handleIssueKey = async () => {
    if (!detail) {
      return
    }
    onBannerChange(null)
    const errors: KeyFormErrors = {}
    const cleanName = keyName.trim()
    if (!cleanName) {
      errors.name = '请输入密钥名称'
    } else if (cleanName.length > 64) {
      errors.name = '密钥名称长度不能超过 64 个字符'
    }

    if (expiresAtIncomplete) {
      errors.expires_at = INCOMPLETE_DATETIME_ERROR
    }

    let expiresIso: string | null = null
    if (!expiresAtIncomplete && expiresAtLocal.trim()) {
      expiresIso = parseShanghaiDateTimeLocalToIso(expiresAtLocal.trim())
      if (!expiresIso) {
        errors.expires_at = INCOMPLETE_DATETIME_ERROR
      } else if (new Date(expiresIso).getTime() <= Date.now()) {
        errors.expires_at = '密钥过期时间必须晚于当前时间'
      }
    }

    setFormErrors(errors)
    if (Object.keys(errors).length > 0) {
      return
    }

    const allowedCidrs = parseAllowedCidrsInput(cidrsText)
    try {
      const res = await createKeyMutation.mutateAsync({
        serviceAccountId,
        data: {
          name: cleanName,
          allowed_cidrs: allowedCidrs,
          expires_at: expiresIso,
        },
      })
      if (res.status === 201) {
        const issuedRawKey = res.data.raw_key
        const issuedMeta: OneTimeServiceAccountKeyMeta = {
          serviceAccountName: detail.name,
          serviceAccountCode: detail.code,
          keyId: res.data.key.id,
          keyName: res.data.key.name,
          keyPrefix: res.data.key.key_prefix,
          allowedCidrs: res.data.key.allowed_cidrs,
          expiresAt: res.data.key.expires_at,
        }
        // 立刻清空 MutationCache 中的响应，保证明文仅在调用方 useRef 盒子中存活
        createKeyMutation.reset()
        resetForm()
        setShowCreateForm(false)
        void refreshData()
        onKeyIssued(issuedMeta, issuedRawKey)
      }
    } catch (error) {
      createKeyMutation.reset()
      const serverErrors = extractValidationFieldErrors(error, ['name', 'allowed_cidrs', 'expires_at'])
      if (Object.keys(serverErrors).length > 0) {
        setFormErrors({
          name: serverErrors.name,
          allowed_cidrs: serverErrors.allowed_cidrs,
          expires_at: serverErrors.expires_at,
        })
      }
      const resolved = resolveServiceAccountActionError(error)
      if (resolved !== null) {
        onBannerChange({ status: 'danger', message: resolved.message })
        if (resolved.shouldRefresh) {
          void refreshData()
        }
      }
    }
  }

  return (
    <>
      <Modal.Header className="shrink-0">
        <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
          <KeyRound className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <Modal.Heading>{detail ? `API 密钥管理 · ${detail.name}` : 'API 密钥管理'}</Modal.Heading>
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto overscroll-contain">
        {detailQuery.isLoading ? (
          <div className="flex items-center justify-center gap-2 py-10 text-sm text-muted">
            <Spinner size="sm" />
            正在加载服务账号密钥列表…
          </div>
        ) : !detail ? (
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>未能加载服务账号详情，请关闭窗口后刷新重试。</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : (
          <>
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2.5 text-xs">
              <div className="flex flex-wrap items-center gap-3">
                <span className="font-mono font-medium text-foreground">{detail.code}</span>
                <ProStatusDot
                  tone={SERVICE_ACCOUNT_STATUS_META[detail.status].tone}
                  label={SERVICE_ACCOUNT_STATUS_META[detail.status].label}
                />
                <span className="text-muted">归属部门：{detail.primary_department_name}</span>
                <span className="text-muted tabular-nums">
                  有效密钥：<strong className="text-foreground">{activeKeyCount}</strong> /{' '}
                  {MAX_ACTIVE_KEYS_PER_ACCOUNT}
                </span>
              </div>

              {canManageKeys ? (
                <Button
                  type="button"
                  size="sm"
                  variant={showCreateForm ? 'outline' : 'primary'}
                  isDisabled={!showCreateForm && reachedKeyLimit}
                  onPress={() => {
                    if (showCreateForm) {
                      resetForm()
                      setShowCreateForm(false)
                    } else {
                      setShowCreateForm(true)
                    }
                  }}
                >
                  <Plus className="size-3.5" aria-hidden="true" />
                  {showCreateForm ? '收起签发表单' : '签发新密钥'}
                </Button>
              ) : null}
            </div>

            {banner ? (
              <Alert status={banner.status}>
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Description>{banner.message}</Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}

            {canManageKeys && reachedKeyLimit && !showCreateForm ? (
              <Alert status="warning">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Description>
                    当前有效密钥数量已达上限（{MAX_ACTIVE_KEYS_PER_ACCOUNT}{' '}
                    把），如需签发新密钥请先吊销不再使用的旧密钥。
                  </Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}

            {canManageKeys && showCreateForm ? (
              <div className="flex flex-col gap-3 rounded-lg border border-accent-border bg-surface-secondary p-3.5">
                <div className="text-sm font-medium text-foreground">签发新 API 密钥</div>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <FormField htmlFor="sa-key-name-input" label="密钥名称" required error={formErrors.name}>
                    <Input
                      id="sa-key-name-input"
                      value={keyName}
                      disabled={createKeyMutation.isPending}
                      placeholder="例如：生产 BI 定时任务"
                      onChange={(event) => {
                        setKeyName(event.target.value)
                        setFormErrors((prev) => ({ ...prev, name: undefined }))
                      }}
                    />
                  </FormField>

                  <ProDateTimePicker
                    id="sa-key-expires-at"
                    label="过期时间（可选）"
                    description="留空表示长期有效；填写时须为晚于当前的完整日期时间"
                    value={expiresAtLocal}
                    clearable
                    disabled={createKeyMutation.isPending}
                    isInvalid={Boolean(formErrors.expires_at)}
                    error={formErrors.expires_at}
                    onIncompleteChange={handleExpiresIncompleteChange}
                    onChange={(next) => {
                      setExpiresAtLocal(next)
                      setFormErrors((prev) => ({ ...prev, expires_at: undefined }))
                    }}
                  />
                </div>

                <FormField
                  htmlFor="sa-key-cidrs-input"
                  label="来源 IP 白名单（CIDR，可选）"
                  description="每行或逗号分隔一条 IPv4 / IPv6 网段（如 10.0.0.0/24、192.168.1.10/32）；留空表示不限制来源 IP"
                  error={formErrors.allowed_cidrs}
                >
                  <TextArea
                    id="sa-key-cidrs-input"
                    rows={2}
                    value={cidrsText}
                    disabled={createKeyMutation.isPending}
                    placeholder={'10.0.0.0/24\n192.168.10.20/32'}
                    onChange={(event) => {
                      setCidrsText(event.target.value)
                      setFormErrors((prev) => ({ ...prev, allowed_cidrs: undefined }))
                    }}
                  />
                </FormField>

                <div className="flex justify-end gap-2">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    isDisabled={createKeyMutation.isPending}
                    onPress={() => {
                      resetForm()
                      setShowCreateForm(false)
                    }}
                  >
                    取消
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="primary"
                    isPending={createKeyMutation.isPending}
                    onPress={() => {
                      void handleIssueKey()
                    }}
                  >
                    确认签发密钥
                  </Button>
                </div>
              </div>
            ) : null}

            <div className="flex flex-col gap-2">
              <div className="text-xs font-medium text-muted">
                已签发密钥列表（共 <span className="text-foreground tabular-nums">{keys.length}</span> 把）
              </div>
              {keys.length === 0 ? (
                <div className="rounded-lg border border-separator bg-surface-secondary py-8 text-center text-xs text-muted">
                  该服务账号尚未签发任何 API 密钥。点击上方「签发新密钥」生成一次性接入凭据。
                </div>
              ) : (
                <div className="flex flex-col gap-2">
                  {keys.map((item) => {
                    const displayStatus = resolveKeyDisplayStatus(item)
                    const statusMeta = SERVICE_ACCOUNT_KEY_STATUS_META[displayStatus]
                    const canRevoke = canManageKeys && item.status === ServiceAccountKeyStatus.active

                    return (
                      <div
                        key={item.id}
                        className="flex flex-col gap-2 rounded-lg border border-separator bg-surface p-3 sm:flex-row sm:items-center sm:justify-between"
                      >
                        <div className="flex min-w-0 flex-1 flex-col gap-1.5">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="text-sm font-medium text-foreground">{item.name}</span>
                            <code className="rounded-sm border border-separator bg-surface-secondary px-1.5 py-0.5 font-mono text-xs text-muted">
                              {item.key_prefix}
                            </code>
                            <ProStatusDot tone={statusMeta.tone} label={statusMeta.label} />
                          </div>

                          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted">
                            <span className="tabular-nums">签发于：{formatDateTime(item.created_at)}</span>
                            <span className="tabular-nums">
                              有效期：{item.expires_at ? formatDateTime(item.expires_at) : '长期有效'}
                            </span>
                            <span className="tabular-nums">
                              最近使用：
                              {item.last_used_at
                                ? `${formatDateTime(item.last_used_at)}${item.last_used_ip ? `（${item.last_used_ip}）` : ''}`
                                : '尚未使用'}
                            </span>
                            {item.revoked_at ? (
                              <span className="text-danger tabular-nums">
                                吊销于：{formatDateTime(item.revoked_at)}
                              </span>
                            ) : null}
                          </div>

                          <div className="flex flex-wrap items-center gap-1 text-xs">
                            <span className="text-muted">来源 IP：</span>
                            {item.allowed_cidrs.length === 0 ? (
                              <span className="text-muted">不限</span>
                            ) : (
                              item.allowed_cidrs.map((cidr) => (
                                <ProChip key={cidr} tone="default">
                                  <span className="font-mono">{cidr}</span>
                                </ProChip>
                              ))
                            )}
                          </div>
                        </div>

                        {canRevoke ? (
                          <div className="flex shrink-0 items-center">
                            <Button
                              type="button"
                              size="sm"
                              variant="ghost"
                              className="shrink-0 whitespace-nowrap text-danger"
                              onPress={() => {
                                onRequestRevoke(item)
                              }}
                            >
                              <ShieldBan className="size-3.5" aria-hidden="true" />
                              吊销密钥
                            </Button>
                          </div>
                        ) : null}
                      </div>
                    )
                  })}
                </div>
              )}
            </div>
          </>
        )}
      </Modal.Body>

      <Modal.Footer className="shrink-0">
        <Button type="button" size="sm" variant="outline" onPress={onClose}>
          关闭
        </Button>
      </Modal.Footer>
    </>
  )
}

export function ServiceAccountKeysModal(props: ServiceAccountKeysModalProps) {
  const { serviceAccountId, onClose } = props
  const queryClient = useQueryClient()
  const revokeKeyMutation = useRevokeServiceAccountKey()
  const [revokeTarget, setRevokeTarget] = useState<ServiceAccountKeyItem | null>(null)
  const [banner, setBanner] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const handleClose = useCallback(() => {
    setRevokeTarget(null)
    setBanner(null)
    onClose()
  }, [onClose])

  const handleConfirmRevoke = async () => {
    if (!revokeTarget || !serviceAccountId) {
      return
    }
    const targetKey = revokeTarget
    setBanner(null)
    try {
      const res = await revokeKeyMutation.mutateAsync({
        serviceAccountId,
        keyId: targetKey.id,
      })
      if (res.status === 200) {
        setRevokeTarget(null)
        setBanner({
          status: 'success',
          message: `已立即吊销 API 密钥「${targetKey.name}」（${targetKey.key_prefix}）`,
        })
        await Promise.all([
          queryClient.invalidateQueries({ queryKey: getGetServiceAccountQueryKey(serviceAccountId) }),
          queryClient.invalidateQueries({ queryKey: getListServiceAccountsQueryKey() }),
        ])
      }
    } catch (error) {
      setRevokeTarget(null)
      const resolved = resolveServiceAccountActionError(error)
      if (resolved !== null) {
        setBanner({ status: 'danger', message: resolved.message })
        if (resolved.shouldRefresh) {
          await Promise.all([
            queryClient.invalidateQueries({ queryKey: getGetServiceAccountQueryKey(serviceAccountId) }),
            queryClient.invalidateQueries({ queryKey: getListServiceAccountsQueryKey() }),
          ])
        }
      }
    }
  }

  return (
    <>
      <Modal.Backdrop
        isOpen={serviceAccountId !== null}
        isDismissable={revokeTarget === null}
        isKeyboardDismissDisabled={revokeTarget !== null}
        onOpenChange={(open) => {
          if (!open && revokeTarget === null) {
            handleClose()
          }
        }}
      >
        <Modal.Container placement="center">
          <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[820px] flex-col overflow-hidden rounded-lg">
            {serviceAccountId !== null ? (
              <ServiceAccountKeysModalContent
                key={serviceAccountId}
                serviceAccountId={serviceAccountId}
                canManageKeys={props.canManageKeys}
                sessionManager={props.sessionManager}
                onClose={handleClose}
                onKeyIssued={props.onKeyIssued}
                onRequestRevoke={setRevokeTarget}
                banner={banner}
                onBannerChange={setBanner}
              />
            ) : null}
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>

      <AlertDialog.Backdrop
        isOpen={revokeTarget !== null}
        onOpenChange={(open) => {
          if (!open && !revokeKeyMutation.isPending) {
            setRevokeTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px] rounded-lg">
            <AlertDialog.Header>
              <AlertDialog.Icon status="danger" />
              <AlertDialog.Heading>确认吊销此 API 密钥？</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body>
              <p className="text-sm text-foreground">
                即将吊销密钥「<strong>{revokeTarget?.name}</strong>」（
                <span className="font-mono">{revokeTarget?.key_prefix}</span>
                ）。吊销后立即生效且不可恢复，使用该密钥的外部程序请求将被拒绝。
              </p>
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                isDisabled={revokeKeyMutation.isPending}
                onPress={() => {
                  setRevokeTarget(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="danger"
                isPending={revokeKeyMutation.isPending}
                onPress={() => {
                  void handleConfirmRevoke()
                }}
              >
                确认吊销
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </>
  )
}
