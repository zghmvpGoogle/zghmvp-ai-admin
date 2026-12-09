import { Alert, Button, Card, CloseButton, Label, Meter, Tabs } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { useRouter } from '@tanstack/react-router'
import { ArrowLeft, CheckCircle2, FilePlus2, Lock, RefreshCw, ShieldAlert } from 'lucide-react'
import { useCallback, useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  AssessmentFormulaVersionStatus,
  AssessmentSchemeStatus,
  DataSourceStatus,
  type FormulaDefinition,
  type TaskItem,
} from '@/api/generated/model'
import { hasPermission } from '@/components/common/Can'
import { ProChip, ProStatusDot } from '@/components/common/ProChip'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { AssessmentDocumentExtractPanel } from '@/features/assessments/components/AssessmentDocumentExtractPanel'
import { AssessmentFormulaDiffPanel } from '@/features/assessments/components/AssessmentFormulaDiffPanel'
import { AssessmentFormulaVersionCreateModal } from '@/features/assessments/components/AssessmentFormulaVersionCreateModal'
import { AssessmentMetricWorkbenchPanel } from '@/features/assessments/components/AssessmentMetricWorkbenchPanel'
import {
  ASSESSMENT_PERMISSIONS,
  FORMULA_EXTRACT_TASK_KIND,
  FORMULA_VERSION_STATUS_META,
  FORMULA_WORKBENCH_TABS,
  type FormulaWorkbenchTab,
} from '@/features/assessments/constants'
import {
  getDiffAssessmentFormulaVersionQueryKey,
  getGetAssessmentFormulaVersionQueryKey,
  getListAssessmentFormulaVersionsQueryKey,
  resolveExtractionPollInterval,
  useAssessmentDataSourceOptionsQuery,
  useAssessmentFormulaDiffQuery,
  useAssessmentFormulaExtractionSync,
  useAssessmentFormulaVersionDetailQuery,
  useAssessmentFormulaVersionsQuery,
  useAssessmentSchemeDetailQuery,
  useConfirmAssessmentFormulaMetrics,
  useTriggerAssessmentFormulaExtraction,
  useUpdateAssessmentFormulaDraft,
} from '@/features/assessments/hooks'
import {
  resolveAssessmentActionError,
  resolveAssessmentPageLoadError,
} from '@/features/assessments/utils/assessment-helpers'
import { buildDataSourceCatalog } from '@/features/assessments/utils/catalog-options'
import { getConfirmationProgress, isFormulaVersionMutable } from '@/features/assessments/utils/formula-helpers'
import { useMyTasksQuery } from '@/features/tasks/hooks'
import { formatNumber, formatPercent } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AssessmentFormulaWorkbenchPageProps {
  schemeId: string
  versionId: string
  activeTab?: FormulaWorkbenchTab
  sessionManager?: SessionManager
  onTabChange?: (tab: FormulaWorkbenchTab) => void
}

function findMatchingExtractTask(
  tasks: readonly TaskItem[],
  activeTaskId: string | null,
  versionId: string,
): TaskItem | null {
  if (activeTaskId) {
    const byId = tasks.find((item) => item.task_id === activeTaskId)
    if (byId) {
      return byId
    }
  }
  return tasks.find((item) => item.kind === FORMULA_EXTRACT_TASK_KIND && item.subject_id === versionId) ?? null
}

