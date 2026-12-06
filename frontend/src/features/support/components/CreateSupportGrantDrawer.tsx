import { Alert, Button, Checkbox, Drawer, Input, Label, Radio, RadioGroup, Spinner, TextArea } from '@heroui/react'
import { ShieldCheck } from 'lucide-react'
import { useMemo, useState } from 'react'

import { ErrorCode, SupportMaxFieldLevel, type SupportAccessGrantItem } from '@/api/generated/model'
import { FormField, parseValidationDetail } from '@/components/common'
import { flattenDepartmentTree } from '@/features/org'
import { SUPPORT_DEFAULT_MAX_HOURS, SUPPORT_MAX_FIELD_LEVEL_LABELS } from '@/features/support/constants'
import {
  useCreateSupportAccessGrant,
  useSupportAccessCandidatesQuery,
  useSupportDepartmentTreeQuery,
  useSupportPermissionCatalogQuery,
} from '@/features/support/hooks'
import {
  filterSupportReadablePermissionGroups,
  resolveSupportActionError,
} from '@/features/support/utils/support-helpers'
import { ApiError } from '@/lib/api-client'
import { parseShanghaiDateTimeLocalToIso, toShanghaiDateTimeLocalValue } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface CreateSupportGrantDrawerProps {
  isOpen: boolean
  maxHours?: number
  sessionManager?: SessionManager
  onClose: () => void
  onCreated: (grant: SupportAccessGrantItem) => void
}

interface SupportFieldErrors {
  platform_admin_account_id?: string
  permission_codes?: string
  department_ids?: string
  expires_at?: string
  reason?: string
}

function defaultExpiryLocalValue(hours = 2): string {
  return toShanghaiDateTimeLocalValue(new Date(Date.now() + hours * 3_600 * 1_000))
}

function buildExpiryLocalAfterHours(hours: number, maxHours: number): string {
  const clampedHours = Math.min(hours, maxHours)
  return toShanghaiDateTimeLocalValue(new Date(Date.now() + clampedHours * 3_600 * 1_000))
}

