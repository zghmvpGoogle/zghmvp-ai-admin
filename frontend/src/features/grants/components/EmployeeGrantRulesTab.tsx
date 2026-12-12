import { Alert, Button, CloseButton, Spinner } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Ban, Plus, Sparkles, Trash2 } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  FieldPolicyLevel,
  TenantDenyRuleType,
  TenantDirectGrantType,
  type DenyRuleItem,
  type DirectGrantItem,
} from '@/api/generated/model'
import { Can, hasPermission } from '@/components/common/Can'
import { ProChip } from '@/components/common/ProChip'
import { INCOMPLETE_DATETIME_ERROR, ProDateTimePicker } from '@/components/common/ProDateTimePicker'
import { ProSelect } from '@/components/common/ProSelect'
import { GRANT_FIELD_DENY_LABELS, GRANT_FIELD_LEVEL_LABELS, GRANT_PERMISSIONS } from '@/features/grants/constants'
import {
  getGetEmployeeEffectivePermissionsQueryKey,
  getListEmployeeGrantRulesQueryKey,
  useCreateDenyRule,
  useCreateDirectGrant,
  useDeleteDenyRule,
  useDeleteDirectGrant,
  useEmployeeGrantRulesQuery,
  useGrantsDepartmentTreeQuery,
  useGrantsFieldCatalogQuery,
  useGrantsPermissionCatalogQuery,
} from '@/features/grants/hooks'
import { resolveGrantError } from '@/features/grants/utils/grant-helpers'
import { flattenDepartmentTree } from '@/features/org/utils/department-tree'
import { formatDateTime, formatRemainingDuration, parseShanghaiDateTimeLocalToIso } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface EmployeeGrantRulesTabProps {
  employeeId: string
  sessionManager?: SessionManager
  onChanged?: () => void
}

