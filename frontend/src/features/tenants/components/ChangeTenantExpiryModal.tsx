import { Alert, Button, Description, FieldError, Input, Label, Modal, TextField } from '@heroui/react'
import { CalendarClock, X } from 'lucide-react'
import { useRef, useState } from 'react'

import type { TenantListItem } from '@/api/generated/model'
import { formatIsoToShanghaiDateTimeLocal, validateTenantExpiryInput } from '@/features/tenants/utils/expiry-datetime'
import {
  extractTenantValidationErrors,
  resolveTenantActionError,
  type TenantActionErrorResolution,
} from '@/features/tenants/utils/tenant-errors'
import { formatDateTime } from '@/lib/format'

export interface ChangeTenantExpiryModalProps {
  tenant: TenantListItem | null
  isSubmitting: boolean
  onClose: () => void
  onSubmit: (tenant: TenantListItem, expiresAt: string | null) => Promise<void>
  onFatalError: (resolution: Extract<TenantActionErrorResolution, { shouldRefreshList: true }>) => void
}

const EXPIRY_FIELDS = ['expires_at'] as const

interface ChangeTenantExpiryFormProps {
  tenant: TenantListItem
  isSubmitting: boolean
  onClose: () => void
  onSubmit: (tenant: TenantListItem, expiresAt: string | null) => Promise<void>
  onFatalError: (resolution: Extract<TenantActionErrorResolution, { shouldRefreshList: true }>) => void
}

function ChangeTenantExpiryForm({
  tenant,
  isSubmitting,
  onClose,
  onSubmit,
  onFatalError,
}: ChangeTenantExpiryFormProps) {
  const inputRef = useRef<HTMLInputElement | null>(null)
  const [inputResetKey, setInputResetKey] = useState(0)
  const [inputValue, setInputValue] = useState<string>(() => formatIsoToShanghaiDateTimeLocal(tenant.expires_at))
  const [hasBadInput, setHasBadInput] = useState(false)
  const [fieldError, setFieldError] = useState<string | null>(null)
  const [modalError, setModalError] = useState<string | null>(null)

  const syncInputState = (nextValue: string, nextBadInput: boolean) => {
    setInputValue(nextValue)
    setHasBadInput(nextBadInput)
    setModalError(null)
    const validation = validateTenantExpiryInput(nextValue, Date.now(), { badInput: nextBadInput })
    setFieldError(validation.ok ? null : validation.error)
  }

  const handleInputChange = (nextValue: string) => {
    const nextBadInput = inputRef.current?.validity.badInput === true
    syncInputState(nextValue, nextBadInput)
  }

  const handleClearToNeverExpire = () => {
    // 原生 datetime-local 在 badInput=true 时 DOM value 已是空串，显式重置节点确保清除残留分段
    if (inputRef.current !== null) {
      inputRef.current.value = ''
    }
    setInputResetKey((prev) => prev + 1)
    setInputValue('')
    setHasBadInput(false)
    setFieldError(null)
    setModalError(null)
  }

  const handleSubmit = async () => {
    setModalError(null)
    const effectiveBadInput = inputRef.current !== null ? inputRef.current.validity.badInput : hasBadInput
    if (effectiveBadInput !== hasBadInput) {
      setHasBadInput(effectiveBadInput)
    }

    const validation = validateTenantExpiryInput(inputValue, Date.now(), { badInput: effectiveBadInput })
    if (!validation.ok) {
      setFieldError(validation.error)
      return
    }

    setFieldError(null)
    try {
      await onSubmit(tenant, validation.iso)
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
        const { fieldErrors, unmatchedMessages } = extractTenantValidationErrors(resolution.detail, EXPIRY_FIELDS)
        if (fieldErrors.expires_at) {
          setFieldError(fieldErrors.expires_at)
        }
        if (unmatchedMessages.length > 0) {
          setModalError(unmatchedMessages.join('；'))
        } else if (!fieldErrors.expires_at) {
          setModalError(resolution.message)
        }
        return
      }
      setModalError(resolution.message)
    }
  }

  const isClearingToNeverExpire = !hasBadInput && inputValue.trim() === ''

  return (
    <>
      <Modal.CloseTrigger aria-label="关闭修改到期时间弹窗" isDisabled={isSubmitting} />
      <Modal.Header>
        <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
          <CalendarClock className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <Modal.Heading>修改到期时间</Modal.Heading>
      </Modal.Header>

      <Modal.Body className="flex flex-col gap-4">
        <div className="rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted">
          <p className="text-foreground">
            租户：<span className="font-medium">{tenant.name}</span>（<span className="font-mono">{tenant.code}</span>）
          </p>
          <p className="mt-1 tabular-nums">
            当前到期时间：
            <span className="font-medium text-foreground">
              {formatDateTime(tenant.expires_at, { emptyText: '不到期' })}
            </span>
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

        <form
          id="change-tenant-expiry-form"
          noValidate
          className="flex flex-col gap-3"
          onSubmit={(event) => {
            event.preventDefault()
            void handleSubmit()
          }}
        >
          <TextField
            fullWidth
            name="expires_at"
            value={inputValue}
            onChange={handleInputChange}
            isDisabled={isSubmitting}
            isInvalid={Boolean(fieldError)}
            validationBehavior="aria"
          >
            <Label className="text-sm font-medium text-foreground">到期时间（北京时间 UTC+8）</Label>
            <Input
              key={inputResetKey}
              ref={inputRef}
              fullWidth
              type="datetime-local"
              className="tabular-nums"
              onInput={(event) => {
                const target = event.currentTarget
                syncInputState(target.value, target.validity.badInput)
              }}
            />
            {fieldError !== null ? (
              <FieldError>{fieldError}</FieldError>
            ) : (
              <Description>留空表示「不到期」（永不过期）；填写具体时间时必须晚于当前时间。</Description>
            )}
          </TextField>

          <div className="flex items-center justify-between gap-2">
            <span className="text-xs text-muted">
              {isClearingToNeverExpire ? '当前已设置为「不到期」' : '可随时清空为永不到期'}
            </span>
            <Button
              type="button"
              size="sm"
              variant="outline"
              isDisabled={isSubmitting || isClearingToNeverExpire}
              onPress={handleClearToNeverExpire}
            >
              <X className="size-3.5" aria-hidden="true" />
              清空为不到期
            </Button>
          </div>
        </form>
      </Modal.Body>

      <Modal.Footer>
        <Button variant="outline" isDisabled={isSubmitting} onPress={onClose}>
          取消
        </Button>
        <Button type="submit" form="change-tenant-expiry-form" variant="primary" isPending={isSubmitting}>
          保存
        </Button>
      </Modal.Footer>
    </>
  )
}

export function ChangeTenantExpiryModal({
  tenant,
  isSubmitting,
  onClose,
  onSubmit,
  onFatalError,
}: ChangeTenantExpiryModalProps) {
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
            <ChangeTenantExpiryForm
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
