/**
 * 独立私有分析资产治理清单与受控移交弹窗（BL-056 / ADR 0027）。
 *
 * 仅对真实有效内置租户管理员（is_tenant_admin === true）且具备对应分析管理权限
 * （analysis:dataset:manage / analysis:canvas:manage）展示。
 * 清单仅展示安全元数据（资产类型、名称、版本、归属员工状态、策略/分享计数、更新时间），
 * 严禁展示任何私有字段结构、报表正文或业务明细；移交严格携带 expected_version 乐观锁、
 * 审计原因并显式提示既有授权/策略不会自动撤销。
 */

import {
  Alert,
  Button,
  Chip,
  Description,
  Input,
  InputGroup,
  Label,
  Modal,
  Spinner,
  Tabs,
  TextArea,
  TextField,
} from '@heroui/react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { ArrowRightLeft, RefreshCw, Search, ShieldCheck, X } from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { useStore } from 'zustand'

import {
  ErrorCode,
  type ListStandaloneGovernanceAssetsAssetType,
  type ListStandaloneGovernanceDatasetsAssetType,
  type StandaloneGovernanceAssetItem,
  type StandaloneGovernanceAssetItemAssetType,
} from '@/api/generated/model'
import {
  getListAnalysisCanvasesQueryKey,
  getListAnalysisDashboardsQueryKey,
  getListAnalysisDatasetsQueryKey,
  getListAnalysisReportsQueryKey,
  getListStandaloneGovernanceAssetsQueryKey,
  getListStandaloneGovernanceDatasetsQueryKey,
  transferStandaloneAssetOwner,
  transferStandaloneDatasetOwner,
  useListStandaloneGovernanceAssets,
  useListStandaloneGovernanceDatasets,
} from '@/api/generated/react-query/analysis/analysis'
import { hasPermission } from '@/components/common/Can'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { useEmployeesListQuery } from '@/features/users/hooks'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

export interface StandaloneAssetGovernanceModalProps {
  isOpen: boolean
  tenant: string
  canManageDatasets: boolean
  canManageCanvases: boolean
  initialTab?: 'datasets' | 'assets'
  onClose: () => void
  onTransferred?: (message: string) => void
}

type GovernanceTab = 'datasets' | 'assets'

const ASSET_TYPE_LABELS: Readonly<Record<StandaloneGovernanceAssetItemAssetType, string>> = {
  file_dataset: '持久文件集',
  derived_dataset: '派生数据集',
  canvas: '分析画布',
  dashboard: '分析仪表盘',
  report: '分析报告',
}

const DATASET_TYPE_FILTER_OPTIONS: readonly ProSelectOption[] = [
  { value: 'all', label: '全部数据集类型' },
  { value: 'file_dataset', label: '持久文件集' },
  { value: 'derived_dataset', label: '派生数据集' },
]

const ASSET_TYPE_FILTER_OPTIONS: readonly ProSelectOption[] = [
  { value: 'all', label: '全部成果类型' },
  { value: 'canvas', label: '分析画布' },
  { value: 'dashboard', label: '分析仪表盘' },
  { value: 'report', label: '分析报告' },
]

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

function resolveTransferErrorMessage(error: unknown): string | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }
  if (error instanceof ApiError) {
    const detail = error.detail as Record<string, unknown> | null | undefined
    const reason = typeof detail?.reason === 'string' ? detail.reason : ''
    switch (error.code) {
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        if (reason === 'unpublished_crdt_draft') {
          return '该画布存在尚未发布的在线协同改动，系统已阻止移交以防草稿丢失。请通知协作者保存或丢弃协同草稿后再重试。'
        }
        return '目标资产版本已发生变化，请刷新治理清单后重试移交。'
      case ErrorCode.PERMISSION_DENIED:
        return '仅有效内置租户管理员且具备对应分析管理权限方可执行独立资产受控移交。'
      case ErrorCode.VALIDATION_FAILED:
        return '请确认目标接收人为本租户在职正式成员、非当前所有者，且填写了 2 至 200 字的移交原因。'
      case ErrorCode.NOT_FOUND:
        return '目标独立资产不存在或已归属分析项目，请刷新清单。'
      default:
        return '移交未完成，请稍后重试。'
    }
  }
  return '网络异常，移交请求未能完成，请重试。'
}

