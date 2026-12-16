import {
  Alert,
  Button,
  Checkbox,
  CheckboxGroup,
  CloseButton,
  Description,
  FieldError,
  Input,
  InputGroup,
  Label,
  Modal,
  Spinner,
  TextField,
} from '@heroui/react'
import { useState } from 'react'
import { Controller, useForm, type Control } from 'react-hook-form'

import { ErrorCode, type PlanDetailResponse, type PlanPermissionOptionGroup } from '@/api/generated/model'
import {
  useCreatePlan,
  useGetPlan,
  useListPlanPermissionOptions,
  useUpdatePlan,
} from '@/api/generated/react-query/plans/plans'
import { PLAN_QUOTA_SPEC_MAP, type PlanQuotaFieldSpec } from '@/features/plans/constants'
import {
  resolvePlanDetailError,
  resolvePlanPermissionOptionsError,
  resolvePlanSubmitError,
} from '@/features/plans/utils/plan-errors'
import {
  applyPlanServerValidationErrors,
  buildCreatePlanPayload,
  buildDefaultPlanFormValues,
  buildPlanFormValuesFromDetail,
  buildUpdatePlanPayload,
  createPlanFormResolver,
  type PlanFormMode,
  type PlanFormValues,
} from '@/features/plans/utils/plan-validation'
import { ApiError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'

export type PlanModalTarget = { mode: 'create' } | { mode: 'edit'; planId: string }

const BASE_AND_AI_QUOTA_SPECS: readonly PlanQuotaFieldSpec[] = [
  PLAN_QUOTA_SPEC_MAP.max_users,
  PLAN_QUOTA_SPEC_MAP.storage_quota_gb,
  PLAN_QUOTA_SPEC_MAP.max_concurrent_tasks,
  PLAN_QUOTA_SPEC_MAP.ai_monthly_token_quota,
  PLAN_QUOTA_SPEC_MAP.ai_requests_per_user_per_minute,
]

const ANALYSIS_COMMERCIAL_QUOTA_SPECS: readonly PlanQuotaFieldSpec[] = [
  PLAN_QUOTA_SPEC_MAP.max_analysis_projects,
  PLAN_QUOTA_SPEC_MAP.max_analysis_concurrent_runs,
  PLAN_QUOTA_SPEC_MAP.max_analysis_schedules,
  PLAN_QUOTA_SPEC_MAP.max_analysis_share_links,
  PLAN_QUOTA_SPEC_MAP.analysis_history_retention_days,
]

interface QuotaFieldSectionProps {
  headingId: string
  title: string
  description: string
  specs: readonly PlanQuotaFieldSpec[]
  control: Control<PlanFormValues>
  isDisabled: boolean
}

function QuotaFieldSection({ headingId, title, description, specs, control, isDisabled }: QuotaFieldSectionProps) {
  return (
    <section
      aria-labelledby={headingId}
      className="flex flex-col gap-3 rounded-lg border border-separator bg-surface p-3.5"
    >
      <div className="flex flex-col gap-0.5 border-b border-separator pb-2.5">
        <h3 id={headingId} className="text-sm font-semibold text-foreground">
          {title}
        </h3>
        <p className="text-xs text-muted">{description}</p>
      </div>

      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        {specs.map((spec) => (
          <Controller
            key={spec.key}
            control={control}
            name={`quotas.${spec.key}`}
            render={({ field, fieldState }) => (
              <TextField
                fullWidth
                name={field.name}
                value={field.value}
                onChange={field.onChange}
                onBlur={field.onBlur}
                isDisabled={isDisabled}
                isRequired
                isInvalid={Boolean(fieldState.error)}
                validationBehavior="aria"
              >
                <Label className="text-sm font-medium text-foreground">{spec.label}</Label>
                <InputGroup fullWidth>
                  <InputGroup.Input
                    ref={field.ref}
                    type="text"
                    inputMode="numeric"
                    placeholder={spec.placeholder}
                    className="min-w-0 flex-1 tabular-nums"
                    autoComplete="off"
                  />
                  <InputGroup.Suffix className="shrink-0 bg-surface-secondary px-2.5 text-xs text-muted select-none">
                    {spec.unit}
                  </InputGroup.Suffix>
                </InputGroup>
                <Description className="tabular-nums">
                  范围：{formatNumber(spec.min)}–{formatNumber(spec.max)}（默认 {formatNumber(spec.defaultValue)}）
                </Description>
                {fieldState.error?.message ? <FieldError>{fieldState.error.message}</FieldError> : null}
              </TextField>
            )}
          />
        ))}
      </div>
    </section>
  )
}

export interface PlanFormModalProps {
  target: PlanModalTarget | null
  onClose: () => void
  onSuccess: (result: { mode: PlanFormMode; plan: PlanDetailResponse }) => void
  onListStale: () => void
}

interface PermissionGroupsSelectorProps {
  groups: readonly PlanPermissionOptionGroup[]
  isLoading: boolean
  isError: boolean
  errorMessage: string | null
  selectedCodes: readonly string[]
  isDisabled: boolean
  errorText?: string
  onRetry: () => void
  onChange: (nextCodes: string[]) => void
}

function PermissionGroupsSelector({
  groups,
  isLoading,
  isError,
  errorMessage,
  selectedCodes,
  isDisabled,
  errorText,
  onRetry,
  onChange,
}: PermissionGroupsSelectorProps) {
  const totalPermissionCount = groups.reduce((acc, group) => acc + group.permissions.length, 0)
  const selectedSet = new Set(selectedCodes)

  const handleGroupChange = (group: PlanPermissionOptionGroup, nextGroupSelection: string[]) => {
    const groupCodeSet = new Set(group.permissions.map((item) => item.code))
    const preserved = selectedCodes.filter((code) => !groupCodeSet.has(code))
    onChange([...preserved, ...nextGroupSelection])
  }

  const handleToggleWholeGroup = (group: PlanPermissionOptionGroup, selectAll: boolean) => {
    const groupCodes = group.permissions.map((item) => item.code)
    const groupCodeSet = new Set(groupCodes)
    const preserved = selectedCodes.filter((code) => !groupCodeSet.has(code))
    onChange(selectAll ? [...preserved, ...groupCodes] : preserved)
  }

  return (
    <section aria-labelledby="plan-permissions-heading" className="flex flex-col gap-2.5">
      <div className="flex items-center justify-between gap-2">
        <div className="flex flex-col gap-0.5">
          <h3 id="plan-permissions-heading" className="text-sm font-semibold text-foreground">
            功能权限码
          </h3>
          <p className="text-xs text-muted">按业务模块勾选该套餐允许租户使用的功能权限上限</p>
        </div>
        {!isLoading && !isError && totalPermissionCount > 0 ? (
          <span className="text-xs text-muted tabular-nums">
            已选 {formatNumber(selectedCodes.length)} / {formatNumber(totalPermissionCount)} 项
          </span>
        ) : null}
      </div>

      {isLoading ? (
        <div className="flex items-center justify-center gap-2 rounded-lg border border-separator bg-surface-secondary py-6">
          <Spinner size="sm" />
          <span className="text-xs text-muted">正在加载可选功能权限…</span>
        </div>
      ) : isError ? (
        <Alert status="danger">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Description>{errorMessage ?? '加载可选功能权限失败，请点击重试'}</Alert.Description>
          </Alert.Content>
          <Button size="sm" variant="outline" onPress={onRetry}>
            重试
          </Button>
        </Alert>
      ) : groups.length === 0 ? (
        <div className="rounded-lg border border-separator bg-surface-secondary px-4 py-5 text-center">
          <p className="text-sm font-medium text-foreground">暂无可选的功能权限</p>
          <p className="mt-1 text-xs text-muted">当前权限目录中尚未登记租户类功能权限，可直接保存套餐配额。</p>
        </div>
      ) : (
        <div className="flex flex-col gap-3">
          {groups.map((group) => {
            const groupCodes = group.permissions.map((item) => item.code)
            const selectedInGroup = groupCodes.filter((code) => selectedSet.has(code))
            const isAllSelected = groupCodes.length > 0 && selectedInGroup.length === groupCodes.length
            const isIndeterminate = selectedInGroup.length > 0 && selectedInGroup.length < groupCodes.length

            return (
              <div key={group.module} className="rounded-lg border border-separator bg-surface-secondary p-3">
                <div className="mb-2 flex items-center justify-between gap-2 border-b border-separator pb-2">
                  <Checkbox
                    isDisabled={isDisabled}
                    isIndeterminate={isIndeterminate}
                    isSelected={isAllSelected}
                    onChange={(selected) => {
                      handleToggleWholeGroup(group, selected)
                    }}
                  >
                    <Checkbox.Content>
                      <Checkbox.Control>
                        <Checkbox.Indicator />
                      </Checkbox.Control>
                      <span className="text-sm font-medium text-foreground">{group.module_title}</span>
                    </Checkbox.Content>
                  </Checkbox>
                  <span className="text-xs text-muted tabular-nums">
                    {formatNumber(selectedInGroup.length)} / {formatNumber(groupCodes.length)}
                  </span>
                </div>

                <CheckboxGroup
                  aria-label={`${group.module_title}功能权限`}
                  isDisabled={isDisabled}
                  value={selectedInGroup}
                  onChange={(next) => {
                    handleGroupChange(group, next)
                  }}
                >
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                    {group.permissions.map((permission) => (
                      <Checkbox key={permission.code} value={permission.code}>
                        <Checkbox.Content>
                          <Checkbox.Control>
                            <Checkbox.Indicator />
                          </Checkbox.Control>
                          <span className="flex min-w-0 flex-col">
                            <span className="text-sm text-foreground">{permission.title}</span>
                            <span className="truncate font-mono text-xs text-muted">{permission.code}</span>
                          </span>
                        </Checkbox.Content>
                      </Checkbox>
                    ))}
                  </div>
                </CheckboxGroup>
              </div>
            )
          })}
        </div>
      )}

      {errorText ? (
        <p role="alert" className="text-xs text-danger">
          {errorText}
        </p>
      ) : null}
    </section>
  )
}

interface PlanFormInnerProps {
  mode: PlanFormMode
  planId: string | null
  version: number | null
  initialValues: PlanFormValues
  permissionGroups: readonly PlanPermissionOptionGroup[]
  isPermissionOptionsLoading: boolean
  isPermissionOptionsError: boolean
  permissionOptionsErrorMessage: string | null
  onDismissConflictNotice: () => void
  onRetryPermissionOptions: () => void
  onVersionConflict: (message: string) => Promise<void>
  onNotFoundOnSubmit: (message: string) => void
  onSuccess: (result: { mode: PlanFormMode; plan: PlanDetailResponse }) => void
  onCancel: () => void
  onSubmittingChange: (submitting: boolean) => void
}

function PlanFormInner({
  mode,
  planId,
  version,
  initialValues,
  permissionGroups,
  isPermissionOptionsLoading,
  isPermissionOptionsError,
  permissionOptionsErrorMessage,
  onDismissConflictNotice,
  onRetryPermissionOptions,
  onVersionConflict,
  onNotFoundOnSubmit,
  onSuccess,
  onCancel,
  onSubmittingChange,
}: PlanFormInnerProps) {
  const [formError, setFormError] = useState<string | null>(null)
  const createPlanMutation = useCreatePlan()
  const updatePlanMutation = useUpdatePlan()

  const {
    control,
    handleSubmit,
    setError,
    formState: { isSubmitting },
  } = useForm<PlanFormValues>({
    defaultValues: initialValues,
    mode: 'onChange',
    reValidateMode: 'onChange',
    resolver: createPlanFormResolver(mode),
  })

  const isBusy = isSubmitting || createPlanMutation.isPending || updatePlanMutation.isPending
  const isEdit = mode === 'edit'

  const onSubmit = async (values: PlanFormValues) => {
    setFormError(null)
    onDismissConflictNotice()
    onSubmittingChange(true)

    try {
      if (mode === 'create') {
        const response = await createPlanMutation.mutateAsync({
          data: buildCreatePlanPayload(values),
        })
        if (response.status === 201) {
          onSuccess({ mode: 'create', plan: response.data })
        }
        return
      }

      if (planId === null || version === null) {
        return
      }

      const response = await updatePlanMutation.mutateAsync({
        planId,
        data: buildUpdatePlanPayload(values, version),
      })
      if (response.status === 200) {
        onSuccess({ mode: 'edit', plan: response.data })
      }
    } catch (error) {
      const resolution = resolvePlanSubmitError(error)
      if (resolution === null) {
        return
      }

      if (resolution.type === 'validation_failed') {
        if (error instanceof ApiError && error.code === ErrorCode.VALIDATION_FAILED) {
          const { appliedCount, unmatchedMessages } = applyPlanServerValidationErrors(error.detail, setError)
          if (unmatchedMessages.length > 0) {
            setFormError(unmatchedMessages.join('；'))
          } else if (appliedCount === 0) {
            setFormError('提交信息有误，请检查表单字段后重试')
          }
        } else {
          setFormError('提交信息有误，请检查表单字段后重试')
        }
        return
      }

      if (resolution.type === 'version_conflict') {
        await onVersionConflict(resolution.message)
        return
      }

      if (resolution.type === 'not_found') {
        onNotFoundOnSubmit(resolution.message)
        return
      }

      setFormError(resolution.message)
    } finally {
      onSubmittingChange(false)
    }
  }

  return (
    <form
      noValidate
      className="flex min-h-0 flex-1 flex-col"
      onSubmit={(event) => {
        void handleSubmit(onSubmit)(event)
      }}
    >
      <Modal.Body className="flex flex-col gap-5 py-4">
        {formError !== null ? (
          <div role="alert">
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Description>{formError}</Alert.Description>
              </Alert.Content>
            </Alert>
          </div>
        ) : null}

        <section aria-labelledby="plan-basic-heading" className="flex flex-col gap-3">
          <div className="flex items-center justify-between gap-2">
            <h3 id="plan-basic-heading" className="text-sm font-semibold text-foreground">
              基本信息
            </h3>
            {isEdit && version !== null ? (
              <span className="text-xs text-muted tabular-nums">版本号 v{formatNumber(version)}</span>
            ) : null}
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <Controller
              control={control}
              name="code"
              render={({ field, fieldState }) => (
                <TextField
                  fullWidth
                  name={field.name}
                  value={field.value}
                  onChange={field.onChange}
                  onBlur={field.onBlur}
                  isDisabled={isEdit || isBusy}
                  isRequired={!isEdit}
                  isInvalid={Boolean(fieldState.error)}
                  validationBehavior="aria"
                >
                  <Label className="text-sm font-medium text-foreground">套餐编码</Label>
                  <Input
                    ref={field.ref}
                    fullWidth
                    type="text"
                    placeholder="如 basic、pro_team"
                    className="font-mono"
                    autoComplete="off"
                  />
                  <Description>
                    {isEdit ? '套餐编码创建后不可修改' : '2–32 位小写字母、数字或下划线，以小写字母开头'}
                  </Description>
                  {fieldState.error?.message ? <FieldError>{fieldState.error.message}</FieldError> : null}
                </TextField>
              )}
            />

            <Controller
              control={control}
              name="name"
              render={({ field, fieldState }) => (
                <TextField
                  fullWidth
                  name={field.name}
                  value={field.value}
                  onChange={field.onChange}
                  onBlur={field.onBlur}
                  isDisabled={isBusy}
                  isRequired
                  isInvalid={Boolean(fieldState.error)}
                  validationBehavior="aria"
                >
                  <Label className="text-sm font-medium text-foreground">套餐名称</Label>
                  <Input ref={field.ref} fullWidth type="text" placeholder="如 基础套餐、企业版" autoComplete="off" />
                  <Description>1–64 个字符，用于平台与租户展示</Description>
                  {fieldState.error?.message ? <FieldError>{fieldState.error.message}</FieldError> : null}
                </TextField>
              )}
            />
          </div>
        </section>

        <QuotaFieldSection
          headingId="plan-base-quotas-heading"
          title="基础资源与 AI 配额"
          description={
            isEdit ? '调整后将作为绑定租户的新基础资源与 AI 配额上限' : '已按 OpenAPI 默认基础配额预填，可按需修改'
          }
          specs={BASE_AND_AI_QUOTA_SPECS}
          control={control}
          isDisabled={isBusy}
        />

        <QuotaFieldSection
          headingId="plan-analysis-quotas-heading"
          title="分析平台商业配额（Q55）"
          description={
            isEdit
              ? '调整后将作为绑定租户的分析项目、并发运行、后台调度、有效外链与版本留存新上限'
              : '已按分析平台默认商业配额预填，控制项目、并发、调度、外链与版本留存上限'
          }
          specs={ANALYSIS_COMMERCIAL_QUOTA_SPECS}
          control={control}
          isDisabled={isBusy}
        />

        <Controller
          control={control}
          name="permission_codes"
          render={({ field, fieldState }) => (
            <PermissionGroupsSelector
              groups={permissionGroups}
              isLoading={isPermissionOptionsLoading}
              isError={isPermissionOptionsError}
              errorMessage={permissionOptionsErrorMessage}
              selectedCodes={field.value}
              isDisabled={isBusy}
              errorText={fieldState.error?.message}
              onRetry={onRetryPermissionOptions}
              onChange={field.onChange}
            />
          )}
        />
      </Modal.Body>

      <Modal.Footer className="border-t border-separator pt-4">
        <Button variant="outline" isDisabled={isBusy} onPress={onCancel}>
          取消
        </Button>
        <Button type="submit" variant="primary" isDisabled={isBusy} isPending={isBusy}>
          {({ isPending }) => (
            <>
              {isPending ? <Spinner color="current" size="sm" /> : null}
              {isPending ? '保存中…' : isEdit ? '保存修改' : '确认创建'}
            </>
          )}
        </Button>
      </Modal.Footer>
    </form>
  )
}

interface PlanFormModalContentProps {
  target: PlanModalTarget
  onClose: () => void
  onSuccess: (result: { mode: PlanFormMode; plan: PlanDetailResponse }) => void
  onListStale: () => void
  onSubmittingChange: (submitting: boolean) => void
}

function PlanFormModalContent({
  target,
  onClose,
  onSuccess,
  onListStale,
  onSubmittingChange,
}: PlanFormModalContentProps) {
  const isEdit = target.mode === 'edit'
  const planId = target.mode === 'edit' ? target.planId : ''

  const [conflictNotice, setConflictNotice] = useState<string | null>(null)
  const [conflictRefreshState, setConflictRefreshState] = useState<'idle' | 'refreshing' | 'refreshed' | 'failed'>(
    'idle',
  )
  const [formSyncEpoch, setFormSyncEpoch] = useState(0)
  const [submitNotFoundMessage, setSubmitNotFoundMessage] = useState<string | null>(null)

  const detailQuery = useGetPlan(planId, {
    query: {
      enabled: isEdit,
      staleTime: 0,
      gcTime: 0,
      refetchOnMount: 'always',
      refetchOnWindowFocus: false,
    },
  })

  const permissionOptionsQuery = useListPlanPermissionOptions({
    query: {
      refetchOnWindowFocus: false,
    },
  })

  const detail = isEdit && detailQuery.data?.status === 200 ? detailQuery.data.data : undefined
  const permissionGroups = permissionOptionsQuery.data?.status === 200 ? permissionOptionsQuery.data.data : []

  const handleVersionConflict = async (message: string) => {
    setConflictNotice(message)
    setConflictRefreshState('refreshing')
    onListStale()
    const refetched = await detailQuery.refetch()
    if (!refetched.isError && refetched.isSuccess && refetched.data.status === 200) {
      setConflictRefreshState('refreshed')
      setFormSyncEpoch((prev) => prev + 1)
    } else if (refetched.error !== null) {
      const detailErr = resolvePlanDetailError(refetched.error)
      if (detailErr.isNotFound) {
        setConflictRefreshState('idle')
        setSubmitNotFoundMessage(detailErr.message)
      } else {
        setConflictRefreshState('failed')
      }
    } else {
      setConflictRefreshState('failed')
    }
  }

  const handleNotFoundOnSubmit = (message: string) => {
    onListStale()
    setSubmitNotFoundMessage(message)
  }

  return (
    <>
      <Modal.CloseTrigger aria-label="关闭功能套餐表单" />
      <Modal.Header className="border-b border-separator pb-4">
        <Modal.Heading>{isEdit ? '编辑功能套餐' : '新建功能套餐'}</Modal.Heading>
      </Modal.Header>

      {conflictNotice !== null ? (
        <div role="alert" className="pt-3">
          <Alert status="warning">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{conflictNotice}</Alert.Title>
              <Alert.Description>
                {conflictRefreshState === 'failed'
                  ? '刷新最新详情失败，请关闭弹窗后重试。'
                  : conflictRefreshState === 'refreshed'
                    ? '已自动重新拉取最新套餐详情并更新表单内容，请核对后重新保存。'
                    : '正在重新拉取最新套餐详情…'}
              </Alert.Description>
            </Alert.Content>
            <CloseButton
              aria-label="关闭冲突提示"
              onPress={() => {
                setConflictNotice(null)
                setConflictRefreshState('idle')
              }}
            />
          </Alert>
        </div>
      ) : null}

      {submitNotFoundMessage !== null ? (
        <>
          <Modal.Body className="py-6">
            <Alert status="danger" role="alert">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title>功能套餐不存在</Alert.Title>
                <Alert.Description>{submitNotFoundMessage}</Alert.Description>
              </Alert.Content>
            </Alert>
          </Modal.Body>
          <Modal.Footer className="border-t border-separator pt-4">
            <Button variant="primary" onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </>
      ) : isEdit && detailQuery.isPending ? (
        <Modal.Body className="flex min-h-64 flex-col items-center justify-center gap-3 py-12">
          <Spinner size="md" />
          <p className="text-sm text-muted">正在加载功能套餐详情…</p>
        </Modal.Body>
      ) : isEdit && detailQuery.isError ? (
        <>
          <Modal.Body className="py-6">
            <Alert status="danger" role="alert">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title>加载失败</Alert.Title>
                <Alert.Description>{resolvePlanDetailError(detailQuery.error).message}</Alert.Description>
              </Alert.Content>
              {!resolvePlanDetailError(detailQuery.error).isNotFound ? (
                <Button
                  size="sm"
                  variant="outline"
                  onPress={() => {
                    void detailQuery.refetch()
                  }}
                >
                  重试
                </Button>
              ) : null}
            </Alert>
          </Modal.Body>
          <Modal.Footer className="border-t border-separator pt-4">
            <Button
              variant="outline"
              onPress={() => {
                if (resolvePlanDetailError(detailQuery.error).isNotFound) {
                  onListStale()
                }
                onClose()
              }}
            >
              关闭
            </Button>
          </Modal.Footer>
        </>
      ) : (
        <PlanFormInner
          key={
            isEdit && detail !== undefined
              ? `edit:${detail.plan_id}:${String(detail.version)}:${String(formSyncEpoch)}`
              : 'create'
          }
          mode={target.mode}
          planId={isEdit ? planId : null}
          version={isEdit && detail !== undefined ? detail.version : null}
          initialValues={
            isEdit && detail !== undefined ? buildPlanFormValuesFromDetail(detail) : buildDefaultPlanFormValues()
          }
          permissionGroups={permissionGroups}
          isPermissionOptionsLoading={permissionOptionsQuery.isPending}
          isPermissionOptionsError={permissionOptionsQuery.isError}
          permissionOptionsErrorMessage={
            permissionOptionsQuery.isError ? resolvePlanPermissionOptionsError(permissionOptionsQuery.error) : null
          }
          onDismissConflictNotice={() => {
            setConflictNotice(null)
            setConflictRefreshState('idle')
          }}
          onRetryPermissionOptions={() => {
            void permissionOptionsQuery.refetch()
          }}
          onVersionConflict={handleVersionConflict}
          onNotFoundOnSubmit={handleNotFoundOnSubmit}
          onSuccess={onSuccess}
          onCancel={onClose}
          onSubmittingChange={onSubmittingChange}
        />
      )}
    </>
  )
}

export function PlanFormModal({ target, onClose, onSuccess, onListStale }: PlanFormModalProps) {
  const [isSubmitting, setIsSubmitting] = useState(false)

  const handleClose = () => {
    setIsSubmitting(false)
    onClose()
  }

  return (
    <Modal.Backdrop
      isOpen={target !== null}
      isDismissable={false}
      isKeyboardDismissDisabled={isSubmitting}
      onOpenChange={(open) => {
        if (!open && !isSubmitting) {
          handleClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[880px]">
          {target !== null ? (
            <PlanFormModalContent
              key={target.mode === 'create' ? 'create' : `edit:${target.planId}`}
              target={target}
              onClose={handleClose}
              onSuccess={(result) => {
                setIsSubmitting(false)
                onSuccess(result)
              }}
              onListStale={onListStale}
              onSubmittingChange={setIsSubmitting}
            />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
