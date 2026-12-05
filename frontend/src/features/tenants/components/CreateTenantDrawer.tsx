import {
  Alert,
  Button,
  Description,
  Drawer,
  FieldError,
  Input,
  Label,
  ListBox,
  Radio,
  RadioGroup,
  Select,
  Spinner,
  TextField,
} from '@heroui/react'
import { Check, Search, UserCheck, X } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { Controller, useForm, useWatch } from 'react-hook-form'

import {
  ErrorCode,
  type PlanListItem,
  type TenantAdminCandidateItem,
  type TenantListItem,
  type TenantProvisioningResponse,
} from '@/api/generated/model'
import { createTenant, listTenantAdminCandidates } from '@/api/generated/react-query/tenants/tenants'
import {
  ADMIN_CANDIDATE_KEYWORD_MAX_LENGTH,
  ADMIN_CANDIDATE_KEYWORD_MIN_LENGTH,
  ADMIN_CANDIDATE_PAGE_SIZE,
  ADMIN_CANDIDATE_SEARCH_DEBOUNCE_MS,
} from '@/features/tenants/constants'
import {
  applyCreateTenantServerValidationErrors,
  buildCreateTenantPayload,
  buildDefaultCreateTenantFormValues,
  createTenantFormResolver,
  type CreateTenantFormValues,
  type InitialAdminMode,
} from '@/features/tenants/utils/create-tenant-validation'
import { useAllEnabledPlans } from '@/features/tenants/utils/enabled-plans'
import { INCOMPLETE_EXPIRY_INPUT_ERROR } from '@/features/tenants/utils/expiry-datetime'
import {
  resolveAdminCandidatesSearchError,
  resolveEnabledPlansLoadError,
  resolveTenantActionError,
} from '@/features/tenants/utils/tenant-errors'
import { ApiError, isStaleSessionResponseError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'

export interface CreateTenantSuccessResult {
  tenant: TenantListItem
  provisioning: TenantProvisioningResponse
  initialAdminPassword: string | null
  newAdminInfo: {
    username: string
    displayName: string
  } | null
}

export interface CreateTenantDrawerProps {
  isOpen: boolean
  onClose: () => void
  onSuccess: (result: CreateTenantSuccessResult) => void
}

function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === 'AbortError'
}

interface CandidateSearchState {
  status: 'idle' | 'loading' | 'success' | 'error'
  items: TenantAdminCandidateItem[]
  total: number
  errorMessage: string | null
}

const INITIAL_CANDIDATE_STATE: CandidateSearchState = {
  status: 'idle',
  items: [],
  total: 0,
  errorMessage: null,
}

interface ExistingAdminSearchSectionProps {
  selectedAccountId: string
  selectedCandidate: TenantAdminCandidateItem | null
  isDisabled: boolean
  errorText?: string
  onSelectCandidate: (candidate: TenantAdminCandidateItem | null) => void
}

