import { Alert, AlertDialog, Button, Card, CloseButton, Tabs } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { useRouter } from '@tanstack/react-router'
import { ArrowLeft, Lock, Pencil, RefreshCw } from 'lucide-react'
import { useCallback, useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  ApprovalAction,
  AssessmentSchemeStatus,
  DataSourceStatus,
  type AssessmentFormulaVersionItem,
} from '@/api/generated/model'
import { hasPermission } from '@/components/common/Can'
import { ProChip, ProStatusDot } from '@/components/common/ProChip'
import { useTenantApprovalsListQuery } from '@/features/approvals/hooks'
import { AssessmentCollaboratorsSection } from '@/features/assessments/components/AssessmentCollaboratorsSection'
import { AssessmentFetchConfigSection } from '@/features/assessments/components/AssessmentFetchConfigSection'
import { AssessmentFormulaRevisionModal } from '@/features/assessments/components/AssessmentFormulaRevisionModal'
import { AssessmentFormulaVersionCreateModal } from '@/features/assessments/components/AssessmentFormulaVersionCreateModal'
import { AssessmentSchemeFormModal } from '@/features/assessments/components/AssessmentSchemeFormModal'
import { AssessmentSchemeOverviewSection } from '@/features/assessments/components/AssessmentSchemeOverviewSection'
import {
  ASSESSMENT_DEFAULT_PAGE,
  ASSESSMENT_DEFAULT_PAGE_SIZE,
  ASSESSMENT_DETAIL_TABS,
  ASSESSMENT_PERMISSIONS,
  ASSESSMENT_SCHEME_STATUS_META,
  type AssessmentDetailTab,
} from '@/features/assessments/constants'
import {
  getGetAssessmentSchemeFetchConfigQueryKey,
  getGetAssessmentSchemeQueryKey,
  getListAssessmentFormulaVersionsQueryKey,
  getListAssessmentSchemeCollaboratorsQueryKey,
  getListAssessmentSchemesQueryKey,
  useAssessmentDataSourceOptionsQuery,
  useAssessmentFormulaVersionsQuery,
  useAssessmentSchemeDetailQuery,
  useUpdateAssessmentScheme,
} from '@/features/assessments/hooks'
import {
  resolveAssessmentActionError,
  resolveAssessmentPageLoadError,
} from '@/features/assessments/utils/assessment-helpers'
import { buildDataSourceCatalog, buildDepartmentCatalog } from '@/features/assessments/utils/catalog-options'
import { useDepartmentTreeQuery } from '@/features/org/hooks'
import { formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AssessmentSchemeDetailPageProps {
  schemeId: string
  activeTab?: AssessmentDetailTab
  sessionManager?: SessionManager
  onTabChange?: (tab: AssessmentDetailTab) => void
}

export function AssessmentSchemeDetailPage({
  schemeId,
  activeTab,
  sessionManager = defaultSessionManager,
  onTabChange,
}: AssessmentSchemeDetailPageProps) {
  const router = useRouter()
  const queryClient = useQueryClient()
  const session = useStore(sessionManager.store, (state) => state.session)
  const permissions = session?.permissions
  const canManage = hasPermission(permissions, ASSESSMENT_PERMISSIONS.schemeManage)
  const canFormulaEdit = hasPermission(permissions, ASSESSMENT_PERMISSIONS.formulaEdit)
  const canReadDepartments = hasPermission(permissions, ASSESSMENT_PERMISSIONS.departmentRead)
  const canReadEmployees = hasPermission(permissions, ASSESSMENT_PERMISSIONS.employeeRead)
  const canReadDataSources = hasPermission(permissions, ASSESSMENT_PERMISSIONS.dataSourceRead)
  const canReadApprovals = hasPermission(permissions, ASSESSMENT_PERMISSIONS.approvalRead)

  const [localTab, setLocalTab] = useState<AssessmentDetailTab>(activeTab ?? ASSESSMENT_DETAIL_TABS.overview)
  const [editModalOpen, setEditModalOpen] = useState(false)
  const [createVersionModalOpen, setCreateVersionModalOpen] = useState(false)
  const [revisionSourceVersion, setRevisionSourceVersion] = useState<AssessmentFormulaVersionItem | null>(null)
  const [pendingNextStatus, setPendingNextStatus] = useState<AssessmentSchemeStatus | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const currentTab: AssessmentDetailTab = activeTab ?? localTab

  const detailQuery = useAssessmentSchemeDetailQuery(schemeId, sessionManager)
  const scheme = detailQuery.data?.status === 200 ? detailQuery.data.data : null

  const versionsQuery = useAssessmentFormulaVersionsQuery(schemeId, undefined, sessionManager, {
    enabled: scheme !== null,
  })
  const tenantApprovalsQuery = useTenantApprovalsListQuery({ page: 1, page_size: 100 }, sessionManager, {
    enabled: scheme !== null && canReadApprovals,
  })
  const formulaApprovals = useMemo(() => {
    if (tenantApprovalsQuery.data?.status !== 200) {
      return []
    }
    return tenantApprovalsQuery.data.data.items.filter(
      (item) => item.action === ApprovalAction.publish_assessment_formula,
    )
  }, [tenantApprovalsQuery.data])
  const departmentTreeQuery = useDepartmentTreeQuery(sessionManager, { enabled: canReadDepartments })
  const dataSourcesQuery = useAssessmentDataSourceOptionsQuery(
    { status: DataSourceStatus.enabled, page: 1, page_size: 100 },
    sessionManager,
    { enabled: canReadDataSources },
  )
  const updateSchemeMutation = useUpdateAssessmentScheme()

  const departmentRoot = departmentTreeQuery.data?.status === 200 ? departmentTreeQuery.data.data.root : null
  const departmentCatalog = useMemo(
    () => buildDepartmentCatalog(departmentRoot, session?.employee?.primary_department ?? null),
    [departmentRoot, session?.employee?.primary_department],
  )

  const dataSourceItems = useMemo(
    () => (dataSourcesQuery.data?.status === 200 ? dataSourcesQuery.data.data.items : []),
    [dataSourcesQuery.data],
  )
  const dataSourceCatalog = useMemo(() => buildDataSourceCatalog(dataSourceItems), [dataSourceItems])

  const versions = versionsQuery.data?.status === 200 ? versionsQuery.data.data.items : []
  const versionsErrorMessage = useMemo(() => {
    if (!versionsQuery.isError) {
      return null
    }
    const resolved = resolveAssessmentActionError(versionsQuery.error)
    return resolved?.message ?? '加载公式版本概览失败，请重试'
  }, [versionsQuery.error, versionsQuery.isError])

  const refreshAll = useCallback(async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: getGetAssessmentSchemeQueryKey(schemeId) }),
      queryClient.invalidateQueries({ queryKey: getGetAssessmentSchemeFetchConfigQueryKey(schemeId) }),
      queryClient.invalidateQueries({ queryKey: getListAssessmentFormulaVersionsQueryKey(schemeId) }),
      queryClient.invalidateQueries({ queryKey: getListAssessmentSchemeCollaboratorsQueryKey(schemeId) }),
      queryClient.invalidateQueries({ queryKey: getListAssessmentSchemesQueryKey() }),
    ])
  }, [queryClient, schemeId])

  const handleBackToList = () => {
    void router.navigate({
      to: '/assessment/schemes',
      search: {
        page: ASSESSMENT_DEFAULT_PAGE,
        page_size: ASSESSMENT_DEFAULT_PAGE_SIZE,
      },
    })
  }

  const handleSelectTab = (key: string) => {
    const nextTab: AssessmentDetailTab =
      key === ASSESSMENT_DETAIL_TABS.fetchConfig
        ? ASSESSMENT_DETAIL_TABS.fetchConfig
        : key === ASSESSMENT_DETAIL_TABS.collaborators
          ? ASSESSMENT_DETAIL_TABS.collaborators
          : ASSESSMENT_DETAIL_TABS.overview
    setLocalTab(nextTab)
    onTabChange?.(nextTab)
  }

  const handleConfirmStatusToggle = async () => {
    if (!scheme || !pendingNextStatus) {
      return
    }
    setFeedback(null)
    const targetStatus = pendingNextStatus
    try {
      const res = await updateSchemeMutation.mutateAsync({
        schemeId: scheme.id,
        data: {
          expected_version: scheme.version,
          status: targetStatus,
        },
      })
      if (res.status === 200) {
        setPendingNextStatus(null)
        setFeedback({
          status: 'success',
          message:
            targetStatus === AssessmentSchemeStatus.archived
              ? `已归档考核方案「${scheme.name}」`
              : `已恢复启用考核方案「${scheme.name}」`,
        })
        await refreshAll()
      }
    } catch (error) {
      setPendingNextStatus(null)
      const resolved = resolveAssessmentActionError(error, {
        expectedVersion: scheme.version,
        context: 'scheme',
      })
      if (resolved) {
        setFeedback({ status: 'danger', message: resolved.message })
        if (resolved.shouldRefresh) {
          await refreshAll()
        }
      }
    }
  }

  if (detailQuery.isPending) {
    return (
      <Card className="rounded-lg border border-separator bg-surface p-8">
        <div className="flex flex-col items-center justify-center gap-2 text-center text-sm text-muted" role="status">
          正在加载考核方案详情…
        </div>
      </Card>
    )
  }

  if (detailQuery.isError || !scheme) {
    const loadError = resolveAssessmentPageLoadError(detailQuery.error)
    return (
      <Card role="region" aria-label={loadError.title} className="rounded-lg border border-separator bg-surface p-10">
        <div className="mx-auto flex max-w-md flex-col items-center gap-3 text-center">
          <span
            aria-hidden="true"
            className="flex size-11 items-center justify-center rounded-md border border-separator bg-surface-secondary text-muted"
          >
            <Lock className="size-5" />
          </span>
          <h1 className="text-base font-semibold text-foreground">{loadError.title}</h1>
          <p className="text-sm leading-relaxed text-muted">{loadError.description}</p>
          <div className="mt-1 flex flex-wrap items-center justify-center gap-2">
            <Button type="button" size="sm" variant="primary" onPress={handleBackToList}>
              返回方案列表
            </Button>
            {loadError.kind === 'generic' ? (
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  void detailQuery.refetch()
                }}
              >
                重新加载
              </Button>
            ) : null}
          </div>
        </div>
      </Card>
    )
  }

  const statusMeta = ASSESSMENT_SCHEME_STATUS_META[scheme.status]
  const canEditScheme = canManage && scheme.can_edit
  const canCreateFormulaVersion = canFormulaEdit && scheme.can_edit && scheme.status === AssessmentSchemeStatus.active

  const handleOpenVersionWorkbench = (versionId: string) => {
    void router.navigate({
      to: '/assessment/schemes/$schemeId/versions/$versionId',
      params: { schemeId: scheme.id, versionId },
    })
  }

  return (
    <div className="flex flex-col gap-3">
      <Card className="rounded-lg border border-separator bg-surface p-4">
        <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
          <div className="flex min-w-0 flex-col gap-2">
            <div className="flex items-center gap-2">
              <Button type="button" size="sm" variant="ghost" className="px-2 text-muted" onPress={handleBackToList}>
                <ArrowLeft className="size-3.5" aria-hidden="true" />
                返回方案列表
              </Button>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="text-base font-semibold break-words text-foreground">{scheme.name}</h1>
              <ProStatusDot tone={statusMeta.tone} label={statusMeta.label} />
              <ProChip tone="default" className="font-mono">
                {scheme.code}
              </ProChip>
              <ProChip tone="default" className="font-mono tabular-nums">
                v{formatNumber(scheme.version)}
              </ProChip>
            </div>
          </div>

          <div className="flex shrink-0 flex-wrap items-center gap-2">
            <Button
              type="button"
              size="sm"
              variant="outline"
              isPending={detailQuery.isFetching}
              onPress={() => {
                void refreshAll()
              }}
            >
              <RefreshCw className="size-3.5" aria-hidden="true" />
              刷新
            </Button>
            {canEditScheme ? (
              <>
                <Button
                  type="button"
                  size="sm"
                  variant="primary"
                  onPress={() => {
                    setFeedback(null)
                    setEditModalOpen(true)
                  }}
                >
                  <Pencil className="size-3.5" aria-hidden="true" />
                  编辑方案
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  className={scheme.status === AssessmentSchemeStatus.active ? 'text-danger' : ''}
                  onPress={() => {
                    setFeedback(null)
                    setPendingNextStatus(
                      scheme.status === AssessmentSchemeStatus.active
                        ? AssessmentSchemeStatus.archived
                        : AssessmentSchemeStatus.active,
                    )
                  }}
                >
                  {scheme.status === AssessmentSchemeStatus.active ? '归档方案' : '恢复启用'}
                </Button>
              </>
            ) : null}
          </div>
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
              aria-label="关闭方案详情提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <Tabs
        variant="secondary"
        selectedKey={currentTab}
        onSelectionChange={(key) => {
          handleSelectTab(String(key))
        }}
        className="w-full min-w-0"
      >
        <div className="min-w-0 rounded-lg border border-separator bg-surface px-4 pt-1">
          <Tabs.ListContainer>
            <Tabs.List aria-label="考核方案工作台页签">
              <Tabs.Tab id={ASSESSMENT_DETAIL_TABS.overview}>
                概览与公式版本
                <Tabs.Indicator />
              </Tabs.Tab>
              <Tabs.Tab id={ASSESSMENT_DETAIL_TABS.fetchConfig}>
                取数配置
                <Tabs.Indicator />
              </Tabs.Tab>
              <Tabs.Tab id={ASSESSMENT_DETAIL_TABS.collaborators}>
                协作者管理
                <Tabs.Indicator />
              </Tabs.Tab>
            </Tabs.List>
          </Tabs.ListContainer>
        </div>

        <Tabs.Panel id={ASSESSMENT_DETAIL_TABS.overview} className="min-w-0 pt-3">
          <AssessmentSchemeOverviewSection
            scheme={scheme}
            departmentName={departmentCatalog.nameById.get(scheme.department_id)}
            departmentPath={departmentCatalog.pathById.get(scheme.department_id)}
            defaultDataSource={
              scheme.default_data_source_id ? dataSourceCatalog.itemById.get(scheme.default_data_source_id) : undefined
            }
            versions={versions}
            approvals={formulaApprovals}
            isLoadingVersions={versionsQuery.isPending}
            isFetchingVersions={versionsQuery.isFetching}
            versionsErrorMessage={versionsErrorMessage}
            canCreateFormulaVersion={canCreateFormulaVersion}
            onRefreshVersions={() => {
              void versionsQuery.refetch()
            }}
            onCreateFormulaVersion={() => {
              setFeedback(null)
              setCreateVersionModalOpen(true)
            }}
            onOpenVersionWorkbench={handleOpenVersionWorkbench}
            onCreateFormulaRevision={(source) => {
              setFeedback(null)
              setRevisionSourceVersion(source)
            }}
          />
        </Tabs.Panel>

        <Tabs.Panel id={ASSESSMENT_DETAIL_TABS.fetchConfig} className="pt-3">
          <AssessmentFetchConfigSection
            scheme={scheme}
            canManageScheme={canManage}
            canReadDataSources={canReadDataSources}
            dataSourceOptions={dataSourceCatalog.options}
            sessionManager={sessionManager}
            onSchemeUpdated={() => {
              void refreshAll()
            }}
          />
        </Tabs.Panel>

        <Tabs.Panel id={ASSESSMENT_DETAIL_TABS.collaborators} className="pt-3">
          <AssessmentCollaboratorsSection
            schemeId={scheme.id}
            canManageCollaborators={canEditScheme}
            canReadDepartments={canReadDepartments}
            canReadEmployees={canReadEmployees}
            departmentRoot={departmentRoot}
            sessionManager={sessionManager}
          />
        </Tabs.Panel>
      </Tabs>

      <AssessmentSchemeFormModal
        isOpen={editModalOpen}
        mode="edit"
        target={scheme}
        departmentOptions={departmentCatalog.options}
        dataSourceOptions={dataSourceCatalog.options}
        canReadDepartments={canReadDepartments}
        canReadDataSources={canReadDataSources}
        onClose={() => {
          setEditModalOpen(false)
        }}
        onSaved={(saved) => {
          setEditModalOpen(false)
          setFeedback({ status: 'success', message: `已保存考核方案「${saved.name}」配置` })
          void refreshAll()
        }}
        onVersionConflict={() => {
          void refreshAll()
        }}
      />

      <AssessmentFormulaRevisionModal
        isOpen={revisionSourceVersion !== null}
        schemeId={scheme.id}
        schemeName={scheme.name}
        sourceVersion={revisionSourceVersion}
        onClose={() => {
          setRevisionSourceVersion(null)
        }}
        onCreated={(created) => {
          setRevisionSourceVersion(null)
          void refreshAll()
          handleOpenVersionWorkbench(created.id)
        }}
      />

      <AssessmentFormulaVersionCreateModal
        isOpen={createVersionModalOpen}
        schemeId={scheme.id}
        schemeName={scheme.name}
        defaultDataSourceId={scheme.default_data_source_id}
        dataSourceOptions={dataSourceCatalog.options}
        canReadDataSources={canReadDataSources}
        onClose={() => {
          setCreateVersionModalOpen(false)
        }}
        onCreated={(created) => {
          setCreateVersionModalOpen(false)
          void refreshAll()
          handleOpenVersionWorkbench(created.id)
        }}
      />

      <AlertDialog.Backdrop
        isOpen={pendingNextStatus !== null}
        onOpenChange={(open) => {
          if (!open && !updateSchemeMutation.isPending) {
            setPendingNextStatus(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px] rounded-lg">
            {pendingNextStatus ? (
              <>
                <AlertDialog.Header>
                  <AlertDialog.Icon
                    status={pendingNextStatus === AssessmentSchemeStatus.archived ? 'danger' : 'accent'}
                  />
                  <AlertDialog.Heading>
                    {pendingNextStatus === AssessmentSchemeStatus.archived
                      ? `归档考核方案「${scheme.name}」？`
                      : `恢复启用考核方案「${scheme.name}」？`}
                  </AlertDialog.Heading>
                </AlertDialog.Header>
                <AlertDialog.Body>
                  <p className="text-sm text-muted">
                    {pendingNextStatus === AssessmentSchemeStatus.archived
                      ? '归档后，该考核方案仍可查看历史公式版本与结果记录，可随时恢复启用。'
                      : '恢复启用后，该考核方案将重新进入生效中状态，可继续维护公式版本与月度考核。'}
                  </p>
                </AlertDialog.Body>
                <AlertDialog.Footer>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    isDisabled={updateSchemeMutation.isPending}
                    onPress={() => {
                      setPendingNextStatus(null)
                    }}
                  >
                    取消
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant={pendingNextStatus === AssessmentSchemeStatus.archived ? 'danger' : 'primary'}
                    isPending={updateSchemeMutation.isPending}
                    onPress={() => {
                      void handleConfirmStatusToggle()
                    }}
                  >
                    {pendingNextStatus === AssessmentSchemeStatus.archived ? '确认归档' : '确认恢复'}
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
