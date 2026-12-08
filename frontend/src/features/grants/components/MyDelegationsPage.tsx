import {
  Alert,
  AlertDialog,
  Button,
  Card,
  Checkbox,
  CloseButton,
  Input,
  Modal,
  Spinner,
  Tabs,
  TextArea,
} from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Plus, Share2 } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  DelegationDirection,
  DelegationDisplayStatus,
  DelegationFilterStatus,
  ErrorCode,
  type DelegationItem,
} from '@/api/generated/model'
import { parseValidationDetail } from '@/components/common/form-validation'
import { FormField } from '@/components/common/FormField'
import { ProChip, ProRowActions, type ProRowActionItem } from '@/components/common/ProChip'
import { INCOMPLETE_DATETIME_ERROR, ProDateTimePicker } from '@/components/common/ProDateTimePicker'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { DELEGATION_STATUS_META, GRANTS_DEFAULT_PAGE, GRANTS_PAGE_SIZE_OPTIONS } from '@/features/grants/constants'
import {
  getListMyDelegationsQueryKey,
  useCreateMyDelegation,
  useDelegatablePermissionsQuery,
  useGrantsEmployeesQuery,
  useMyDelegationsQuery,
  useRevokeMyDelegation,
} from '@/features/grants/hooks'
import { resolveGrantError, type MyDelegationsSearchParams } from '@/features/grants/utils/grant-helpers'
import { ApiError } from '@/lib/api-client'
import {
  formatDateTime,
  formatNumber,
  formatRemainingDuration,
  parseShanghaiDateTimeLocalToIso,
  toShanghaiDateTimeLocalValue,
} from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface MyDelegationsPageProps {
  search: MyDelegationsSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: MyDelegationsSearchParams) => void
}

function defaultEndLocalValue(hours = 24): string {
  return toShanghaiDateTimeLocalValue(new Date(Date.now() + hours * 3_600 * 1_000))
}