export function EmployeeGrantRulesTab({
  employeeId,
  sessionManager = defaultSessionManager,
  onChanged,
}: EmployeeGrantRulesTabProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canManage = hasPermission(permissions, GRANT_PERMISSIONS.ruleUpdate)

  const rulesQuery = useEmployeeGrantRulesQuery(employeeId, sessionManager)
  const permCatalogQuery = useGrantsPermissionCatalogQuery(sessionManager, { enabled: canManage })
  const fieldCatalogQuery = useGrantsFieldCatalogQuery(sessionManager, { enabled: canManage })
  const deptTreeQuery = useGrantsDepartmentTreeQuery(sessionManager, { enabled: canManage })

  const createDirectMutation = useCreateDirectGrant()
  const deleteDirectMutation = useDeleteDirectGrant()
  const createDenyMutation = useCreateDenyRule()
  const deleteDenyMutation = useDeleteDenyRule()

  // Direct grant form state
  const [dgDeptId, setDgDeptId] = useState('')
  const [dgType, setDgType] = useState<TenantDirectGrantType>(TenantDirectGrantType.permission)
  const [dgPermCode, setDgPermCode] = useState('')
  const [dgFieldKey, setDgFieldKey] = useState('')
  const [dgFieldLevel, setDgFieldLevel] = useState<FieldPolicyLevel>(FieldPolicyLevel.plain)
  const [dgExpiresLocal, setDgExpiresLocal] = useState('')
  const [dgExpiresIncomplete, setDgExpiresIncomplete] = useState(false)
  const [dgExpiresError, setDgExpiresError] = useState<string | null>(null)

  // Deny rule form state
  const [drDeptId, setDrDeptId] = useState('')
  const [drType, setDrType] = useState<TenantDenyRuleType>(TenantDenyRuleType.permission)
  const [drPermCode, setDrPermCode] = useState('')
  const [drFieldKey, setDrFieldKey] = useState('')
  const [drDeniedLevel, setDrDeniedLevel] = useState<FieldPolicyLevel>(FieldPolicyLevel.plain)

  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const flatDepartments = useMemo(() => {
    const root = deptTreeQuery.data?.status === 200 ? deptTreeQuery.data.data.root : null
    return root ? flattenDepartmentTree(root) : []
  }, [deptTreeQuery.data])

  const permGroups = useMemo(
    () => (permCatalogQuery.data?.status === 200 ? permCatalogQuery.data.data : []),
    [permCatalogQuery.data],
  )
  const fieldCatalog = useMemo(
    () => (fieldCatalogQuery.data?.status === 200 ? fieldCatalogQuery.data.data : []),
    [fieldCatalogQuery.data],
  )

  const permissionTitleByCode = useMemo(() => {
    const map = new Map<string, string>()
    for (const g of permGroups) {
      for (const p of g.permissions) {
        map.set(p.code, p.title)
      }
    }
    return map
  }, [permGroups])

  const departmentNameById = useMemo(() => {
    const map = new Map<string, string>()
    for (const entry of flatDepartments) {
      map.set(entry.node.department_id, entry.node.name)
    }
    return map
  }, [flatDepartments])

  const refreshRules = async () => {
    await queryClient.invalidateQueries({ queryKey: getListEmployeeGrantRulesQueryKey(employeeId) })
    await queryClient.invalidateQueries({ queryKey: getGetEmployeeEffectivePermissionsQueryKey(employeeId) })
    onChanged?.()
  }

  const isMutating =
    createDirectMutation.isPending ||
    deleteDirectMutation.isPending ||
    createDenyMutation.isPending ||
    deleteDenyMutation.isPending

  const handleAddDirectGrant = async () => {
    if (!dgDeptId) {
      setFeedback({ status: 'danger', message: '请选择直接授权的生效部门域' })
      return
    }
    if (dgType === TenantDirectGrantType.permission && !dgPermCode) {
      setFeedback({ status: 'danger', message: '请选择要直接授予的权限码' })
      return
    }
    if (dgType === TenantDirectGrantType.field && !dgFieldKey) {
      setFeedback({ status: 'danger', message: '请选择要直接授予的敏感字段' })
      return
    }
    if (dgExpiresIncomplete) {
      setDgExpiresError(INCOMPLETE_DATETIME_ERROR)
      setFeedback({ status: 'danger', message: INCOMPLETE_DATETIME_ERROR })
      return
    }
    let expiresAtIso: string | null = null
    if (dgExpiresLocal.trim()) {
      expiresAtIso = parseShanghaiDateTimeLocalToIso(dgExpiresLocal)
      if (expiresAtIso === null) {
        setDgExpiresError('到期时间格式无效')
        setFeedback({ status: 'danger', message: '到期时间格式无效' })
        return
      }
    }
    setDgExpiresError(null)
    setFeedback(null)
    try {
      const res = await createDirectMutation.mutateAsync({
        data: {
          employee_id: employeeId,
          department_id: dgDeptId,
          grant_type: dgType,
          permission_code: dgType === TenantDirectGrantType.permission ? dgPermCode : null,
          field_key: dgType === TenantDirectGrantType.field ? dgFieldKey : null,
          level: dgType === TenantDirectGrantType.field ? dgFieldLevel : null,
          expires_at: expiresAtIso,
        },
      })
      if (res.status === 201) {
        setDgPermCode('')
        setDgExpiresLocal('')
        setDgExpiresIncomplete(false)
        setDgExpiresError(null)
        setFeedback({ status: 'success', message: '已新增直接授权（非角色来源）' })
        void refreshRules()
      }
    } catch (error) {
      const resolved = resolveGrantError(error, { permissionTitleByCode, departmentNameById })
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
      }
    }
  }

  const handleDeleteDirectGrant = async (item: DirectGrantItem) => {
    setFeedback(null)
    try {
      const res = await deleteDirectMutation.mutateAsync({ grantId: item.grant_id })
      if (res.status === 204) {
        setFeedback({ status: 'success', message: '已撤销该直接授权' })
        void refreshRules()
      }
    } catch (error) {
      const resolved = resolveGrantError(error, { permissionTitleByCode, departmentNameById })
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
      }
    }
  }

  const handleAddDenyRule = async () => {
    if (drType === TenantDenyRuleType.permission && !drPermCode) {
      setFeedback({ status: 'danger', message: '请选择要显式拒绝的权限码' })
      return
    }
    if (drType === TenantDenyRuleType.field && !drFieldKey) {
      setFeedback({ status: 'danger', message: '请选择要压降的敏感字段' })
      return
    }
    setFeedback(null)
    try {
      const res = await createDenyMutation.mutateAsync({
        data: {
          employee_id: employeeId,
          department_id: drDeptId || null,
          rule_type: drType,
          permission_code: drType === TenantDenyRuleType.permission ? drPermCode : null,
          field_key: drType === TenantDenyRuleType.field ? drFieldKey : null,
          denied_level: drType === TenantDenyRuleType.field ? drDeniedLevel : null,
        },
      })
      if (res.status === 201) {
        setDrPermCode('')
        setFeedback({ status: 'success', message: '已新增成员拒绝规则（同域拒绝优先于允许）' })
        void refreshRules()
      }
    } catch (error) {
      const resolved = resolveGrantError(error, { permissionTitleByCode, departmentNameById })
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
      }
    }
  }

  const handleDeleteDenyRule = async (rule: DenyRuleItem) => {
    setFeedback(null)
    try {
      const res = await deleteDenyMutation.mutateAsync({ ruleId: rule.rule_id })
      if (res.status === 204) {
        setFeedback({ status: 'success', message: '已删除该成员拒绝规则' })
        void refreshRules()
      }
    } catch (error) {
      const resolved = resolveGrantError(error, { permissionTitleByCode, departmentNameById })
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
      }
    }
  }

  if (rulesQuery.isPending) {
    return (
      <div className="flex min-h-40 flex-col items-center justify-center gap-2">
        <Spinner size="sm" />
        <span className="text-xs text-muted">正在加载直接授权与拒绝规则…</span>
      </div>
    )
  }

  if (rulesQuery.isError) {
    return (
      <Alert status="danger" role="alert">
        <Alert.Indicator />
        <Alert.Content>
          <Alert.Description>加载员工直接授权与拒绝规则失败，请稍后重试。</Alert.Description>
        </Alert.Content>
      </Alert>
    )
  }

  const directGrants = rulesQuery.data.status === 200 ? rulesQuery.data.data.direct_grants : []
  const denyRules = rulesQuery.data.status === 200 ? rulesQuery.data.data.deny_rules : []

  return (
    <div className="flex flex-col gap-5">
      {feedback !== null ? (
        <Alert status={feedback.status} role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Description>{feedback.message}</Alert.Description>
          </Alert.Content>
          <CloseButton
            aria-label="关闭授权规则提示"
            onPress={() => {
              setFeedback(null)
            }}
          />
        </Alert>
      ) : null}

      <section aria-label="直接授权" className="flex flex-col gap-2.5">
        <div className="flex items-center justify-between gap-2">
          <h3 className="flex items-center gap-1.5 text-sm font-semibold text-foreground">
            <Sparkles className="size-4 text-warning-soft-foreground" aria-hidden="true" />
            直接授权
            <ProChip tone="warning">非角色来源</ProChip>
          </h3>
          <span className="text-xs text-muted tabular-nums">共 {String(directGrants.length)} 条</span>
        </div>

        {directGrants.length === 0 ? (
          <div className="rounded-md border border-separator bg-surface-secondary px-3 py-4 text-center text-xs text-muted">
            该员工当前没有例外直接授权
          </div>
        ) : (
          <div className="flex flex-col divide-y divide-separator rounded-md border border-separator bg-surface">
            {directGrants.map((grant) => (
              <div
                key={grant.grant_id}
                data-testid={`direct-grant-row-${grant.grant_id}`}
                className="flex flex-wrap items-center justify-between gap-2 px-3 py-2.5 text-xs"
              >
                <div className="flex flex-wrap items-center gap-1.5">
                  <ProChip tone="warning">非角色来源</ProChip>
                  <ProChip tone="accent">部门域：{grant.department.name}</ProChip>
                  {grant.grant_type === TenantDirectGrantType.permission ? (
                    <span className="font-medium text-foreground">
                      {grant.permission_title ?? grant.permission_code}
                    </span>
                  ) : (
                    <span className="font-medium text-foreground">
                      {grant.field_title ?? grant.field_key} →{' '}
                      {grant.level ? GRANT_FIELD_LEVEL_LABELS[grant.level] : '—'}
                    </span>
                  )}
                  {grant.expires_at ? (
                    <ProChip tone={grant.expired ? 'danger' : 'default'}>
                      {grant.expired
                        ? `已到期（${formatDateTime(grant.expires_at)}）`
                        : `临时 · ${formatDateTime(grant.expires_at)}（${formatRemainingDuration(grant.expires_at)}）`}
                    </ProChip>
                  ) : null}
                </div>
                <Can permission={GRANT_PERMISSIONS.ruleUpdate}>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="px-2 text-xs text-danger"
                    isDisabled={isMutating}
                    onPress={() => {
                      void handleDeleteDirectGrant(grant)
                    }}
                  >
                    <Trash2 className="size-3.5" aria-hidden="true" />
                    撤销
                  </Button>
                </Can>
              </div>
            ))}
          </div>
        )}

        <Can permission={GRANT_PERMISSIONS.ruleUpdate}>
          <div className="flex flex-col gap-2.5 rounded-md border border-separator bg-surface-secondary p-3">
            <span className="text-xs font-medium text-foreground">新增直接授权（覆盖所选部门及下级）</span>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <ProSelect
                aria-label="直接授权部门域"
                placeholder="选择部门域"
                value={dgDeptId}
                disabled={isMutating}
                onChange={(nextValue) => {
                  setDgDeptId(nextValue)
                }}
                options={flatDepartments.map((entry) => ({
                  value: entry.node.department_id,
                  label: `${entry.depth > 0 ? `${'　'.repeat(entry.depth)}└ ` : ''}${entry.node.name}`,
                }))}
              />

              <ProSelect
                aria-label="直接授权类型"
                value={dgType}
                disabled={isMutating}
                onChange={(nextValue) => {
                  setDgType(nextValue as TenantDirectGrantType)
                }}
                options={[
                  { value: TenantDirectGrantType.permission, label: '功能权限码' },
                  { value: TenantDirectGrantType.field, label: '敏感字段级别' },
                ]}
              />
            </div>

            {dgType === TenantDirectGrantType.permission ? (
              <ProSelect
                aria-label="直接授权权限码"
                placeholder="请选择权限码"
                value={dgPermCode}
                disabled={isMutating}
                onChange={(nextValue) => {
                  setDgPermCode(nextValue)
                }}
                options={permGroups.flatMap((group) =>
                  group.permissions.map((perm) => ({
                    value: perm.code,
                    label: `${perm.title}（${perm.code}）`,
                    description: group.module_title,
                  })),
                )}
              />
            ) : (
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <ProSelect
                  aria-label="直接授权敏感字段"
                  placeholder="请选择敏感字段"
                  value={dgFieldKey}
                  disabled={isMutating}
                  onChange={(nextValue) => {
                    setDgFieldKey(nextValue)
                  }}
                  options={fieldCatalog.map((f) => ({
                    value: f.field_key,
                    label: f.title,
                  }))}
                />
                <ProSelect
                  aria-label="直接授权字段级别"
                  value={dgFieldLevel}
                  disabled={isMutating}
                  onChange={(nextValue) => {
                    setDgFieldLevel(nextValue as FieldPolicyLevel)
                  }}
                  options={[
                    { value: FieldPolicyLevel.plain, label: '明文' },
                    { value: FieldPolicyLevel.mask, label: '脱敏' },
                    { value: FieldPolicyLevel.hide, label: '隐藏' },
                  ]}
                />
              </div>
            )}

            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex min-w-0 flex-wrap items-center gap-2">
                <label htmlFor="dg-expires-at" className="text-xs whitespace-nowrap text-muted">
                  可选到期时间
                </label>
                <ProDateTimePicker
                  id="dg-expires-at"
                  aria-label="可选到期时间"
                  value={dgExpiresLocal}
                  disabled={isMutating}
                  isInvalid={Boolean(dgExpiresError)}
                  error={dgExpiresError}
                  onChange={(nextValue) => {
                    setDgExpiresLocal(nextValue)
                    setDgExpiresIncomplete(false)
                    setDgExpiresError(null)
                    setFeedback((prev) => (prev?.message === INCOMPLETE_DATETIME_ERROR ? null : prev))
                  }}
                  onIncompleteChange={(incomplete) => {
                    setDgExpiresIncomplete(incomplete)
                    if (!incomplete) {
                      setDgExpiresError(null)
                      setFeedback((prev) => (prev?.message === INCOMPLETE_DATETIME_ERROR ? null : prev))
                    }
                  }}
                  fullWidth={false}
                  className="w-56"
                />
              </div>
              <Button
                type="button"
                size="sm"
                variant="primary"
                isDisabled={isMutating}
                isPending={createDirectMutation.isPending}
                onPress={() => {
                  void handleAddDirectGrant()
                }}
              >
                <Plus className="size-3.5" aria-hidden="true" />
                添加直接授权
              </Button>
            </div>
          </div>
        </Can>
      </section>

      <section aria-label="成员拒绝规则" className="flex flex-col gap-2.5">
        <div className="flex items-center justify-between gap-2">
          <h3 className="flex items-center gap-1.5 text-sm font-semibold text-foreground">
            <Ban className="size-4 text-danger" aria-hidden="true" />
            显式拒绝规则
          </h3>
          <span className="text-xs whitespace-nowrap text-muted tabular-nums">共 {String(denyRules.length)} 条</span>
        </div>
        <p className="text-xs text-muted">同域拒绝优先于允许</p>

        {denyRules.length === 0 ? (
          <div className="rounded-md border border-separator bg-surface-secondary px-3 py-4 text-center text-xs text-muted">
            该员工当前没有显式拒绝规则
          </div>
        ) : (
          <div className="flex flex-col divide-y divide-separator rounded-md border border-separator bg-surface">
            {denyRules.map((rule) => (
              <div
                key={rule.rule_id}
                data-testid={`deny-rule-row-${rule.rule_id}`}
                className="flex flex-wrap items-center justify-between gap-2 px-3 py-2.5 text-xs"
              >
                <div className="flex flex-wrap items-center gap-1.5">
                  <ProChip tone="danger">拒绝</ProChip>
                  <ProChip>{rule.department ? `部门域：${rule.department.name}` : '不限域（全域）'}</ProChip>
                  {rule.rule_type === TenantDenyRuleType.permission ? (
                    <span className="font-medium text-foreground">
                      禁止权限：{rule.permission_title ?? rule.permission_code}
                    </span>
                  ) : (
                    <span className="font-medium text-foreground">
                      {rule.field_title ?? rule.field_key} ·{' '}
                      {rule.denied_level === FieldPolicyLevel.plain
                        ? GRANT_FIELD_DENY_LABELS.plain
                        : rule.denied_level === FieldPolicyLevel.mask
                          ? GRANT_FIELD_DENY_LABELS.mask
                          : String(rule.denied_level)}
                    </span>
                  )}
                </div>
                <Can permission={GRANT_PERMISSIONS.ruleUpdate}>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="px-2 text-xs text-danger"
                    isDisabled={isMutating}
                    onPress={() => {
                      void handleDeleteDenyRule(rule)
                    }}
                  >
                    <Trash2 className="size-3.5" aria-hidden="true" />
                    删除
                  </Button>
                </Can>
              </div>
            ))}
          </div>
        )}

        <Can permission={GRANT_PERMISSIONS.ruleUpdate}>
          <div className="flex flex-col gap-2.5 rounded-md border border-separator bg-surface-secondary p-3">
            <span className="text-xs font-medium text-foreground">新增成员拒绝规则</span>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <ProSelect
                aria-label="拒绝规则部门域"
                value={drDeptId}
                disabled={isMutating}
                onChange={(nextValue) => {
                  setDrDeptId(nextValue)
                }}
                options={[
                  { value: '', label: '不限域（全部部门及 @self）' },
                  ...flatDepartments.map((entry) => ({
                    value: entry.node.department_id,
                    label: `${entry.depth > 0 ? `${'　'.repeat(entry.depth)}└ ` : ''}${entry.node.name}`,
                  })),
                ]}
              />

              <ProSelect
                aria-label="拒绝规则类型"
                value={drType}
                disabled={isMutating}
                onChange={(nextValue) => {
                  setDrType(nextValue as TenantDenyRuleType)
                }}
                options={[
                  { value: TenantDenyRuleType.permission, label: '禁止权限码' },
                  { value: TenantDenyRuleType.field, label: '压降敏感字段级别' },
                ]}
              />
            </div>

            {drType === TenantDenyRuleType.permission ? (
              <ProSelect
                aria-label="拒绝权限码"
                placeholder="请选择要拒绝的权限码"
                value={drPermCode}
                disabled={isMutating}
                onChange={(nextValue) => {
                  setDrPermCode(nextValue)
                }}
                options={permGroups.flatMap((group) =>
                  group.permissions.map((perm) => ({
                    value: perm.code,
                    label: `${perm.title}（${perm.code}）`,
                    description: group.module_title,
                  })),
                )}
              />
            ) : (
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <ProSelect
                  aria-label="拒绝敏感字段"
                  placeholder="请选择敏感字段"
                  value={drFieldKey}
                  disabled={isMutating}
                  onChange={(nextValue) => {
                    setDrFieldKey(nextValue)
                  }}
                  options={fieldCatalog.map((f) => ({
                    value: f.field_key,
                    label: f.title,
                  }))}
                />
                <ProSelect
                  aria-label="拒绝字段级别"
                  value={drDeniedLevel}
                  disabled={isMutating}
                  onChange={(nextValue) => {
                    setDrDeniedLevel(nextValue as FieldPolicyLevel)
                  }}
                  options={[
                    { value: FieldPolicyLevel.plain, label: GRANT_FIELD_DENY_LABELS.plain },
                    { value: FieldPolicyLevel.mask, label: GRANT_FIELD_DENY_LABELS.mask },
                  ]}
                />
              </div>
            )}

            <div className="flex justify-end">
              <Button
                type="button"
                size="sm"
                variant="danger-soft"
                isDisabled={isMutating}
                isPending={createDenyMutation.isPending}
                onPress={() => {
                  void handleAddDenyRule()
                }}
              >
                <Ban className="size-3.5" aria-hidden="true" />
                添加拒绝规则
              </Button>
            </div>
          </div>
        </Can>
      </section>
    </div>
  )
}