function ExistingAdminSearchSection({
  selectedAccountId,
  selectedCandidate,
  isDisabled,
  errorText,
  onSelectCandidate,
}: ExistingAdminSearchSectionProps) {
  const [keywordInput, setKeywordInput] = useState('')
  const [lastSearchedKeyword, setLastSearchedKeyword] = useState('')
  const [searchState, setSearchState] = useState<CandidateSearchState>(INITIAL_CANDIDATE_STATE)

  const isComposingRef = useRef(false)
  const debounceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const activeControllerRef = useRef<AbortController | null>(null)

  const clearDebounceTimer = () => {
    if (debounceTimerRef.current !== null) {
      clearTimeout(debounceTimerRef.current)
      debounceTimerRef.current = null
    }
  }

  const abortActiveSearch = () => {
    if (activeControllerRef.current !== null) {
      activeControllerRef.current.abort()
      activeControllerRef.current = null
    }
  }

  const executeCandidateSearch = (keyword: string) => {
    abortActiveSearch()
    const controller = new AbortController()
    activeControllerRef.current = controller
    setLastSearchedKeyword(keyword)
    setSearchState((prev) => ({
      ...prev,
      status: 'loading',
      errorMessage: null,
    }))

    void (async () => {
      try {
        const response = await listTenantAdminCandidates(
          {
            keyword,
            page: 1,
            page_size: ADMIN_CANDIDATE_PAGE_SIZE,
          },
          { signal: controller.signal },
        )

        if (controller.signal.aborted || activeControllerRef.current !== controller) {
          return
        }

        if (response.status === 200) {
          setSearchState({
            status: 'success',
            items: response.data.items,
            total: response.data.total,
            errorMessage: null,
          })
        }
      } catch (error) {
        if (
          controller.signal.aborted ||
          activeControllerRef.current !== controller ||
          isAbortError(error) ||
          isStaleSessionResponseError(error)
        ) {
          return
        }
        setSearchState({
          status: 'error',
          items: [],
          total: 0,
          errorMessage: resolveAdminCandidatesSearchError(error),
        })
      } finally {
        if (activeControllerRef.current === controller) {
          activeControllerRef.current = null
        }
      }
    })()
  }

  const scheduleDebouncedKeyword = (rawValue: string) => {
    clearDebounceTimer()
    const trimmed = rawValue.trim()
    if (trimmed.length < ADMIN_CANDIDATE_KEYWORD_MIN_LENGTH || trimmed.length > ADMIN_CANDIDATE_KEYWORD_MAX_LENGTH) {
      abortActiveSearch()
      setLastSearchedKeyword('')
      setSearchState(INITIAL_CANDIDATE_STATE)
      return
    }
    debounceTimerRef.current = setTimeout(() => {
      debounceTimerRef.current = null
      executeCandidateSearch(trimmed)
    }, ADMIN_CANDIDATE_SEARCH_DEBOUNCE_MS)
  }

  useEffect(() => {
    return () => {
      clearDebounceTimer()
      abortActiveSearch()
    }
  }, [])

  const trimmedInput = keywordInput.trim()
  const isTooShort = trimmedInput.length > 0 && trimmedInput.length < ADMIN_CANDIDATE_KEYWORD_MIN_LENGTH
  const isTooLong = trimmedInput.length > ADMIN_CANDIDATE_KEYWORD_MAX_LENGTH

  return (
    <div className="flex flex-col gap-3">
      <TextField
        fullWidth
        name="candidate_keyword"
        value={keywordInput}
        isDisabled={isDisabled}
        isInvalid={isTooLong}
        validationBehavior="aria"
        onChange={(nextValue) => {
          setKeywordInput(nextValue)
          if (!isComposingRef.current) {
            scheduleDebouncedKeyword(nextValue)
          }
        }}
      >
        <Label className="text-sm font-medium text-foreground">搜索已有平台账号</Label>
        <div className="relative flex items-center">
          <Search className="pointer-events-none absolute left-2.5 size-3.5 text-muted" aria-hidden="true" />
          <Input
            fullWidth
            type="text"
            placeholder="输入用户名、姓名或邮箱关键字（至少 2 个字符）"
            className="pl-8"
            autoComplete="off"
            onCompositionStart={() => {
              isComposingRef.current = true
            }}
            onCompositionEnd={(event) => {
              isComposingRef.current = false
              scheduleDebouncedKeyword(event.currentTarget.value)
            }}
          />
        </div>
        {isTooLong ? (
          <FieldError>搜索关键字不能超过 {formatNumber(ADMIN_CANDIDATE_KEYWORD_MAX_LENGTH)} 个字符</FieldError>
        ) : (
          <Description>
            {isTooShort
              ? `请至少输入 ${formatNumber(ADMIN_CANDIDATE_KEYWORD_MIN_LENGTH)} 个字符开始远程搜索`
              : '仅展示状态正常的平台账号，支持按用户名、姓名或邮箱模糊匹配'}
          </Description>
        )}
      </TextField>

      {selectedCandidate !== null && selectedAccountId === selectedCandidate.account_id ? (
        <div
          data-testid="selected-admin-candidate"
          className="flex items-center justify-between gap-2 rounded-md border border-accent-border bg-accent-soft px-3 py-2 text-xs"
        >
          <div className="flex min-w-0 items-center gap-2">
            <UserCheck className="size-4 shrink-0 text-accent-soft-foreground" aria-hidden="true" />
            <div className="min-w-0">
              <p className="truncate font-medium text-foreground">
                已选择：{selectedCandidate.display_name}（
                <span className="font-mono">{selectedCandidate.username}</span>）
              </p>
              <p className="truncate text-muted">{selectedCandidate.email}</p>
            </div>
          </div>
          <Button
            type="button"
            size="sm"
            variant="ghost"
            isDisabled={isDisabled}
            onPress={() => {
              onSelectCandidate(null)
            }}
          >
            <X className="size-3.5" aria-hidden="true" />
            清除
          </Button>
        </div>
      ) : null}

      {searchState.status === 'loading' ? (
        <div className="flex items-center justify-center gap-2 rounded-lg border border-separator bg-surface-secondary py-5 text-xs text-muted">
          <Spinner size="sm" />
          <span>正在搜索候选平台账号…</span>
        </div>
      ) : searchState.status === 'error' ? (
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Description>{searchState.errorMessage ?? '搜索候选账号失败，请点击重试'}</Alert.Description>
          </Alert.Content>
          <Button
            type="button"
            size="sm"
            variant="outline"
            onPress={() => {
              const targetKeyword = lastSearchedKeyword || keywordInput.trim()
              if (
                targetKeyword.length >= ADMIN_CANDIDATE_KEYWORD_MIN_LENGTH &&
                targetKeyword.length <= ADMIN_CANDIDATE_KEYWORD_MAX_LENGTH
              ) {
                executeCandidateSearch(targetKeyword)
              }
            }}
          >
            重试
          </Button>
        </Alert>
      ) : searchState.status === 'success' ? (
        searchState.items.length === 0 ? (
          <div className="rounded-lg border border-separator bg-surface-secondary px-3 py-4 text-center text-xs text-muted">
            未找到匹配的正常平台账号，请更换关键字或切换为「新建账号」。
          </div>
        ) : (
          <div className="flex flex-col gap-1.5">
            <div className="flex items-center justify-between text-xs text-muted tabular-nums">
              <span>匹配结果（点击选择）</span>
              <span>
                显示 {formatNumber(searchState.items.length)} / 共 {formatNumber(searchState.total)} 条
              </span>
            </div>
            <div
              role="listbox"
              aria-label="候选平台账号列表"
              className="flex max-h-48 flex-col gap-1 overflow-y-auto rounded-lg border border-separator bg-surface-secondary p-1.5"
            >
              {searchState.items.map((candidate) => {
                const isSelected = selectedAccountId === candidate.account_id
                return (
                  <button
                    key={candidate.account_id}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    disabled={isDisabled}
                    onClick={() => {
                      onSelectCandidate(candidate)
                    }}
                    className={`flex w-full items-center justify-between gap-2 rounded-md border px-2.5 py-2 text-left transition-colors focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-accent motion-reduce:transition-none ${
                      isSelected
                        ? 'border-accent-border bg-accent-soft text-foreground'
                        : 'border-transparent bg-surface text-foreground hover:bg-default'
                    }`}
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5">
                        <span className="truncate text-sm font-medium text-foreground">{candidate.display_name}</span>
                        <span className="truncate font-mono text-xs text-muted">@{candidate.username}</span>
                      </div>
                      <p className="truncate text-xs text-muted">{candidate.email}</p>
                    </div>
                    {isSelected ? (
                      <Check className="size-4 shrink-0 text-accent-soft-foreground" aria-hidden="true" />
                    ) : null}
                  </button>
                )
              })}
            </div>
          </div>
        )
      ) : null}

      {errorText ? (
        <p role="alert" className="text-xs text-danger">
          {errorText}
        </p>
      ) : null}
    </div>
  )
}