export function MyDelegationsPage({
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
}: MyDelegationsPageProps) {
  const queryClient = useQueryClient()
  const currentEmployeeId = useStore(sessionManager.store, (state) => state.session?.employee?.employee_id ?? null)

  const [isCreateOpen, setIsCreateOpen] = useState(false)
  const [revokeTarget, setRevokeTarget] = useState<DelegationItem | null>(null)
  const [revokeReason, setRevokeReason] = useState('')
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  // Create form state
  const [delegateeId, setDelegateeId] = useState('')
  const [selectedCodes, setSelectedCodes] = useState<string[]>([])
  const [selectedDeptIds, setSelectedDeptIds] = useState<string[]>([])
  const [startsAtLocal, setStartsAtLocal] = useState('')
  const [startsAtIncomplete, setStartsAtIncomplete] = useState(false)
  const [endsAtLocal, setEndsAtLocal] = useState<string>(() => defaultEndLocalValue(24))
  const [endsAtIncomplete, setEndsAtIncomplete] = useState(false)
  const [reason, setReason] = useState('')
  const [formError, setFormError] = useState<string | null>(null)
  const [fieldErrors, setFieldErrors] = useState<{
    delegatee_employee_id?: string
    permission_codes?: string
    starts_at?: string
    ends_at?: string
    reason?: string
  }>({})

  const listQuery = useMyDelegationsQuery(
    {
      direction: search.direction,
      ...(search.status ? { status: search.status } : {}),
      page: search.page,
      page_size: search.page_size,
    },
    sessionManager,
  )
  const delegatableQuery = useDelegatablePermissionsQuery(sessionManager, { enabled: isCreateOpen })
  const employeesQuery = useGrantsEmployeesQuery(sessionManager, { enabled: isCreateOpen })

  const createMutation = useCreateMyDelegation()
  const revokeMutation = useRevokeMyDelegation()

  const delegatableGroups = useMemo(
    () => (delegatableQuery.data?.status === 200 ? delegatableQuery.data.data : []),
    [delegatableQuery.data],
  )

  const permissionTitleByCode = useMemo(() => {
    const map = new Map<string, string>()
    for (const g of delegatableGroups) {
      for (const p of g.permissions) {
        map.set(p.code, p.title)
      }
    }
    return map
  }, [delegatableGroups])

  const delegatableDepartments = useMemo(() => {
    const map = new Map<string, string>()
    for (const g of delegatableGroups) {
      for (const p of g.permissions) {
        for (const d of p.departments) {
          map.set(d.department_id, d.name)
        }
      }
    }
    return Array.from(map.entries()).map(([department_id, name]) => ({ department_id, name }))
  }, [delegatableGroups])

  const departmentNameById = useMemo(
    () => new Map(delegatableDepartments.map((d) => [d.department_id, d.name])),
    [delegatableDepartments],
  )

  const colleagues = useMemo(() => {
    const all = employeesQuery.data?.status === 200 ? employeesQuery.data.data.items : []
    return all.filter((e) => e.employee_id !== currentEmployeeId)
  }, [currentEmployeeId, employeesQuery.data])

  const refreshList = async () => {
    await queryClient.invalidateQueries({ queryKey: getListMyDelegationsQueryKey() })
  }

  const resetCreateForm = () => {
    setDelegateeId('')
    setSelectedCodes([])
    setSelectedDeptIds([])
    setStartsAtLocal('')
    setStartsAtIncomplete(false)
    setEndsAtLocal(defaultEndLocalValue(24))
    setEndsAtIncomplete(false)
    setReason('')
    setFormError(null)
    setFieldErrors({})
  }

  const handleCreate = async () => {
    const nextFieldErrors: typeof fieldErrors = {}
    if (!delegateeId.trim()) {
      nextFieldErrors.delegatee_employee_id = '请选择被委托人'
    }
    if (selectedCodes.length === 0) {
      nextFieldErrors.permission_codes = '请至少选择 1 项要委托的权限码'
    }
    const endsIso = endsAtIncomplete ? null : parseShanghaiDateTimeLocalToIso(endsAtLocal)
    if (endsAtIncomplete) {
      nextFieldErrors.ends_at = INCOMPLETE_DATETIME_ERROR
    } else if (endsIso === null) {
      nextFieldErrors.ends_at = '请选择有效的结束时间'
    }
    const startsIso = startsAtIncomplete
      ? null
      : startsAtLocal.trim()
        ? parseShanghaiDateTimeLocalToIso(startsAtLocal)
        : null
    if (startsAtIncomplete) {
      nextFieldErrors.starts_at = INCOMPLETE_DATETIME_ERROR
    } else if (startsAtLocal.trim() && startsIso === null) {
      nextFieldErrors.starts_at = '开始时间格式无效'
    }
    if (endsIso && startsIso && new Date(endsIso).getTime() <= new Date(startsIso).getTime()) {
      nextFieldErrors.ends_at = '结束时间必须晚于开始时间'
    }
    const trimmedReason = reason.trim()
    if (trimmedReason.length === 0 || trimmedReason.length > 200) {
      nextFieldErrors.reason = '请填写 1–200 个字符的委托原因'
    }
    if (Object.values(nextFieldErrors).some(Boolean)) {
      setFieldErrors(nextFieldErrors)
      return
    }

    setFieldErrors({})
    setFormError(null)

    try {
      const res = await createMutation.mutateAsync({
        data: {
          delegatee_employee_id: delegateeId.trim(),
          permission_codes: selectedCodes,
          department_ids: selectedDeptIds.length > 0 ? selectedDeptIds : null,
          starts_at: startsIso,
          ends_at: endsIso as string,
          reason: trimmedReason,
        },
      })
      if (res.status === 201) {
        setIsCreateOpen(false)
        resetCreateForm()
        setFeedback({
          status: 'success',
          message: `已向「${res.data.delegatee.display_name}」发起权限委托（有效期至 ${formatDateTime(res.data.ends_at)}）`,
        })
        void refreshList()
      }
    } catch (error) {
      if (error instanceof ApiError && error.code === ErrorCode.VALIDATION_FAILED) {
        const parsed = parseValidationDetail(error.detail)
        const mapped: typeof fieldErrors = {}
        const unmatched: string[] = []
        for (const item of parsed.items) {
          const fieldName = item.candidates[0]
          if (
            fieldName === 'delegatee_employee_id' ||
            fieldName === 'permission_codes' ||
            fieldName === 'starts_at' ||
            fieldName === 'ends_at' ||
            fieldName === 'reason'
          ) {
            mapped[fieldName] = item.message
          } else {
            unmatched.push(item.message)
          }
        }
        setFieldErrors(mapped)
        if (unmatched.length > 0) {
          setFormError(unmatched.join('；'))
        } else if (Object.keys(mapped).length === 0) {
          setFormError(error.response.message || '委托参数校验未通过')
        }
        return
      }
      const resolved = resolveGrantError(error, { permissionTitleByCode, departmentNameById })
      if (resolved !== null) {
        if (resolved.field === 'permission_code') {
          setFieldErrors((prev) => ({ ...prev, permission_codes: resolved.message }))
        }
        setFormError(resolved.message)
      }
    }
  }

  const handleConfirmRevoke = async () => {
    if (!revokeTarget) {
      return
    }
    try {
      const res = await revokeMutation.mutateAsync({
        delegationId: revokeTarget.delegation_id,
        data: {
          version: revokeTarget.version,
          reason: revokeReason.trim() || null,
        },
      })
      if (res.status === 200) {
        setRevokeTarget(null)
        setRevokeReason('')
        setFeedback({
          status: 'success',
          message: search.direction === DelegationDirection.outgoing ? '已撤销委托' : '已放弃收到的委托',
        })
        void refreshList()
      }
    } catch (error) {
      setRevokeTarget(null)
      const resolved = resolveGrantError(error)
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
      }
      void refreshList()
    }
  }

  const columns = useMemo<readonly ProTableColumn<DelegationItem>[]>(
    () => [
      {
        id: 'counterparty',
        header: search.direction === DelegationDirection.outgoing ? '被委托人' : '委托人',
        isRowHeader: true,
        cellClassName: 'font-medium whitespace-nowrap text-foreground',
        cell: (item) =>
          search.direction === DelegationDirection.outgoing ? item.delegatee.display_name : item.delegator.display_name,
      },
      {
        id: 'permissions',
        header: '委托权限码',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <div className="inline-flex flex-nowrap items-center gap-1 whitespace-nowrap">
            {item.permission_codes.map((p) => (
              <ProChip key={p.code} tone="accent">
                {p.title}
              </ProChip>
            ))}
          </div>
        ),
      },
      {
        id: 'departments',
        header: '部门范围',
        cellClassName: 'whitespace-nowrap',
        cell: (item) =>
          item.departments.length === 0 ? (
            <span className="text-xs whitespace-nowrap text-muted">本人全部生效域</span>
          ) : (
            <div className="inline-flex flex-nowrap items-center gap-1 whitespace-nowrap">
              {item.departments.map((d) => (
                <ProChip key={d.department_id}>{d.name}</ProChip>
              ))}
            </div>
          ),
      },
      {
        id: 'status',
        header: '状态',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <ProChip tone={DELEGATION_STATUS_META[item.status].tone}>{DELEGATION_STATUS_META[item.status].label}</ProChip>
        ),
      },
      {
        id: 'window',
        header: '时间范围（Asia/Shanghai）',
        cellClassName: 'whitespace-nowrap text-xs tabular-nums',
        cell: (item) => (
          <div className="flex flex-col gap-0.5">
            <span>
              {formatDateTime(item.starts_at)} 至 {formatDateTime(item.ends_at)}
            </span>
            {item.status === DelegationDisplayStatus.active || item.status === DelegationDisplayStatus.scheduled ? (
              <span className="text-[11px] text-muted">{formatRemainingDuration(item.ends_at)}</span>
            ) : null}
          </div>
        ),
      },
      {
        id: 'reason',
        header: '原因',
        cellClassName: 'min-w-[180px] max-w-[280px] text-xs text-muted',
        cell: (item) => (
          <span className="block truncate" title={item.reason}>
            {item.reason}
          </span>
        ),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (item) => {
          const actions: ProRowActionItem[] = []
          if (item.status === DelegationDisplayStatus.active || item.status === DelegationDisplayStatus.scheduled) {
            actions.push({
              key: 'revoke',
              label: search.direction === DelegationDirection.outgoing ? '撤销' : '放弃',
              tone: 'danger',
              onPress: () => {
                setFeedback(null)
                setRevokeReason('')
                setRevokeTarget(item)
              },
            })
          }
          return <ProRowActions items={actions} />
        },
      },
    ],
    [search.direction],
  )

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined

  return (
    <div className="flex flex-col gap-3">
      <Card className="rounded-lg border border-separator bg-surface p-3.5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <Tabs
            selectedKey={search.direction}
            onSelectionChange={(key) => {
              onSearchChange({
                ...search,
                direction:
                  String(key) === DelegationDirection.incoming
                    ? DelegationDirection.incoming
                    : DelegationDirection.outgoing,
                page: GRANTS_DEFAULT_PAGE,
              })
            }}
          >
            <Tabs.ListContainer>
              <Tabs.List aria-label="我的委托方向">
                <Tabs.Tab id={DelegationDirection.outgoing}>
                  我发出的
                  <Tabs.Indicator />
                </Tabs.Tab>
                <Tabs.Tab id={DelegationDirection.incoming}>
                  我收到的
                  <Tabs.Indicator />
                </Tabs.Tab>
              </Tabs.List>
            </Tabs.ListContainer>
          </Tabs>

          <ProSelect
            aria-label="我的委托状态筛选"
            fullWidth={false}
            className="w-36"
            value={search.status ?? ''}
            onChange={(nextValue) => {
              const val = nextValue as DelegationFilterStatus | ''
              const next: MyDelegationsSearchParams = { ...search, page: GRANTS_DEFAULT_PAGE }
              if (val) {
                next.status = val
              } else {
                delete next.status
              }
              onSearchChange(next)
            }}
            options={[
              { value: '', label: '全部状态' },
              { value: DelegationFilterStatus.active, label: '生效中' },
              { value: DelegationFilterStatus.scheduled, label: '未开始' },
              { value: DelegationFilterStatus.ended, label: '已结束' },
            ]}
          />
        </div>
      </Card>

      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭我的委托提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="我的委托"
        description="请假或出差期间可将您本人当前持有的部分业务权限限时委托给同事（授权管理类权限不可委托，且按您当前权限实时封顶）"
        ariaLabel="我的委托列表"
        minTableWidthClassName="min-w-[880px]"
        columns={columns}
        data={listData?.items ?? []}
        getRowId={(item) => item.delegation_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 条委托`}
        isLoading={listQuery.isPending}
        loadingText="正在加载我的委托…"
        isFetching={listQuery.isFetching}
        errorMessage={listQuery.isError ? '加载我的委托失败，请重试' : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        primaryActions={
          <Button
            type="button"
            size="sm"
            variant="primary"
            onPress={() => {
              setFeedback(null)
              resetCreateForm()
              setIsCreateOpen(true)
            }}
          >
            <Plus className="size-3.5" aria-hidden="true" />
            发起委托
          </Button>
        }
        pagination={{
          page: search.page,
          pageSize: listData?.page_size ?? search.page_size,
          total: listData?.total ?? 0,
          pageSizeOptions: GRANTS_PAGE_SIZE_OPTIONS,
          onChange: (next) => {
            onSearchChange({ ...search, page: next.page, page_size: next.page_size })
          },
        }}
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
            <Share2 className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无委托记录</p>
          </div>
        }
      />

      <Modal.Backdrop
        isOpen={isCreateOpen}
        onOpenChange={(open) => {
          if (!open && !createMutation.isPending) {
            setIsCreateOpen(false)
          }
        }}
      >
        <Modal.Container placement="center">
          <Modal.Dialog className="w-full max-w-[760px]">
            <Modal.CloseTrigger />
            <Modal.Header className="border-b border-separator pb-3">
              <Modal.Heading className="flex items-center gap-2 text-base font-semibold text-foreground">
                <Share2 className="size-4 shrink-0 text-accent" aria-hidden="true" />
                发起权限委托
              </Modal.Heading>
            </Modal.Header>

            <Modal.Body className="flex flex-col gap-4 py-3">
              {formError !== null ? (
                <Alert status="danger" role="alert">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Description>{formError}</Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : null}

              <FormField
                label="被委托人"
                htmlFor="delegation-delegatee"
                required
                error={fieldErrors.delegatee_employee_id}
              >
                {colleagues.length > 0 ? (
                  <ProSelect
                    id="delegation-delegatee"
                    aria-label="选择被委托人"
                    placeholder="请选择被委托同事"
                    value={delegateeId}
                    disabled={createMutation.isPending}
                    isInvalid={Boolean(fieldErrors.delegatee_employee_id)}
                    onChange={(nextValue) => {
                      setDelegateeId(nextValue)
                      setFieldErrors((prev) => ({ ...prev, delegatee_employee_id: undefined }))
                    }}
                    options={colleagues.map((emp) => ({
                      value: emp.employee_id,
                      label: `${emp.display_name}（${emp.employee_no} · ${emp.primary_department.name}）`,
                    }))}
                  />
                ) : (
                  <Input
                    id="delegation-delegatee"
                    value={delegateeId}
                    disabled={createMutation.isPending}
                    placeholder="请输入被委托同事的员工编号（UUID）"
                    onChange={(e) => {
                      setDelegateeId(e.target.value)
                      setFieldErrors((prev) => ({ ...prev, delegatee_employee_id: undefined }))
                    }}
                  />
                )}
              </FormField>

              <FormField
                label="可委托权限（仅列出本人来源持有的非授权管理类权限）"
                required
                error={fieldErrors.permission_codes}
              >
                {delegatableQuery.isPending ? (
                  <div className="flex items-center gap-2 py-2 text-xs text-muted">
                    <Spinner size="sm" />
                    <span>正在加载本人可委托权限…</span>
                  </div>
                ) : delegatableGroups.length === 0 ? (
                  <p className="text-xs text-muted">您当前没有可委托的业务权限</p>
                ) : (
                  <div className="flex max-h-56 flex-col gap-3 overflow-y-auto overscroll-contain rounded-md border border-separator bg-surface-secondary p-3">
                    {delegatableGroups.map((group) => (
                      <div key={group.module} className="flex flex-col gap-1.5">
                        <span className="text-xs font-semibold text-foreground">{group.module_title}</span>
                        <div className="flex flex-col gap-1.5">
                          {group.permissions.map((perm) => (
                            <Checkbox
                              key={perm.code}
                              isSelected={selectedCodes.includes(perm.code)}
                              isDisabled={createMutation.isPending}
                              onChange={(checked) => {
                                setSelectedCodes((prev) => {
                                  const next = new Set(prev)
                                  if (checked) next.add(perm.code)
                                  else next.delete(perm.code)
                                  return Array.from(next)
                                })
                                setFieldErrors((prev) => ({ ...prev, permission_codes: undefined }))
                              }}
                            >
                              <Checkbox.Content className="text-xs text-foreground">
                                <Checkbox.Control>
                                  <Checkbox.Indicator />
                                </Checkbox.Control>
                                <span>
                                  {perm.title}
                                  {perm.departments.length > 0 ? (
                                    <span className="ml-1 text-[11px] text-muted">
                                      （{perm.departments.map((d) => d.name).join('、')}）
                                    </span>
                                  ) : null}
                                </span>
                              </Checkbox.Content>
                            </Checkbox>
                          ))}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </FormField>

              {delegatableDepartments.length > 0 ? (
                <FormField label="限定部门范围（选填，留空表示本人全部生效域）">
                  <div className="flex flex-wrap gap-2 rounded-md border border-separator bg-surface-secondary p-2.5">
                    {delegatableDepartments.map((dept) => (
                      <Checkbox
                        key={dept.department_id}
                        isSelected={selectedDeptIds.includes(dept.department_id)}
                        isDisabled={createMutation.isPending}
                        onChange={(checked) => {
                          setSelectedDeptIds((prev) => {
                            const next = new Set(prev)
                            if (checked) next.add(dept.department_id)
                            else next.delete(dept.department_id)
                            return Array.from(next)
                          })
                        }}
                      >
                        <Checkbox.Content className="text-xs text-foreground">
                          <Checkbox.Control>
                            <Checkbox.Indicator />
                          </Checkbox.Control>
                          <span>{dept.name}</span>
                        </Checkbox.Content>
                      </Checkbox>
                    ))}
                  </div>
                </FormField>
              ) : null}

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <FormField
                  label="开始时间（选填，留空立即生效）"
                  htmlFor="delegation-starts-at"
                  error={fieldErrors.starts_at}
                >
                  <ProDateTimePicker
                    id="delegation-starts-at"
                    aria-label="开始时间（选填，留空立即生效）"
                    granularity="second"
                    isInvalid={Boolean(fieldErrors.starts_at)}
                    value={startsAtLocal}
                    disabled={createMutation.isPending}
                    onChange={(nextValue) => {
                      setStartsAtLocal(nextValue)
                      setStartsAtIncomplete(false)
                      setFieldErrors((prev) => ({ ...prev, starts_at: undefined }))
                    }}
                    onIncompleteChange={(incomplete) => {
                      setStartsAtIncomplete(incomplete)
                      if (!incomplete) {
                        setFieldErrors((prev) => ({ ...prev, starts_at: undefined }))
                      }
                    }}
                  />
                </FormField>
                <FormField
                  label="结束时间（Asia/Shanghai）"
                  htmlFor="delegation-ends-at"
                  required
                  error={fieldErrors.ends_at}
                >
                  <ProDateTimePicker
                    id="delegation-ends-at"
                    aria-label="结束时间（Asia/Shanghai）"
                    granularity="second"
                    required
                    clearable={false}
                    isInvalid={Boolean(fieldErrors.ends_at)}
                    value={endsAtLocal}
                    disabled={createMutation.isPending}
                    onChange={(nextValue) => {
                      setEndsAtLocal(nextValue)
                      setEndsAtIncomplete(false)
                      setFieldErrors((prev) => ({ ...prev, ends_at: undefined }))
                    }}
                    onIncompleteChange={(incomplete) => {
                      setEndsAtIncomplete(incomplete)
                      if (!incomplete) {
                        setFieldErrors((prev) => ({ ...prev, ends_at: undefined }))
                      }
                    }}
                  />
                </FormField>
              </div>

              <div className="flex flex-wrap gap-1.5">
                {[
                  { label: '24 小时', hours: 24 },
                  { label: '3 天', hours: 72 },
                  { label: '7 天', hours: 168 },
                ].map((preset) => (
                  <Button
                    key={preset.hours}
                    type="button"
                    size="sm"
                    variant="outline"
                    isDisabled={createMutation.isPending}
                    onPress={() => {
                      setEndsAtLocal(defaultEndLocalValue(preset.hours))
                      setFieldErrors((prev) => ({ ...prev, ends_at: undefined }))
                    }}
                  >
                    {preset.label}
                  </Button>
                ))}
              </div>

              <FormField label="委托原因" htmlFor="delegation-reason" required error={fieldErrors.reason}>
                <TextArea
                  id="delegation-reason"
                  rows={3}
                  value={reason}
                  disabled={createMutation.isPending}
                  placeholder="如：年假休假期间代为处理华东大区员工维护（1–200 字）"
                  onChange={(e) => {
                    setReason(e.target.value)
                    setFieldErrors((prev) => ({ ...prev, reason: undefined }))
                  }}
                />
              </FormField>
            </Modal.Body>

            <Modal.Footer className="flex justify-end gap-2 border-t border-separator pt-3">
              <Button
                type="button"
                size="sm"
                variant="outline"
                isDisabled={createMutation.isPending}
                onPress={() => {
                  setIsCreateOpen(false)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="primary"
                isPending={createMutation.isPending}
                onPress={() => {
                  void handleCreate()
                }}
              >
                确认发起委托
              </Button>
            </Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>

      <AlertDialog.Backdrop
        isOpen={revokeTarget !== null}
        onOpenChange={(open) => {
          if (!open && !revokeMutation.isPending) {
            setRevokeTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px]">
            <AlertDialog.Header>
              <AlertDialog.Icon status="danger" />
              <AlertDialog.Heading>
                {search.direction === DelegationDirection.outgoing ? '确认撤销委托' : '确认放弃收到的委托'}
              </AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body className="flex flex-col gap-3">
              <p className="text-xs leading-5 text-muted">操作后该委托立即失效，不再具备任何委托权限。</p>
              <FormField label="原因（选填）" htmlFor="my-revoke-delegation-reason">
                <TextArea
                  id="my-revoke-delegation-reason"
                  rows={2}
                  value={revokeReason}
                  disabled={revokeMutation.isPending}
                  placeholder="可填写撤销或放弃原因"
                  onChange={(e) => {
                    setRevokeReason(e.target.value)
                  }}
                />
              </FormField>
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  setRevokeTarget(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="danger-soft"
                isPending={revokeMutation.isPending}
                onPress={() => {
                  void handleConfirmRevoke()
                }}
              >
                确认
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </div>
  )
}