export function CreateSupportGrantDrawer({
  isOpen,
  maxHours = SUPPORT_DEFAULT_MAX_HOURS,
  sessionManager = defaultSessionManager,
  onClose,
  onCreated,
}: CreateSupportGrantDrawerProps) {
  const candidatesQuery = useSupportAccessCandidatesQuery(sessionManager, { enabled: isOpen })
  const permCatalogQuery = useSupportPermissionCatalogQuery(sessionManager, { enabled: isOpen })
  const deptTreeQuery = useSupportDepartmentTreeQuery(sessionManager, { enabled: isOpen })
  const createMutation = useCreateSupportAccessGrant()

  const [adminAccountId, setAdminAccountId] = useState('')
  const [selectedPermissions, setSelectedPermissions] = useState<string[]>([])
  const [selectedDepartmentIds, setSelectedDepartmentIds] = useState<string[]>([])
  const [maxFieldLevel, setMaxFieldLevel] = useState<SupportMaxFieldLevel>(SupportMaxFieldLevel.mask)
  const [expiresAtLocal, setExpiresAtLocal] = useState<string>(() => defaultExpiryLocalValue(2))
  const [reason, setReason] = useState('')
  const [fieldErrors, setFieldErrors] = useState<SupportFieldErrors>({})
  const [submitError, setSubmitError] = useState<string | null>(null)

  const candidates = useMemo(
    () => (candidatesQuery.data?.status === 200 ? candidatesQuery.data.data.items : []),
    [candidatesQuery.data],
  )
  const readablePermGroups = useMemo(() => {
    const raw = permCatalogQuery.data?.status === 200 ? permCatalogQuery.data.data : []
    return filterSupportReadablePermissionGroups(raw)
  }, [permCatalogQuery.data])

  const flatDepartments = useMemo(() => {
    const root = deptTreeQuery.data?.status === 200 ? deptTreeQuery.data.data.root : null
    return root ? flattenDepartmentTree(root) : []
  }, [deptTreeQuery.data])

  const permissionTitleByCode = useMemo(() => {
    const map = new Map<string, string>()
    for (const group of readablePermGroups) {
      for (const perm of group.permissions) {
        map.set(perm.code, perm.title)
      }
    }
    return map
  }, [readablePermGroups])

  const departmentNameById = useMemo(() => {
    const map = new Map<string, string>()
    for (const entry of flatDepartments) {
      map.set(entry.node.department_id, entry.node.name)
    }
    return map
  }, [flatDepartments])

  const isPending = createMutation.isPending

  const togglePermission = (code: string, checked: boolean) => {
    setSelectedPermissions((prev) => {
      const next = new Set(prev)
      if (checked) {
        next.add(code)
      } else {
        next.delete(code)
      }
      return Array.from(next)
    })
    setFieldErrors((prev) => ({ ...prev, permission_codes: undefined }))
  }

  const toggleDepartment = (deptId: string, checked: boolean) => {
    setSelectedDepartmentIds((prev) => {
      const next = new Set(prev)
      if (checked) {
        next.add(deptId)
      } else {
        next.delete(deptId)
      }
      return Array.from(next)
    })
    setFieldErrors((prev) => ({ ...prev, department_ids: undefined }))
  }

  const applyQuickDuration = (hours: number) => {
    setExpiresAtLocal(buildExpiryLocalAfterHours(hours, maxHours))
    setFieldErrors((prev) => ({ ...prev, expires_at: undefined }))
  }

  const handleSubmit = async () => {
    const errors: SupportFieldErrors = {}
    if (!adminAccountId) {
      errors.platform_admin_account_id = '请选择被授权的平台管理员'
    }
    if (selectedPermissions.length === 0) {
      errors.permission_codes = '请至少选择 1 项只读权限码'
    }
    const isoExpires = parseShanghaiDateTimeLocalToIso(expiresAtLocal)
    if (isoExpires === null) {
      errors.expires_at = '请选择有效的到期时间（Asia/Shanghai）'
    } else {
      const targetMs = new Date(isoExpires).getTime()
      const nowMs = Date.now()
      if (targetMs <= nowMs) {
        errors.expires_at = '到期时间必须晚于当前时间'
      } else if (targetMs > nowMs + maxHours * 3_600 * 1_000 + 5_000) {
        errors.expires_at = `排障授权有效期不得超过上限 ${String(maxHours)} 小时`
      }
    }
    const trimmedReason = reason.trim()
    if (trimmedReason.length === 0 || trimmedReason.length > 200) {
      errors.reason = '请填写 1–200 个字符的排障原因'
    }

    if (Object.values(errors).some(Boolean)) {
      setFieldErrors(errors)
      return
    }

    setFieldErrors({})
    setSubmitError(null)

    try {
      const res = await createMutation.mutateAsync({
        data: {
          platform_admin_account_id: adminAccountId,
          permission_codes: selectedPermissions,
          department_ids: selectedDepartmentIds,
          max_field_level: maxFieldLevel,
          expires_at: isoExpires as string,
          reason: trimmedReason,
        },
      })
      if (res.status === 201) {
        onCreated(res.data)
      }
    } catch (error) {
      if (error instanceof ApiError && error.code === ErrorCode.VALIDATION_FAILED) {
        const parsedFields = parseValidationDetail(error.detail)
        const nextFieldErrors: SupportFieldErrors = {}
        const unmatched: string[] = []
        for (const item of parsedFields.items) {
          const fieldName = item.candidates[0]
          if (
            fieldName === 'platform_admin_account_id' ||
            fieldName === 'permission_codes' ||
            fieldName === 'department_ids' ||
            fieldName === 'expires_at' ||
            fieldName === 'reason'
          ) {
            nextFieldErrors[fieldName] = item.message
          } else {
            unmatched.push(item.message)
          }
        }
        if (Object.keys(nextFieldErrors).length > 0) {
          setFieldErrors(nextFieldErrors)
        }
        if (unmatched.length > 0) {
          setSubmitError(unmatched.join('；'))
        } else if (Object.keys(nextFieldErrors).length === 0) {
          setSubmitError(error.response.message || '提交参数校验失败，请检查后重试')
        }
        return
      }

      const resolved = resolveSupportActionError(error, { permissionTitleByCode, departmentNameById })
      if (resolved === null) {
        return
      }
      if (resolved.field) {
        setFieldErrors((prev) => ({ ...prev, [resolved.field as keyof SupportFieldErrors]: resolved.message }))
      }
      setSubmitError(resolved.message)
    }
  }

  return (
    <Drawer.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open && !isPending) {
          onClose()
        }
      }}
    >
      <Drawer.Content placement="right" className="max-w-[580px]">
        <Drawer.Dialog>
          <Drawer.CloseTrigger />
          <Drawer.Header>
            <Drawer.Heading className="flex items-center gap-2 text-base font-semibold text-foreground">
              <ShieldCheck className="size-4 text-accent" aria-hidden="true" />
              发起平台排障限时授权
            </Drawer.Heading>
          </Drawer.Header>

          <Drawer.Body className="flex flex-col gap-4">
            <p className="text-xs leading-5 text-muted">
              平台管理员默认无法访问本租户业务数据。排障授权仅允许授予您本人拥有的非授权管理类只读权限，最高敏感字段级别仅限脱敏或隐藏，到期自动失效且全程写入租户审计。
            </p>

            {submitError !== null ? (
              <Alert status="danger" role="alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Description>{submitError}</Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}

            <FormField
              label="被授权平台管理员"
              htmlFor="support-admin-select"
              required
              error={fieldErrors.platform_admin_account_id}
            >
              {candidatesQuery.isPending ? (
                <div className="flex items-center gap-2 py-2 text-xs text-muted">
                  <Spinner size="sm" />
                  <span>正在加载可用平台管理员…</span>
                </div>
              ) : (
                <select
                  id="support-admin-select"
                  aria-label="被授权平台管理员"
                  value={adminAccountId}
                  disabled={isPending}
                  onChange={(event) => {
                    setAdminAccountId(event.target.value)
                    setFieldErrors((prev) => ({ ...prev, platform_admin_account_id: undefined }))
                  }}
                  className="h-9 w-full rounded-md border border-separator bg-surface px-3 text-sm text-foreground focus-visible:outline-2 focus-visible:outline-accent disabled:opacity-60"
                >
                  <option value="">请选择平台管理员</option>
                  {candidates.map((admin) => (
                    <option key={admin.account_id} value={admin.account_id}>
                      {admin.display_name}（{admin.username}）
                    </option>
                  ))}
                </select>
              )}
            </FormField>

            <FormField
              label="只读权限码范围"
              required
              description="仅列出非授权管理类的只读权限码（:read），且不得超出您本人当前持有的权限"
              error={fieldErrors.permission_codes}
            >
              {permCatalogQuery.isPending ? (
                <div className="flex items-center gap-2 py-2 text-xs text-muted">
                  <Spinner size="sm" />
                  <span>正在加载只读权限目录…</span>
                </div>
              ) : readablePermGroups.length === 0 ? (
                <p className="text-xs text-muted">暂无可授予的只读权限码</p>
              ) : (
                <div className="flex max-h-56 flex-col gap-3 overflow-y-auto rounded-md border border-separator bg-surface-secondary p-3">
                  {readablePermGroups.map((group) => (
                    <div key={group.module} className="flex flex-col gap-1.5">
                      <span className="text-xs font-semibold text-foreground">{group.module_title}</span>
                      <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                        {group.permissions.map((perm) => (
                          <Checkbox
                            key={perm.code}
                            isSelected={selectedPermissions.includes(perm.code)}
                            isDisabled={isPending}
                            onChange={(checked) => {
                              togglePermission(perm.code, checked)
                            }}
                          >
                            <Checkbox.Content className="text-xs text-foreground">
                              <Checkbox.Control>
                                <Checkbox.Indicator />
                              </Checkbox.Control>
                              <span>{perm.title}</span>
                            </Checkbox.Content>
                          </Checkbox>
                        ))}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </FormField>

            <FormField label="部门范围（选填，留空表示本人全部生效域）" error={fieldErrors.department_ids}>
              {deptTreeQuery.isPending ? (
                <div className="flex items-center gap-2 py-2 text-xs text-muted">
                  <Spinner size="sm" />
                  <span>正在加载部门树…</span>
                </div>
              ) : flatDepartments.length === 0 ? (
                <p className="text-xs text-muted">留空将覆盖您本人的全部生效部门域</p>
              ) : (
                <div className="flex max-h-40 flex-col gap-1.5 overflow-y-auto rounded-md border border-separator bg-surface-secondary p-2.5">
                  {flatDepartments.map((entry) => (
                    <div key={entry.node.department_id} style={{ paddingLeft: `${String(entry.depth * 14)}px` }}>
                      <Checkbox
                        isSelected={selectedDepartmentIds.includes(entry.node.department_id)}
                        isDisabled={isPending}
                        onChange={(checked) => {
                          toggleDepartment(entry.node.department_id, checked)
                        }}
                      >
                        <Checkbox.Content className="text-xs text-foreground">
                          <Checkbox.Control>
                            <Checkbox.Indicator />
                          </Checkbox.Control>
                          <span>{entry.node.name}</span>
                        </Checkbox.Content>
                      </Checkbox>
                    </div>
                  ))}
                </div>
              )}
            </FormField>

            <div className="rounded-md border border-separator bg-surface-secondary p-3">
              <RadioGroup
                value={maxFieldLevel}
                isDisabled={isPending}
                onChange={(val) => {
                  if (val === SupportMaxFieldLevel.mask || val === SupportMaxFieldLevel.hide) {
                    setMaxFieldLevel(val)
                  }
                }}
              >
                <Label className="text-xs font-semibold text-foreground">敏感字段可见上限</Label>
                <div className="mt-1.5 flex flex-col gap-2">
                  <Radio value={SupportMaxFieldLevel.mask}>
                    <Radio.Control>
                      <Radio.Indicator />
                    </Radio.Control>
                    <Radio.Content>
                      <Label className="text-xs text-foreground">
                        {SUPPORT_MAX_FIELD_LEVEL_LABELS[SupportMaxFieldLevel.mask]}
                      </Label>
                    </Radio.Content>
                  </Radio>
                  <Radio value={SupportMaxFieldLevel.hide}>
                    <Radio.Control>
                      <Radio.Indicator />
                    </Radio.Control>
                    <Radio.Content>
                      <Label className="text-xs text-foreground">
                        {SUPPORT_MAX_FIELD_LEVEL_LABELS[SupportMaxFieldLevel.hide]}
                      </Label>
                    </Radio.Content>
                  </Radio>
                </div>
              </RadioGroup>
            </div>

            <FormField
              label="到期时间（Asia/Shanghai）"
              htmlFor="support-expires-at"
              required
              description={`最长有效期不超过 ${String(maxHours)} 小时，到期后自动失效`}
              error={fieldErrors.expires_at}
            >
              <div className="flex flex-col gap-2">
                <Input
                  id="support-expires-at"
                  type="datetime-local"
                  step={1}
                  value={expiresAtLocal}
                  disabled={isPending}
                  onChange={(event) => {
                    setExpiresAtLocal(event.target.value)
                    setFieldErrors((prev) => ({ ...prev, expires_at: undefined }))
                  }}
                />
                <div className="flex flex-wrap gap-1.5">
                  {[1, 4, 12, 24]
                    .filter((h) => h <= maxHours)
                    .map((hours) => (
                      <Button
                        key={hours}
                        type="button"
                        size="sm"
                        variant="outline"
                        isDisabled={isPending}
                        onPress={() => {
                          applyQuickDuration(hours)
                        }}
                      >
                        {String(hours)} 小时后
                      </Button>
                    ))}
                </div>
              </div>
            </FormField>

            <FormField label="授权原因" htmlFor="support-reason" required error={fieldErrors.reason}>
              <TextArea
                id="support-reason"
                rows={3}
                value={reason}
                disabled={isPending}
                placeholder="请说明本次排障需要访问的原因与工单号（1–200 字）"
                onChange={(event) => {
                  setReason(event.target.value)
                  setFieldErrors((prev) => ({ ...prev, reason: undefined }))
                }}
              />
            </FormField>
          </Drawer.Body>

          <Drawer.Footer className="flex justify-end gap-2 border-t border-separator">
            <Button type="button" size="sm" variant="outline" isDisabled={isPending} onPress={onClose}>
              取消
            </Button>
            <Button
              type="button"
              size="sm"
              variant="primary"
              isPending={isPending}
              onPress={() => {
                void handleSubmit()
              }}
            >
              确认授权
            </Button>
          </Drawer.Footer>
        </Drawer.Dialog>
      </Drawer.Content>
    </Drawer.Backdrop>
  )
}
