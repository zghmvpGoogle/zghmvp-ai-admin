import { Alert, Button, Description, FieldError, Label, ListBox, Modal, Select, Spinner } from '@heroui/react'
import { Layers } from 'lucide-react'
import { useState } from 'react'

import { PlanStatus, type PlanListItem, type TenantListItem } from '@/api/generated/model'
import { useListPlans } from '@/api/generated/react-query/plans/plans'
import { ENABLED_PLANS_FETCH_PAGE_SIZE } from '@/features/tenants/constants'
import {
  extractTenantValidationErrors,
  resolveEnabledPlansLoadError,
  resolveTenantActionError,
  type TenantActionErrorResolution,
} from '@/features/tenants/utils/tenant-errors'

export interface ChangeTenantPlanModalProps {
  tenant: TenantListItem | null
  isSubmitting: boolean
  onClose: () => void
  onSubmit: (tenant: TenantListItem, planId: string) => Promise<void>
  onFatalError: (resolution: Extract<TenantActionErrorResolution, { shouldRefreshList: true }>) => void
}

const PLAN_FIELDS = ['plan_id'] as const

interface ChangeTenantPlanFormProps {
  tenant: TenantListItem
  isSubmitting: boolean
  onClose: () => void
  onSubmit: (tenant: TenantListItem, planId: string) => Promise<void>
  onFatalError: (resolution: Extract<TenantActionErrorResolution, { shouldRefreshList: true }>) => void
}