function isDatasetAssetType(
  assetType: StandaloneGovernanceAssetItemAssetType,
): assetType is 'file_dataset' | 'derived_dataset' {
  return assetType === 'file_dataset' || assetType === 'derived_dataset'
}

export function StandaloneAssetGovernanceModal({
  isOpen,
  tenant,
  canManageDatasets,
  canManageCanvases,
  initialTab,
  onClose,
  onTransferred,
}: StandaloneAssetGovernanceModalProps) {
  const session = useStore(sessionManager.store, (s) => s.session)
  const isTenantAdmin = Boolean(session?.is_tenant_admin)
  const canReadEmployees = hasPermission(session?.permissions, 'user:employee:read')
  const queryClient = useQueryClient()

  const defaultTab: GovernanceTab =
    initialTab === 'datasets' && canManageDatasets
      ? 'datasets'
      : initialTab === 'assets' && canManageCanvases
        ? 'assets'
        : canManageDatasets
          ? 'datasets'
          : 'assets'

  const [activeTab, setActiveTab] = useState<GovernanceTab>(defaultTab)
  const [typeFilter, setTypeFilter] = useState<string>('all')
  const [searchInput, setSearchInput] = useState('')
  const [keyword, setKeyword] = useState('')
  const composingRef = useRef(false)

  const [transferTarget, setTransferTarget] = useState<StandaloneGovernanceAssetItem | null>(null)
  const [employeeKeyword, setEmployeeKeyword] = useState('')
  const [targetEmployeeId, setTargetEmployeeId] = useState('')
  const [reason, setReason] = useState('')
  const [transferError, setTransferError] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<string | null>(null)

  // 弹窗关闭、租户切换或默认标签变更时同步重置表单状态，避免跨上下文残留。
  const contextKey = `${String(isOpen)}:${tenant}:${defaultTab}`
  const [prevContextKey, setPrevContextKey] = useState(contextKey)
  if (prevContextKey !== contextKey) {
    setPrevContextKey(contextKey)
    setTransferTarget(null)
    setEmployeeKeyword('')
    setTargetEmployeeId('')
    setReason('')
    setTransferError(null)
    if (!isOpen) {
      setFeedback(null)
    } else {
      setActiveTab(defaultTab)
      setTypeFilter('all')
      setSearchInput('')
      setKeyword('')
    }
  }

  useEffect(() => {
    return sessionManager.subscribeSessionReset(() => {
      setTransferTarget(null)
      setTransferError(null)
      setFeedback(null)
    })
  }, [])

  const effectiveTab: GovernanceTab =
    activeTab === 'datasets' && !canManageDatasets
      ? 'assets'
      : activeTab === 'assets' && !canManageCanvases
        ? 'datasets'
        : activeTab

  const datasetParams = useMemo(() => {
    const params: {
      asset_type?: ListStandaloneGovernanceDatasetsAssetType
      keyword?: string
      limit?: number
    } = { limit: 100 }
    if (typeFilter === 'file_dataset' || typeFilter === 'derived_dataset') {
      params.asset_type = typeFilter
    }
    if (keyword.trim()) {
      params.keyword = keyword.trim()
    }
    return params
  }, [typeFilter, keyword])

  const assetParams = useMemo(() => {
    const params: {
      asset_type?: ListStandaloneGovernanceAssetsAssetType
      keyword?: string
      limit?: number
    } = { limit: 100 }
    if (typeFilter === 'canvas' || typeFilter === 'dashboard' || typeFilter === 'report') {
      params.asset_type = typeFilter
    }
    if (keyword.trim()) {
      params.keyword = keyword.trim()
    }
    return params
  }, [typeFilter, keyword])

  const datasetsQueryKey = withTenantQueryKey(getListStandaloneGovernanceDatasetsQueryKey(datasetParams), tenant)
  const assetsQueryKey = withTenantQueryKey(getListStandaloneGovernanceAssetsQueryKey(assetParams), tenant)

  const datasetsQuery = useListStandaloneGovernanceDatasets(datasetParams, {
    query: {
      queryKey: datasetsQueryKey,
      enabled: isOpen && isTenantAdmin && canManageDatasets && effectiveTab === 'datasets',
      refetchOnMount: 'always',
    },
  })

  const assetsQuery = useListStandaloneGovernanceAssets(assetParams, {
    query: {
      queryKey: assetsQueryKey,
      enabled: isOpen && isTenantAdmin && canManageCanvases && effectiveTab === 'assets',
      refetchOnMount: 'always',
    },
  })

  const employeesQuery = useEmployeesListQuery(
    {
      page: 1,
      page_size: 20,
      ...(employeeKeyword.trim() ? { keyword: employeeKeyword.trim() } : {}),
    },
    sessionManager,
    {
      enabled: Boolean(isOpen && transferTarget && canReadEmployees),
      retry: false,
    },
  )

  const employeeOptions = useMemo<ProSelectOption[]>(() => {
    if (employeesQuery.data?.status !== 200) return []
    return employeesQuery.data.data.items
      .filter((emp) => emp.employee_id !== transferTarget?.owner_employee_id)
      .map((emp) => ({
        value: emp.employee_id,
        label: `${emp.display_name} · ${emp.employee_no}`,
        description: emp.primary_department.name || undefined,
      }))
  }, [employeesQuery.data, transferTarget?.owner_employee_id])

  const transferMutation = useMutation({
    mutationFn: async (input: { item: StandaloneGovernanceAssetItem; targetOwnerId: string; reasonText: string }) => {
      const payload = {
        target_owner_employee_id: input.targetOwnerId,
        expected_version: input.item.version,
        reason: input.reasonText,
      }
      if (isDatasetAssetType(input.item.asset_type)) {
        const res = await transferStandaloneDatasetOwner(input.item.asset_id, payload)
        if (res.status !== 200) throw new Error('移交独立数据集失败')
        return res.data
      }
      const res = await transferStandaloneAssetOwner(input.item.asset_type, input.item.asset_id, payload)
      if (res.status !== 200) throw new Error('移交独立分析资产失败')
      return res.data
    },
    onSuccess: async (result, variables) => {
      const msg = `已将${ASSET_TYPE_LABELS[variables.item.asset_type]}「${result.name}」移交至新所有者（版本 v${formatNumber(result.version)}）。`
      setFeedback(msg)
      setTransferTarget(null)
      setTargetEmployeeId('')
      setReason('')
      setTransferError(null)
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: withTenantQueryKey(getListStandaloneGovernanceDatasetsQueryKey(), tenant),
        }),
        queryClient.invalidateQueries({
          queryKey: withTenantQueryKey(getListStandaloneGovernanceAssetsQueryKey(), tenant),
        }),
        queryClient.invalidateQueries({ queryKey: withTenantQueryKey(getListAnalysisDatasetsQueryKey(), tenant) }),
        queryClient.invalidateQueries({ queryKey: withTenantQueryKey(getListAnalysisCanvasesQueryKey(), tenant) }),
        queryClient.invalidateQueries({ queryKey: withTenantQueryKey(getListAnalysisDashboardsQueryKey(), tenant) }),
        queryClient.invalidateQueries({ queryKey: withTenantQueryKey(getListAnalysisReportsQueryKey(), tenant) }),
      ])
      onTransferred?.(msg)
    },
    onError: (err) => {
      setTransferError(resolveTransferErrorMessage(err))
    },
  })

  if (!isOpen || !isTenantAdmin || (!canManageDatasets && !canManageCanvases)) {
    return null
  }

  const activeQuery = effectiveTab === 'datasets' ? datasetsQuery : assetsQuery
  const listData = activeQuery.data?.status === 200 ? activeQuery.data.data : null
  const items = listData?.items ?? []
  const total = listData?.total ?? 0

  const trimmedReason = reason.trim()
  const trimmedTargetId = targetEmployeeId.trim()
  const hasFilters = typeFilter !== 'all' || keyword.trim() !== ''

  const handleOpenTransfer = (item: StandaloneGovernanceAssetItem) => {
    setTransferTarget(item)
    setTargetEmployeeId('')
    setEmployeeKeyword('')
    setReason('')
    setTransferError(null)
  }

  const handleSubmitTransfer = () => {
    if (!transferTarget || transferMutation.isPending) return
    if (!UUID_RE.test(trimmedTargetId)) {
      setTransferError('请先选择或填写有效的目标在职员工编号（UUID）。')
      return
    }
    if (trimmedTargetId === transferTarget.owner_employee_id) {
      setTransferError('新所有者不能与当前所有者相同，请选择其他在职员工。')
      return
    }
    if (trimmedReason.length < 2 || trimmedReason.length > 200) {
      setTransferError('请填写 2 至 200 字的移交原因，以便写入租户授权审计。')
      return
    }
    setTransferError(null)
    transferMutation.mutate({
      item: transferTarget,
      targetOwnerId: trimmedTargetId,
      reasonText: trimmedReason,
    })
  }

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open && !transferMutation.isPending) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog
          data-testid="standalone-governance-modal"
          className="flex max-h-[min(88dvh,860px)] w-full max-w-[920px] flex-col overflow-hidden rounded-lg"
        >
          <Modal.Header className="shrink-0">
            <div className="flex items-center gap-2">
              <ShieldCheck className="size-5 shrink-0 text-accent" aria-hidden="true" />
              <Modal.Heading>独立私有资产治理与受控移交</Modal.Heading>
            </div>
            <p className="mt-1 text-xs text-muted">
              仅租户管理员可查看独立私有资产的元数据清单并执行所有权交接，不展示任何私有字段、报告正文或业务明细。
            </p>
          </Modal.Header>

          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto overscroll-contain text-sm">
            {feedback && (
              <Alert status="success" role="status" data-testid="governance-feedback-alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Description>{feedback}</Alert.Description>
                </Alert.Content>
              </Alert>
            )}

            {/* 顶部切换栏与检索筛选 */}
            <div className="flex flex-wrap items-center justify-between gap-2">
              {canManageDatasets && canManageCanvases ? (
                <Tabs
                  aria-label="独立资产治理分类"
                  selectedKey={effectiveTab}
                  onSelectionChange={(key) => {
                    setActiveTab(String(key) as GovernanceTab)
                    setTypeFilter('all')
                    setTransferTarget(null)
                    setTransferError(null)
                  }}
                >
                  <Tabs.ListContainer>
                    <Tabs.List aria-label="治理资产域" className="w-fit">
                      <Tabs.Tab id="datasets" className="text-xs whitespace-nowrap">
                        独立数据集
                        <Tabs.Indicator />
                      </Tabs.Tab>
                      <Tabs.Tab id="assets" className="text-xs whitespace-nowrap">
                        画布 / 仪表盘 / 报告
                        <Tabs.Indicator />
                      </Tabs.Tab>
                    </Tabs.List>
                  </Tabs.ListContainer>
                </Tabs>
              ) : (
                <Chip size="sm" variant="soft" color="accent">
                  {effectiveTab === 'datasets' ? '独立数据集治理清单' : '独立画布 / 仪表盘 / 报告治理清单'}
                </Chip>
              )}

              <div className="flex w-full flex-wrap items-center gap-2 sm:w-auto">
                <div className="w-full sm:w-40">
                  <ProSelect
                    size="sm"
                    aria-label="按资产类型筛选"
                    value={typeFilter}
                    options={effectiveTab === 'datasets' ? DATASET_TYPE_FILTER_OPTIONS : ASSET_TYPE_FILTER_OPTIONS}
                    onChange={setTypeFilter}
                  />
                </div>
                <InputGroup className="h-8 w-full sm:w-52">
                  <InputGroup.Prefix className="border-e-0 pe-1 text-muted">
                    <Search size={14} aria-hidden />
                  </InputGroup.Prefix>
                  <InputGroup.Input
                    aria-label="按资产名称检索"
                    placeholder="按名称搜索…"
                    className="min-w-0 flex-1 text-xs"
                    value={searchInput}
                    onCompositionStart={() => {
                      composingRef.current = true
                    }}
                    onCompositionEnd={(e) => {
                      composingRef.current = false
                      setSearchInput(e.currentTarget.value)
                      setKeyword(e.currentTarget.value)
                    }}
                    onChange={(e) => {
                      setSearchInput(e.target.value)
                      if (!composingRef.current) {
                        setKeyword(e.target.value)
                      }
                    }}
                  />
                  {searchInput && (
                    <InputGroup.Suffix className="border-s-0 ps-0">
                      <Button
                        isIconOnly
                        size="sm"
                        variant="ghost"
                        className="size-6 min-w-6"
                        aria-label="清空名称搜索"
                        onPress={() => {
                          setSearchInput('')
                          setKeyword('')
                        }}
                      >
                        <X size={12} aria-hidden />
                      </Button>
                    </InputGroup.Suffix>
                  )}
                </InputGroup>
                <Button
                  size="sm"
                  variant="ghost"
                  isDisabled={activeQuery.isFetching}
                  onPress={() => {
                    void activeQuery.refetch()
                  }}
                >
                  <RefreshCw
                    size={14}
                    className={activeQuery.isFetching ? 'animate-spin motion-reduce:animate-none' : ''}
                    aria-hidden
                  />
                  刷新
                </Button>
              </div>
            </div>

            {/* 受控移交确认表单区 */}
            {transferTarget && (
              <section
                aria-label="受控移交所有权"
                data-testid="governance-transfer-panel"
                className="grid gap-3 rounded-lg border border-accent/50 bg-surface-secondary/50 p-4"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <ArrowRightLeft size={16} className="text-accent" aria-hidden />
                    <h3 className="text-sm font-semibold break-words text-foreground">
                      移交所有权：{transferTarget.name}
                    </h3>
                    <Chip size="sm" variant="soft">
                      {ASSET_TYPE_LABELS[transferTarget.asset_type]}
                    </Chip>
                    <Chip size="sm" variant="soft" className="tabular-nums">
                      版本 v{formatNumber(transferTarget.version)}
                    </Chip>
                  </div>
                  <Button
                    size="sm"
                    variant="ghost"
                    isDisabled={transferMutation.isPending}
                    onPress={() => {
                      setTransferTarget(null)
                      setTransferError(null)
                    }}
                  >
                    取消移交
                  </Button>
                </div>

                {/* 显式权限留存风险提示（BL-056 / ADR 0027 必显告知） */}
                <Alert status="warning" data-testid="governance-transfer-policy-notice">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>移交须知：既有访问权限不会自动撤销</Alert.Title>
                    <Alert.Description className="text-xs">
                      {isDatasetAssetType(transferTarget.asset_type)
                        ? '移交将完整保留该数据集既有的五级授权策略（含原创建者默认策略与协作者授权），旧有访问权限不会自动撤销，请提醒新所有者及时复核并按需清理；移交完成后新所有者将立即获得该数据集的策略维护与删除权限。'
                        : '移交将完整保留该资产既有的内部分享配置，旧有访问权限不会自动撤销，需由新所有者另行复核；移交不会隐式转授底层数据集访问权。若独立画布存在尚未发布的在线协同改动，系统将拦截移交以防草稿丢失。'}
                    </Alert.Description>
                  </Alert.Content>
                </Alert>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  {canReadEmployees ? (
                    <>
                      <TextField className="flex flex-col gap-1">
                        <Label className="text-xs">检索目标在职员工</Label>
                        <Input
                          aria-label="检索目标在职员工"
                          placeholder="输入姓名或工号过滤候选人…"
                          value={employeeKeyword}
                          onChange={(e) => {
                            setEmployeeKeyword(e.target.value)
                          }}
                        />
                      </TextField>
                      <ProSelect
                        label="新所有者（在职员工）"
                        placeholder={employeesQuery.isFetching ? '正在加载在职员工…' : '请选择接收人'}
                        value={targetEmployeeId}
                        options={employeeOptions}
                        onChange={setTargetEmployeeId}
                        data-testid="governance-target-employee-select"
                      />
                    </>
                  ) : (
                    <TextField className="flex flex-col gap-1 sm:col-span-2">
                      <Label className="text-xs">新所有者员工编号（UUID）</Label>
                      <Input
                        aria-label="新所有者员工编号"
                        placeholder="请输入目标在职员工 UUID…"
                        value={targetEmployeeId}
                        onChange={(e) => {
                          setTargetEmployeeId(e.target.value)
                        }}
                      />
                      <Description className="text-xs text-muted">
                        当前账号未获授员工名录读权，请直接填写目标在职员工的 UUID。
                      </Description>
                    </TextField>
                  )}

                  <TextField className="flex flex-col gap-1 sm:col-span-2">
                    <Label className="text-xs">移交原因（必填，记入租户授权审计，2–200 字）</Label>
                    <TextArea
                      aria-label="移交原因"
                      placeholder="例如：原负责人岗位调整/离职交接，由接任分析师继续维护"
                      rows={2}
                      maxLength={200}
                      value={reason}
                      onChange={(e) => {
                        setReason(e.target.value)
                      }}
                      data-testid="governance-transfer-reason-input"
                    />
                  </TextField>
                </div>

                {transferError && (
                  <Alert status="danger" role="alert" data-testid="governance-transfer-error">
                    <Alert.Indicator />
                    <Alert.Content>
                      <Alert.Description>{transferError}</Alert.Description>
                    </Alert.Content>
                  </Alert>
                )}

                <div className="flex flex-wrap items-center justify-end gap-2">
                  <Button
                    size="sm"
                    variant="ghost"
                    isDisabled={transferMutation.isPending}
                    onPress={() => {
                      setTransferTarget(null)
                      setTransferError(null)
                    }}
                  >
                    取消
                  </Button>
                  <Button
                    size="sm"
                    variant="primary"
                    isDisabled={transferMutation.isPending}
                    isPending={transferMutation.isPending}
                    onPress={handleSubmitTransfer}
                    data-testid="governance-confirm-transfer-btn"
                  >
                    <ArrowRightLeft size={14} aria-hidden />
                    {transferMutation.isPending ? '移交中…' : '确认受控移交'}
                  </Button>
                </div>
              </section>
            )}

            {/* 治理元数据列表 */}
            <div className="flex items-center justify-between text-xs text-muted">
              <span>共 {formatNumber(total)} 项独立私有资产（仅展示安全元数据）</span>
            </div>

            {activeQuery.isLoading ? (
              <div className="flex items-center justify-center gap-2 rounded-lg border border-separator bg-surface-secondary py-8 text-xs text-muted">
                <Spinner size="sm" />
                <span>正在加载治理清单…</span>
              </div>
            ) : activeQuery.isError ? (
              <Alert status="danger" role="alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Description>
                    无法加载独立资产治理清单，请检查租户管理员身份及管理权限后重试。
                  </Alert.Description>
                </Alert.Content>
              </Alert>
            ) : items.length === 0 ? (
              <div className="flex flex-col items-center gap-2 rounded-lg border border-separator bg-surface-secondary px-4 py-8 text-center text-xs text-muted">
                <p>{hasFilters ? '当前筛选条件下暂无匹配的独立私有资产。' : '当前租户暂无独立私有资产记录。'}</p>
                {hasFilters && (
                  <Button
                    size="sm"
                    variant="outline"
                    onPress={() => {
                      setTypeFilter('all')
                      setSearchInput('')
                      setKeyword('')
                    }}
                  >
                    重置筛选
                  </Button>
                )}
              </div>
            ) : (
              <div className="overflow-x-auto rounded-lg border border-separator">
                <table className="w-full border-collapse text-start text-xs" aria-label="独立私有资产治理清单">
                  <thead>
                    <tr className="border-b border-separator bg-surface-secondary text-muted">
                      <th scope="col" className="px-3 py-2 text-start font-medium">
                        资产名称
                      </th>
                      <th scope="col" className="px-3 py-2 text-start font-medium">
                        类型
                      </th>
                      <th scope="col" className="px-3 py-2 text-start font-medium">
                        当前所有者
                      </th>
                      <th scope="col" className="px-3 py-2 text-start font-medium">
                        版本
                      </th>
                      <th scope="col" className="px-3 py-2 text-start font-medium">
                        {effectiveTab === 'datasets' ? '策略条数' : '分享条数'}
                      </th>
                      <th scope="col" className="px-3 py-2 text-start font-medium">
                        最近更新
                      </th>
                      <th scope="col" className="px-3 py-2 text-end font-medium">
                        治理操作
                      </th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-separator bg-surface">
                    {items.map((item) => {
                      const isSelected = transferTarget?.asset_id === item.asset_id
                      return (
                        <tr
                          key={`${item.asset_type}:${item.asset_id}`}
                          className={isSelected ? 'bg-accent-soft/30' : 'hover:bg-surface-secondary/50'}
                        >
                          <td
                            className="max-w-[220px] truncate px-3 py-2 font-medium text-foreground"
                            title={item.name}
                          >
                            {item.name}
                          </td>
                          <td className="px-3 py-2 whitespace-nowrap">
                            <Chip size="sm" variant="soft">
                              {ASSET_TYPE_LABELS[item.asset_type]}
                            </Chip>
                          </td>
                          <td className="px-3 py-2 whitespace-nowrap">
                            <div className="flex items-center gap-1.5">
                              <span className="text-foreground">{item.owner_display_name ?? '原所有者缺失'}</span>
                              <Chip size="sm" variant="soft" color={item.owner_active ? 'success' : 'warning'}>
                                {item.owner_active ? '在职' : '停用/离职'}
                              </Chip>
                            </div>
                          </td>
                          <td className="px-3 py-2 whitespace-nowrap text-muted tabular-nums">
                            v{formatNumber(item.version)}
                          </td>
                          <td className="px-3 py-2 whitespace-nowrap text-muted tabular-nums">
                            {formatNumber(item.share_or_policy_count)}
                          </td>
                          <td className="px-3 py-2 whitespace-nowrap text-muted tabular-nums">
                            {item.updated_at ? formatDateTime(item.updated_at) : EMPTY_DISPLAY}
                          </td>
                          <td className="px-3 py-2 text-end whitespace-nowrap">
                            <Button
                              size="sm"
                              variant={isSelected ? 'secondary' : 'ghost'}
                              onPress={() => {
                                handleOpenTransfer(item)
                              }}
                              data-testid={`governance-transfer-btn-${item.asset_id}`}
                            >
                              <ArrowRightLeft size={13} aria-hidden />
                              受控移交
                            </Button>
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button variant="ghost" isDisabled={transferMutation.isPending} onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