interface CreateTenantFormInnerProps {
  onClose: () => void
  onSuccess: (result: CreateTenantSuccessResult) => void
  onSubmittingChange: (submitting: boolean) => void
}

function CreateTenantFormInner({ onClose, onSuccess, onSubmittingChange }: CreateTenantFormInnerProps) {
  const expiryInputRef = useRef<HTMLInputElement | null>(null)
  const [expiryResetKey, setExpiryResetKey] = useState(0)
  const [hasExpiryBadInput, setHasExpiryBadInput] = useState(false)
  const [selectedCandidate, setSelectedCandidate] = useState<TenantAdminCandidateItem | null>(null)
  const [formError, setFormError] = useState<string | null>(null)
  const [isSubmittingRequest, setIsSubmittingRequest] = useState(false)

  const plansQuery = useAllEnabledPlans(true)
  const enabledPlans: PlanListItem[] = plansQuery.data ?? []

  const {
    control,
    handleSubmit,
    setError,
    setValue,
    clearErrors,
    trigger,
    formState: { isSubmitting },
  } = useForm<CreateTenantFormValues>({
    defaultValues: buildDefaultCreateTenantFormValues(),
    mode: 'onChange',
    reValidateMode: 'onChange',
    resolver: createTenantFormResolver({
      expiryBadInput: hasExpiryBadInput,
    }),
  })

  const adminMode = useWatch({ control, name: 'initial_admin.mode' })
  const expiresAtValue = useWatch({ control, name: 'expires_at' })
  const isBusy = isSubmitting || isSubmittingRequest
  const isClearingExpiry = !hasExpiryBadInput && expiresAtValue.trim() === ''

  const handleModeChange = (nextMode: InitialAdminMode) => {
    setValue('initial_admin.mode', nextMode, { shouldValidate: false })
    clearErrors('initial_admin')
    setFormError(null)
  }

  const handleClearExpiry = () => {
    if (expiryInputRef.current !== null) {
      expiryInputRef.current.value = ''
    }
    setExpiryResetKey((prev) => prev + 1)
    setHasExpiryBadInput(false)
    setValue('expires_at', '', { shouldValidate: false })
    clearErrors('expires_at')
    setFormError(null)
  }

  const onSubmit = async (values: CreateTenantFormValues) => {
    setFormError(null)
    const effectiveBadInput =
      expiryInputRef.current !== null ? expiryInputRef.current.validity.badInput : hasExpiryBadInput
    if (effectiveBadInput) {
      setHasExpiryBadInput(true)
    }

    const payloadResult = buildCreateTenantPayload(values, Date.now(), { badInput: effectiveBadInput })
    if (!payloadResult.ok) {
      setError('expires_at', { type: 'validate', message: payloadResult.expiryError })
      return
    }

    const payload = payloadResult.payload
    setIsSubmittingRequest(true)
    onSubmittingChange(true)

    try {
      // 直接调用生成函数 createTenant，避免一次性 initial_admin_password 写入 React Query MutationCache
      const response = await createTenant(payload)

      if (response.status === 202) {
        const newAdminInfo =
          payload.initial_admin.mode === 'new'
            ? {
                username: payload.initial_admin.username,
                displayName: payload.initial_admin.display_name,
              }
            : null

        onSuccess({
          tenant: response.data.tenant,
          provisioning: response.data.provisioning,
          initialAdminPassword: response.data.initial_admin_password,
          newAdminInfo,
        })
      }
    } catch (error) {
      const resolution = resolveTenantActionError(error)
      if (resolution === null) {
        return
      }

      if (resolution.kind === 'validation') {
        if (error instanceof ApiError && error.code === ErrorCode.VALIDATION_FAILED) {
          const { appliedCount, unmatchedMessages } = applyCreateTenantServerValidationErrors(error.detail, setError)
          if (unmatchedMessages.length > 0) {
            setFormError(unmatchedMessages.join('；'))
          } else if (appliedCount === 0) {
            setFormError(resolution.message)
          }
        } else {
          setFormError(resolution.message)
        }
        return
      }

      setFormError(resolution.message)
    } finally {
      setIsSubmittingRequest(false)
      onSubmittingChange(false)
    }
  }

  return (
    <>
      <Drawer.CloseTrigger aria-label="关闭开通租户向导" isDisabled={isBusy} />
      <Drawer.Header className="border-b border-separator pb-4">
        <Drawer.Heading>开通租户</Drawer.Heading>
      </Drawer.Header>

      <form
        noValidate
        className="flex min-h-0 flex-1 flex-col overflow-hidden"
        onSubmit={(event) => {
          void handleSubmit(onSubmit)(event)
        }}
      >
        <Drawer.Body className="flex flex-col gap-5 py-4">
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

          <section aria-labelledby="create-tenant-basic-heading" className="flex flex-col gap-3">
            <div className="flex flex-col gap-0.5">
              <h3 id="create-tenant-basic-heading" className="text-sm font-semibold text-foreground">
                租户信息
              </h3>
              <p className="text-xs text-muted">配置新租户的编码、名称、绑定功能套餐与可选到期时间</p>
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
                    isDisabled={isBusy}
                    isRequired
                    isInvalid={Boolean(fieldState.error)}
                    validationBehavior="aria"
                  >
                    <Label className="text-sm font-medium text-foreground">租户编码</Label>
                    <Input
                      ref={field.ref}
                      fullWidth
                      type="text"
                      placeholder="如 alpha、sales_team"
                      className="font-mono"
                      autoComplete="off"
                    />
                    <Description>2–30 位小写字母、数字或下划线，以小写字母开头，创建后不可修改</Description>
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
                    <Label className="text-sm font-medium text-foreground">租户名称</Label>
                    <Input ref={field.ref} fullWidth type="text" placeholder="如 阿尔法事业部" autoComplete="off" />
                    <Description>1–64 个字符，用于平台与租户展示</Description>
                    {fieldState.error?.message ? <FieldError>{fieldState.error.message}</FieldError> : null}
                  </TextField>
                )}
              />
            </div>

            <Controller
              control={control}
              name="plan_id"
              render={({ field, fieldState }) =>
                plansQuery.isPending ? (
                  <div className="flex items-center justify-center gap-2 rounded-lg border border-separator bg-surface-secondary py-5 text-xs text-muted">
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
                      type="button"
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
                    name={field.name}
                    placeholder="请选择启用中的功能套餐"
                    value={field.value || null}
                    isDisabled={isBusy}
                    isRequired
                    isInvalid={Boolean(fieldState.error)}
                    validationBehavior="aria"
                    onChange={(value) => {
                      const nextValue = typeof value === 'string' ? value : ''
                      field.onChange(nextValue)
                      setFormError(null)
                    }}
                  >
                    <Label className="text-sm font-medium text-foreground">绑定套餐</Label>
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
                    {fieldState.error?.message ? (
                      <FieldError>{fieldState.error.message}</FieldError>
                    ) : (
                      <Description>仅列出处于启用状态的功能套餐</Description>
                    )}
                  </Select>
                )
              }
            />

            <Controller
              control={control}
              name="expires_at"
              render={({ field, fieldState }) => (
                <div className="flex flex-col gap-2">
                  <TextField
                    fullWidth
                    name={field.name}
                    value={field.value}
                    onChange={(nextValue) => {
                      const nextBadInput = expiryInputRef.current?.validity.badInput === true
                      setHasExpiryBadInput(nextBadInput)
                      field.onChange(nextValue)
                      setFormError(null)
                    }}
                    onBlur={field.onBlur}
                    isDisabled={isBusy}
                    isInvalid={Boolean(fieldState.error)}
                    validationBehavior="aria"
                  >
                    <Label className="text-sm font-medium text-foreground">到期时间（选填，北京时间 UTC+8）</Label>
                    <Input
                      key={expiryResetKey}
                      ref={expiryInputRef}
                      fullWidth
                      type="datetime-local"
                      className="tabular-nums"
                      onInput={(event) => {
                        const target = event.currentTarget
                        const isBadInput = target.validity.badInput
                        setHasExpiryBadInput(isBadInput)
                        field.onChange(target.value)
                        if (isBadInput) {
                          setError('expires_at', { type: 'validate', message: INCOMPLETE_EXPIRY_INPUT_ERROR })
                        } else {
                          void trigger('expires_at')
                        }
                      }}
                    />
                    {fieldState.error?.message ? (
                      <FieldError>{fieldState.error.message}</FieldError>
                    ) : (
                      <Description>留空表示「不到期」（永不过期）；填写具体时间时必须晚于当前时间</Description>
                    )}
                  </TextField>

                  <div className="flex items-center justify-between gap-2">
                    <span className="text-xs text-muted">
                      {isClearingExpiry ? '当前为「不到期」' : '可随时清空为永不到期'}
                    </span>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      isDisabled={isBusy || isClearingExpiry}
                      onPress={handleClearExpiry}
                    >
                      <X className="size-3.5" aria-hidden="true" />
                      清空为不到期
                    </Button>
                  </div>
                </div>
              )}
            />
          </section>

          <section
            aria-labelledby="create-tenant-admin-heading"
            className="flex flex-col gap-3 border-t border-separator pt-4"
          >
            <div className="flex flex-col gap-0.5">
              <h3 id="create-tenant-admin-heading" className="text-sm font-semibold text-foreground">
                初始租户管理员
              </h3>
              <p className="text-xs text-muted">选择已有平台账号或直接新建账号作为该租户的初始管理员</p>
            </div>

            <RadioGroup
              aria-label="初始租户管理员模式"
              name="initial_admin_mode"
              orientation="horizontal"
              value={adminMode}
              isDisabled={isBusy}
              onChange={(value) => {
                if (value === 'existing' || value === 'new') {
                  handleModeChange(value)
                }
              }}
            >
              <Radio value="existing">
                <Radio.Content>
                  <Radio.Control>
                    <Radio.Indicator />
                  </Radio.Control>
                  选择已有账号
                </Radio.Content>
              </Radio>
              <Radio value="new">
                <Radio.Content>
                  <Radio.Control>
                    <Radio.Indicator />
                  </Radio.Control>
                  新建账号
                </Radio.Content>
              </Radio>
            </RadioGroup>

            {adminMode === 'existing' ? (
              <Controller
                control={control}
                name="initial_admin.account_id"
                render={({ field, fieldState }) => (
                  <ExistingAdminSearchSection
                    selectedAccountId={field.value}
                    selectedCandidate={selectedCandidate}
                    isDisabled={isBusy}
                    errorText={fieldState.error?.message}
                    onSelectCandidate={(candidate) => {
                      setSelectedCandidate(candidate)
                      field.onChange(candidate?.account_id ?? '')
                      setFormError(null)
                    }}
                  />
                )}
              />
            ) : (
              <div className="flex flex-col gap-3 rounded-lg border border-separator bg-surface-secondary p-3.5">
                <Controller
                  control={control}
                  name="initial_admin.username"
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
                      <Label className="text-sm font-medium text-foreground">用户名</Label>
                      <Input
                        ref={field.ref}
                        fullWidth
                        type="text"
                        placeholder="如 alpha_admin"
                        className="font-mono"
                        autoComplete="off"
                      />
                      <Description>3–32 位字母、数字、下划线（_）、点（.）或连字符（-）</Description>
                      {fieldState.error?.message ? <FieldError>{fieldState.error.message}</FieldError> : null}
                    </TextField>
                  )}
                />

                <Controller
                  control={control}
                  name="initial_admin.display_name"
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
                      <Label className="text-sm font-medium text-foreground">姓名</Label>
                      <Input ref={field.ref} fullWidth type="text" placeholder="如 张明" autoComplete="off" />
                      <Description>1–100 个字符</Description>
                      {fieldState.error?.message ? <FieldError>{fieldState.error.message}</FieldError> : null}
                    </TextField>
                  )}
                />

                <Controller
                  control={control}
                  name="initial_admin.email"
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
                      <Label className="text-sm font-medium text-foreground">邮箱</Label>
                      <Input
                        ref={field.ref}
                        fullWidth
                        type="email"
                        placeholder="如 alpha_admin@example.com"
                        autoComplete="off"
                      />
                      <Description>提交后系统将自动生成一次性初始密码并仅展示一次</Description>
                      {fieldState.error?.message ? <FieldError>{fieldState.error.message}</FieldError> : null}
                    </TextField>
                  )}
                />
              </div>
            )}
          </section>
        </Drawer.Body>

        <Drawer.Footer className="border-t border-separator pt-4">
          <Button variant="outline" isDisabled={isBusy} onPress={onClose}>
            取消
          </Button>
          <Button
            type="submit"
            variant="primary"
            isDisabled={isBusy || plansQuery.isPending || plansQuery.isError || enabledPlans.length === 0}
            isPending={isBusy}
          >
            {({ isPending }) => (
              <>
                {isPending ? <Spinner color="current" size="sm" /> : null}
                {isPending ? '提交中…' : '提交开通'}
              </>
            )}
          </Button>
        </Drawer.Footer>
      </form>
    </>
  )
}

export function CreateTenantDrawer({ isOpen, onClose, onSuccess }: CreateTenantDrawerProps) {
  const [isSubmitting, setIsSubmitting] = useState(false)

  const handleClose = () => {
    setIsSubmitting(false)
    onClose()
  }

  return (
    <Drawer.Backdrop
      isOpen={isOpen}
      isDismissable={false}
      isKeyboardDismissDisabled={isSubmitting}
      onOpenChange={(open) => {
        if (!open && !isSubmitting) {
          handleClose()
        }
      }}
    >
      <Drawer.Content placement="right">
        <Drawer.Dialog className="w-full sm:w-[560px] sm:max-w-[90vw]">
          {isOpen ? (
            <CreateTenantFormInner
              onClose={handleClose}
              onSuccess={(result) => {
                setIsSubmitting(false)
                onSuccess(result)
              }}
              onSubmittingChange={setIsSubmitting}
            />
          ) : null}
        </Drawer.Dialog>
      </Drawer.Content>
    </Drawer.Backdrop>
  )
}