function ChangeTenantPlanForm({ tenant, isSubmitting, onClose, onSubmit, onFatalError }: ChangeTenantPlanFormProps) {
  const [selectedPlanId, setSelectedPlanId] = useState<string>(tenant.plan.plan_id)
  const [planFieldError, setPlanFieldError] = useState<string | null>(null)
  const [modalError, setModalError] = useState<string | null>(null)

  const plansQuery = useListPlans({
    page: 1,
    page_size: ENABLED_PLANS_FETCH_PAGE_SIZE,
    status: PlanStatus.enabled,
  })

  const enabledPlans: PlanListItem[] = plansQuery.data?.status === 200 ? plansQuery.data.data.items : []
  const isCurrentPlanEnabled = enabledPlans.some((plan) => plan.plan_id === tenant.plan.plan_id)
  const effectiveSelectedPlanId = enabledPlans.some((plan) => plan.plan_id === selectedPlanId) ? selectedPlanId : null

  const handleConfirm = async () => {
    setModalError(null)
    if (effectiveSelectedPlanId === null) {
      setPlanFieldError('请先选择一个启用中的功能套餐')
      return
    }

    setPlanFieldError(null)
    try {
      await onSubmit(tenant, effectiveSelectedPlanId)
    } catch (error) {
      const resolution = resolveTenantActionError(error)
      if (resolution === null) {
        return
      }
      if (resolution.shouldRefreshList) {
        onFatalError(resolution)
        return
      }
      if (resolution.kind === 'validation') {
        const { fieldErrors, unmatchedMessages } = extractTenantValidationErrors(resolution.detail, PLAN_FIELDS)
        if (fieldErrors.plan_id) {
          setPlanFieldError(fieldErrors.plan_id)
        }
        if (unmatchedMessages.length > 0) {
          setModalError(unmatchedMessages.join('；'))
        } else if (!fieldErrors.plan_id) {
          setModalError(resolution.message)
        }
        return
      }
      setModalError(resolution.message)
    }
  }

  return (
    <>
      <Modal.CloseTrigger aria-label="关闭修改套餐弹窗" isDisabled={isSubmitting} />
      <Modal.Header>
        <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
          <Layers className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <Modal.Heading>修改绑定套餐</Modal.Heading>
      </Modal.Header>

      <Modal.Body className="flex flex-col gap-4">
        <div className="rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted">
          <p className="text-foreground">
            租户：<span className="font-medium">{tenant.name}</span>（<span className="font-mono">{tenant.code}</span>）
          </p>
          <p className="mt-1">
            当前套餐：<span className="font-medium text-foreground">{tenant.plan.name}</span>（
            <span className="font-mono">{tenant.plan.code}</span>）
          </p>
        </div>

        {modalError !== null ? (
          <Alert status="danger" role="alert">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>{modalError}</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}

        {plansQuery.isPending ? (
          <div className="flex items-center justify-center gap-2 py-6 text-sm text-muted">
            <Spinner size="sm" />
            <span>正在加载启用中的功能套餐…</span>
          </div>
        ) : plansQuery.isError ? (
          <Alert status="danger" role="alert">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>加载套餐列表失败</Alert.Title>
              <Alert.Description>{resolveEnabledPlansLoadError(plansQuery.error)}</Alert.Description>
            </Alert.Content>
            <Button
              size="sm"
              variant="outline"
              onPress={() => {
                void plansQuery.refetch()
              }}
            >
              重试
            </Button>
          </Alert>
        ) : enabledPlans.length === 0 ? (
          <Alert status="warning">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>暂无可选的启用套餐</Alert.Title>
              <Alert.Description>
                当前没有处于启用状态的功能套餐，请先在功能套餐管理中启用或新建套餐。
              </Alert.Description>
            </Alert.Content>
          </Alert>
        ) : (
          <Select
            fullWidth
            name="plan_id"
            placeholder="请选择启用中的功能套餐"
            value={effectiveSelectedPlanId}
            isDisabled={isSubmitting}
            isInvalid={Boolean(planFieldError)}
            validationBehavior="aria"
            onChange={(value) => {
              const nextValue = typeof value === 'string' ? value : ''
              setSelectedPlanId(nextValue)
              setPlanFieldError(null)
              setModalError(null)
            }}
          >
            <Label className="text-sm font-medium text-foreground">目标功能套餐</Label>
            <Select.Trigger>
              <Select.Value />
              <Select.Indicator />
            </Select.Trigger>
            <Select.Popover>
              <ListBox>
                {enabledPlans.map((plan) => (
                  <ListBox.Item key={plan.plan_id} id={plan.plan_id} textValue={`${plan.name}（${plan.code}）`}>
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate text-sm text-foreground">{plan.name}</span>
                      <span className="shrink-0 font-mono text-xs text-muted">{plan.code}</span>
                    </div>
                    <ListBox.ItemIndicator />
                  </ListBox.Item>
                ))}
              </ListBox>
            </Select.Popover>
            {planFieldError !== null ? (
              <FieldError>{planFieldError}</FieldError>
            ) : (
              <Description>
                {isCurrentPlanEnabled
                  ? '仅展示处于启用状态的功能套餐，修改后立即生效。'
                  : '当前绑定套餐已停用，仅可切换至启用状态的功能套餐。'}
              </Description>
            )}
          </Select>
        )}
      </Modal.Body>

      <Modal.Footer>
        <Button variant="outline" isDisabled={isSubmitting} onPress={onClose}>
          取消
        </Button>
        <Button
          variant="primary"
          isDisabled={plansQuery.isPending || plansQuery.isError || enabledPlans.length === 0}
          isPending={isSubmitting}
          onPress={() => {
            void handleConfirm()
          }}
        >
          保存
        </Button>
      </Modal.Footer>
    </>
  )
}

export function ChangeTenantPlanModal({
  tenant,
  isSubmitting,
  onClose,
  onSubmit,
  onFatalError,
}: ChangeTenantPlanModalProps) {
  return (
    <Modal.Backdrop
      isOpen={tenant !== null}
      isDismissable={false}
      isKeyboardDismissDisabled={isSubmitting}
      onOpenChange={(open) => {
        if (!open && !isSubmitting) {
          onClose()
        }
      }}
    >
      <Modal.Container>
        <Modal.Dialog className="sm:max-w-[460px]">
          {tenant !== null ? (
            <ChangeTenantPlanForm
              key={tenant.tenant_id}
              tenant={tenant}
              isSubmitting={isSubmitting}
              onClose={onClose}
              onSubmit={onSubmit}
              onFatalError={onFatalError}
            />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