export function AssessmentFormulaWorkbenchPage({
  schemeId,
  versionId,
  activeTab,
  sessionManager = defaultSessionManager,
  onTabChange,
}: AssessmentFormulaWorkbenchPageProps) {
  const router = useRouter()
  const queryClient = useQueryClient()
  const session = useStore(sessionManager.store, (state) => state.session)
  const permissions = session?.permissions
  const canFormulaEdit = hasPermission(permissions, ASSESSMENT_PERMISSIONS.formulaEdit)
  const canReadDataSources = hasPermission(permissions, ASSESSMENT_PERMISSIONS.dataSourceRead)

  const [localTab, setLocalTab] = useState<FormulaWorkbenchTab>(activeTab ?? FORMULA_WORKBENCH_TABS.confirm)
  const [selectedMetricCode, setSelectedMetricCode] = useState<string>('')
  const [selectedBaselineId, setSelectedBaselineId] = useState<string>('')
  const [activeTaskId, setActiveTaskId] = useState<string | null>(null)
  const [createModalOpen, setCreateModalOpen] = useState(false)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'warning' | 'danger'; message: string } | null>(null)

  const currentTab: FormulaWorkbenchTab = activeTab ?? localTab

  const schemeQuery = useAssessmentSchemeDetailQuery(schemeId, sessionManager)
  const scheme = schemeQuery.data?.status === 200 ? schemeQuery.data.data : null

  const versionsQuery = useAssessmentFormulaVersionsQuery(schemeId, undefined, sessionManager, {
    enabled: scheme !== null,
  })
  const allVersions = useMemo(
    () => (versionsQuery.data?.status === 200 ? versionsQuery.data.data.items : []),
    [versionsQuery.data],
  )

  const versionQuery = useAssessmentFormulaVersionDetailQuery(schemeId, versionId, sessionManager, {
    enabled: scheme !== null,
  })
  const version = versionQuery.data?.status === 200 ? versionQuery.data.data : null
  const isExtracting = version?.status === AssessmentFormulaVersionStatus.extracting

  // 提取进行中启用任务中心与版本状态同步（SSE 实时推送 + 轮询兜底）
  useAssessmentFormulaVersionDetailQuery(schemeId, versionId, sessionManager, {
    enabled: scheme !== null && isExtracting,
    refetchInterval: resolveExtractionPollInterval(isExtracting),
  })

  useAssessmentFormulaExtractionSync({
    schemeId,
    versionId,
    activeTaskId,
    enabled: scheme !== null && (isExtracting || activeTaskId !== null),
    sessionManager,
  })

  const myTasksQuery = useMyTasksQuery({ page: 1, page_size: 20 }, sessionManager, {
    enabled: scheme !== null && (isExtracting || activeTaskId !== null || Boolean(version?.extraction_error)),
  })
  const myTasks = useMemo(
    () => (myTasksQuery.data?.status === 200 ? myTasksQuery.data.data.items : []),
    [myTasksQuery.data],
  )
  const matchingTask = useMemo(
    () => findMatchingExtractTask(myTasks, activeTaskId, versionId),
    [activeTaskId, myTasks, versionId],
  )

  const hasFormula = version?.formula_definition !== null && version?.formula_definition !== undefined
  const diffParams = selectedBaselineId ? { baseline_version_id: selectedBaselineId } : undefined
  const diffQuery = useAssessmentFormulaDiffQuery(schemeId, versionId, diffParams, sessionManager, {
    enabled: hasFormula,
  })
  const diffData = diffQuery.data?.status === 200 ? diffQuery.data.data : null
  const diffErrorMessage = useMemo(() => {
    if (!diffQuery.isError) {
      return null
    }
    const resolved = resolveAssessmentActionError(diffQuery.error, { context: 'formula' })
    return resolved?.message ?? '加载与上月已发布版本的差异对比失败，请重试'
  }, [diffQuery.error, diffQuery.isError])

  const dataSourcesQuery = useAssessmentDataSourceOptionsQuery(
    { status: DataSourceStatus.enabled, page: 1, page_size: 100 },
    sessionManager,
    { enabled: canReadDataSources },
  )
  const dataSourceCatalog = useMemo(
    () => buildDataSourceCatalog(dataSourcesQuery.data?.status === 200 ? dataSourcesQuery.data.data.items : []),
    [dataSourcesQuery.data],
  )

  const triggerExtractMutation = useTriggerAssessmentFormulaExtraction()
  const updateDraftMutation = useUpdateAssessmentFormulaDraft()
  const confirmMetricsMutation = useConfirmAssessmentFormulaMetrics()

  const refreshWorkbench = useCallback(async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: getGetAssessmentFormulaVersionQueryKey(schemeId, versionId) }),
      queryClient.invalidateQueries({ queryKey: getDiffAssessmentFormulaVersionQueryKey(schemeId, versionId) }),
      queryClient.invalidateQueries({ queryKey: getListAssessmentFormulaVersionsQueryKey(schemeId) }),
    ])
  }, [queryClient, schemeId, versionId])

  const versionSwitchOptions = useMemo<readonly ProSelectOption[]>(() => {
    return allVersions.map((item) => ({
      value: item.id,
      label: `${item.effective_month} v${formatNumber(item.version_no)} · ${FORMULA_VERSION_STATUS_META[item.status].label}`,
    }))
  }, [allVersions])

  const handleBackToScheme = () => {
    void router.navigate({
      to: '/assessment/schemes/$schemeId',
      params: { schemeId },
    })
  }

  const handleSelectTab = (tab: FormulaWorkbenchTab) => {
    setLocalTab(tab)
    onTabChange?.(tab)
  }

  const handleTriggerExtraction = async (options: { sourceFileId?: string | null }) => {
    if (!version) {
      return
    }
    setFeedback(null)
    try {
      const res = await triggerExtractMutation.mutateAsync({
        schemeId,
        versionId: version.id,
        data: {
          expected_row_version: version.row_version,
          ...(options.sourceFileId ? { source_file_id: options.sourceFileId } : {}),
        },
      })
      if (res.status === 202) {
        setActiveTaskId(res.data.task_business_op_id)
        setFeedback({
          status: 'success',
          message: '已提交 AI 公式提取任务，正在通过任务中心实时同步提取进度。',
        })
        await refreshWorkbench()
        void myTasksQuery.refetch()
      }
    } catch (error) {
      const resolved = resolveAssessmentActionError(error, {
        expectedVersion: version.row_version,
        context: 'formula',
      })
      if (resolved) {
        setFeedback({ status: 'danger', message: resolved.message })
        if (resolved.shouldRefresh) {
          await refreshWorkbench()
        }
      }
    }
  }

  const handleSaveMetricDraft = async (
    nextFormula: FormulaDefinition,
    meta: { metricName: string; wasConfirmed: boolean },
  ): Promise<boolean> => {
    if (!version) {
      return false
    }
    setFeedback(null)
    try {
      const res = await updateDraftMutation.mutateAsync({
        schemeId,
        versionId: version.id,
        data: {
          expected_row_version: version.row_version,
          formula_definition: nextFormula,
        },
      })
      if (res.status === 200) {
        setFeedback({
          status: meta.wasConfirmed ? 'warning' : 'success',
          message: meta.wasConfirmed
            ? `已保存指标「${meta.metricName}」的修改。该指标的确认已自动失效并重置试算状态，请核对后重新确认。`
            : `已保存指标「${meta.metricName}」的修改，请核对后点击「确认此指标」。`,
        })
        await refreshWorkbench()
        return true
      }
      return false
    } catch (error) {
      const resolved = resolveAssessmentActionError(error, {
        expectedVersion: version.row_version,
        context: 'formula',
      })
      if (resolved) {
        setFeedback({ status: 'danger', message: resolved.message })
        if (resolved.shouldRefresh) {
          await refreshWorkbench()
        }
      }
      return false
    }
  }

  const handleConfirmMetric = async (metricCode: string, metricName: string) => {
    if (!version) {
      return
    }
    setFeedback(null)
    try {
      const res = await confirmMetricsMutation.mutateAsync({
        schemeId,
        versionId: version.id,
        data: {
          expected_row_version: version.row_version,
          metric_codes: [metricCode],
        },
      })
      if (res.status === 200) {
        const confirmedAll = res.data.all_metrics_confirmed
        setFeedback({
          status: 'success',
          message: confirmedAll
            ? `已确认指标「${metricName}」。全部指标均已逐条确认完成，已满足标准答案试算前置条件。`
            : `已确认指标「${metricName}」，请继续核对剩余未确认指标。`,
        })
        await refreshWorkbench()
      }
    } catch (error) {
      const resolved = resolveAssessmentActionError(error, {
        expectedVersion: version.row_version,
        context: 'formula',
      })
      if (resolved) {
        setFeedback({ status: 'danger', message: resolved.message })
        if (resolved.shouldRefresh) {
          await refreshWorkbench()
        }
      }
    }
  }

  if (schemeQuery.isPending || (scheme !== null && versionQuery.isPending)) {
    return (
      <Card className="rounded-lg border border-separator bg-surface p-8">
        <div className="flex flex-col items-center justify-center gap-2 text-center text-sm text-muted" role="status">
          正在加载考核公式工作台…
        </div>
      </Card>
    )
  }

  const loadErrorRaw = schemeQuery.isError ? schemeQuery.error : versionQuery.isError ? versionQuery.error : null
  if (loadErrorRaw !== null || !scheme || !version) {
    const loadError = resolveAssessmentPageLoadError(loadErrorRaw)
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
            <Button type="button" size="sm" variant="primary" onPress={handleBackToScheme}>
              返回方案详情
            </Button>
            {loadError.kind === 'generic' ? (
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  void schemeQuery.refetch()
                  void versionQuery.refetch()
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

  const statusMeta = FORMULA_VERSION_STATUS_META[version.status]
  const canEditFormula = canFormulaEdit && scheme.can_edit && scheme.status === AssessmentSchemeStatus.active
  const canEditCurrentVersion = canEditFormula && isFormulaVersionMutable(version.status)
  const confirmation = getConfirmationProgress(version)
  const diffChangeTotal = diffData ? diffData.added_count + diffData.modified_count + diffData.removed_count : 0

  const effectiveSelectedMetricCode = version.formula_definition?.metrics.some((m) => m.code === selectedMetricCode)
    ? selectedMetricCode
    : (version.formula_definition?.metrics[0]?.code ?? '')

  return (
    <div className="flex flex-col gap-3">
      {/* 顶部工作台头栏 */}
      <Card className="rounded-lg border border-separator bg-surface p-4">
        <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
          <div className="flex min-w-0 flex-col gap-2">
            <div className="flex items-center gap-2">
              <Button type="button" size="sm" variant="ghost" className="px-2 text-muted" onPress={handleBackToScheme}>
                <ArrowLeft className="size-3.5" aria-hidden="true" />
                返回方案详情
              </Button>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="text-base font-semibold break-words text-foreground">{scheme.name} · 公式工作台</h1>
              <ProChip tone="accent" className="font-mono tabular-nums">
                {version.effective_month} v{formatNumber(version.version_no)}
              </ProChip>
              <ProStatusDot tone={statusMeta.tone} label={statusMeta.label} />
              <ProChip tone="default" className="font-mono tabular-nums">
                r{formatNumber(version.row_version)}
              </ProChip>
            </div>
          </div>

          <div className="flex shrink-0 flex-wrap items-center gap-2">
            {versionSwitchOptions.length > 1 ? (
              <div className="w-full sm:w-56">
                <ProSelect
                  aria-label="切换公式版本"
                  size="sm"
                  value={version.id}
                  options={versionSwitchOptions}
                  onChange={(nextId) => {
                    if (nextId && nextId !== version.id) {
                      setSelectedMetricCode('')
                      setSelectedBaselineId('')
                      setActiveTaskId(null)
                      setFeedback(null)
                      void router.navigate({
                        to: '/assessment/schemes/$schemeId/versions/$versionId',
                        params: { schemeId, versionId: nextId },
                      })
                    }
                  }}
                />
              </div>
            ) : null}

            <Button
              type="button"
              size="sm"
              variant="outline"
              isPending={versionQuery.isFetching}
              onPress={() => {
                void refreshWorkbench()
                if (isExtracting || activeTaskId !== null) {
                  void myTasksQuery.refetch()
                }
              }}
            >
              <RefreshCw className="size-3.5" aria-hidden="true" />
              刷新
            </Button>

            {canEditFormula ? (
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  setCreateModalOpen(true)
                }}
              >
                <FilePlus2 className="size-3.5" aria-hidden="true" />
                新建版本
              </Button>
            ) : null}
          </div>
        </div>
      </Card>

      {/* 只读 / 不可编辑状态说明 */}
      {!canEditCurrentVersion && !isExtracting ? (
        <Alert status="accent" data-testid="formula-readonly-notice">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>当前公式版本处于只读模式</Alert.Title>
            <Alert.Description className="text-xs">
              {version.status === AssessmentFormulaVersionStatus.published ||
              version.status === AssessmentFormulaVersionStatus.superseded
                ? '已发布或已被替代的公式版本已永久锁定，严禁原地修改，仅支持查阅与对比。'
                : version.status === AssessmentFormulaVersionStatus.pending_approval
                  ? '该版本正在双人高危审批中，审批结束前暂不可编辑或重新提取。'
                  : scheme.status === AssessmentSchemeStatus.archived
                    ? '所属考核方案已归档，如需编辑公式请先恢复启用该方案。'
                    : '当前账号缺少考核公式编辑权限，或仅具备该方案的只读协作权限。'}
            </Alert.Description>
          </Alert.Content>
        </Alert>
      ) : null}

      {/* 操作反馈条 */}
      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'} data-testid="formula-workbench-feedback">
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭工作台操作提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      {/* 文档上传与 AI 提取面板 */}
      <AssessmentDocumentExtractPanel
        version={version}
        canEdit={canEditCurrentVersion}
        isExtracting={isExtracting}
        isTriggering={triggerExtractMutation.isPending}
        matchingTask={matchingTask}
        onTriggerExtraction={handleTriggerExtraction}
        onRefreshStatus={() => {
          void refreshWorkbench()
          void myTasksQuery.refetch()
        }}
      />

      {/* 确认状态汇总与试算发布门禁条 */}
      {version.formula_definition ? (
        <Card className="rounded-lg border border-separator bg-surface p-4" data-testid="formula-confirmation-summary">
          <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
            <div className="flex min-w-0 flex-1 flex-col gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-sm font-semibold text-foreground">逐条确认进度与试算门禁</span>
                <ProChip tone={confirmation.allConfirmed ? 'success' : 'warning'} className="tabular-nums">
                  已确认 {formatNumber(confirmation.confirmedCount)} / {formatNumber(confirmation.totalCount)} 项指标
                </ProChip>
                {confirmation.allConfirmed ? (
                  <span className="inline-flex items-center gap-1 text-xs font-medium text-success-soft-foreground">
                    <CheckCircle2 className="size-3.5" aria-hidden="true" />
                    全部指标已确认，已满足试算前置条件
                  </span>
                ) : (
                  <span className="inline-flex items-center gap-1 text-xs font-medium text-warning-soft-foreground">
                    <ShieldAlert className="size-3.5" aria-hidden="true" />
                    剩余 {formatNumber(confirmation.unconfirmedMetrics.length)} 项待确认，未全部确认前不可进入试算发布
                  </span>
                )}
              </div>

              <Meter
                aria-label="逐条确认完成进度"
                color={confirmation.allConfirmed ? 'success' : 'warning'}
                size="sm"
                value={confirmation.percent}
                valueLabel={formatPercent(confirmation.percent / 100)}
                className="max-w-lg"
              >
                <div className="flex items-center justify-between text-xs">
                  <Label className="text-xs text-muted">人工确认完成率</Label>
                  <Meter.Output className="font-medium text-foreground tabular-nums" />
                </div>
                <Meter.Track className="rounded-xs">
                  <Meter.Fill className="rounded-xs" />
                </Meter.Track>
              </Meter>

              {confirmation.unconfirmedMetrics.length > 0 ? (
                <div className="flex flex-wrap items-center gap-1.5 text-xs">
                  <span className="text-muted">待确认指标：</span>
                  {confirmation.unconfirmedMetrics.map((metric) => (
                    <Button
                      key={metric.code}
                      type="button"
                      size="sm"
                      variant="outline"
                      className="h-6 px-2 text-xs"
                      onPress={() => {
                        setSelectedMetricCode(metric.code)
                        handleSelectTab(FORMULA_WORKBENCH_TABS.confirm)
                      }}
                    >
                      {metric.name}
                    </Button>
                  ))}
                </div>
              ) : null}
            </div>

            <div className="flex shrink-0 flex-col items-start gap-1.5 lg:items-end">
              <Button
                type="button"
                size="sm"
                variant={confirmation.allConfirmed ? 'primary' : 'outline'}
                isDisabled={!confirmation.allConfirmed}
                data-testid="trial-publish-gate-button"
                onPress={() => {
                  setFeedback({
                    status: 'success',
                    message: '全部指标已完成人工逐条确认，可进入标准答案试算与发布审批流程。',
                  })
                }}
              >
                {confirmation.allConfirmed ? '已解锁：可进入试算与发布' : '未全部确认，暂不可进入试算发布'}
              </Button>
              <span className="text-xs text-muted">
                {confirmation.allConfirmed
                  ? '修改任意指标将自动失效该指标确认并重新锁定门禁'
                  : '须逐条核对原文出处并确认全部指标后解锁'}
              </span>
            </div>
          </div>
        </Card>
      ) : null}

      {/* 主工作区页签：原文对照逐条确认 / 与上月差异对比 */}
      {version.formula_definition ? (
        <Tabs
          variant="secondary"
          selectedKey={currentTab}
          onSelectionChange={(key) => {
            handleSelectTab(
              String(key) === FORMULA_WORKBENCH_TABS.diff
                ? FORMULA_WORKBENCH_TABS.diff
                : FORMULA_WORKBENCH_TABS.confirm,
            )
          }}
          className="w-full"
        >
          <div className="rounded-lg border border-separator bg-surface px-4 pt-1">
            <Tabs.ListContainer>
              <Tabs.List aria-label="公式工作台功能页签">
                <Tabs.Tab id={FORMULA_WORKBENCH_TABS.confirm}>
                  原文对照与逐条确认
                  <Tabs.Indicator />
                </Tabs.Tab>
                <Tabs.Tab id={FORMULA_WORKBENCH_TABS.diff}>
                  与上月差异对比
                  {diffChangeTotal > 0 ? `（${formatNumber(diffChangeTotal)} 项变化）` : ''}
                  <Tabs.Indicator />
                </Tabs.Tab>
              </Tabs.List>
            </Tabs.ListContainer>
          </div>

          <Tabs.Panel id={FORMULA_WORKBENCH_TABS.confirm} className="pt-3">
            <AssessmentMetricWorkbenchPanel
              version={version}
              formula={version.formula_definition}
              diff={diffData}
              selectedMetricCode={effectiveSelectedMetricCode}
              canEdit={canEditCurrentVersion}
              isSavingDraft={updateDraftMutation.isPending}
              isConfirmingMetric={confirmMetricsMutation.isPending}
              onSelectMetric={setSelectedMetricCode}
              onSaveMetricDraft={handleSaveMetricDraft}
              onConfirmMetric={handleConfirmMetric}
            />
          </Tabs.Panel>

          <Tabs.Panel id={FORMULA_WORKBENCH_TABS.diff} className="pt-3">
            <AssessmentFormulaDiffPanel
              currentVersion={version}
              formula={version.formula_definition}
              allVersions={allVersions}
              selectedBaselineId={selectedBaselineId}
              diff={diffData}
              isLoading={diffQuery.isPending}
              isFetching={diffQuery.isFetching}
              errorMessage={diffErrorMessage}
              onSelectBaseline={setSelectedBaselineId}
              onRefresh={() => {
                void diffQuery.refetch()
              }}
              onJumpToMetric={(metricCode) => {
                setSelectedMetricCode(metricCode)
                handleSelectTab(FORMULA_WORKBENCH_TABS.confirm)
              }}
            />
          </Tabs.Panel>
        </Tabs>
      ) : null}

      <AssessmentFormulaVersionCreateModal
        isOpen={createModalOpen}
        schemeId={scheme.id}
        schemeName={scheme.name}
        defaultDataSourceId={scheme.default_data_source_id}
        dataSourceOptions={dataSourceCatalog.options}
        canReadDataSources={canReadDataSources}
        onClose={() => {
          setCreateModalOpen(false)
        }}
        onCreated={(created, options) => {
          setCreateModalOpen(false)
          setSelectedMetricCode('')
          setSelectedBaselineId('')
          setActiveTaskId(options?.triggeredTaskId ?? null)
          if (options?.extractWarning) {
            setFeedback({ status: 'warning', message: options.extractWarning })
          }
          void queryClient.invalidateQueries({ queryKey: getListAssessmentFormulaVersionsQueryKey(scheme.id) })
          void router.navigate({
            to: '/assessment/schemes/$schemeId/versions/$versionId',
            params: { schemeId: scheme.id, versionId: created.id },
          })
        }}
      />
    </div>
  )
}
