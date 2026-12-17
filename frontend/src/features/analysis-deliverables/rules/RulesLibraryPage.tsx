import { Alert, AlertDialog, Button, Card, Skeleton, Tabs } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle,
  ArrowRight,
  ExternalLink,
  GitCompare,
  History,
  Layers,
  ListChecks,
  Network,
  Plus,
  Sparkles,
  Trash2,
} from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import type {
  RuleImpactAssetRef,
  RuleSetCreate,
  RuleSetItem,
  RuleVersionPublish,
  StandardizationRuleEntry,
} from '@/api/generated/model'
import {
  getExplainAnalysisRuleImpactQueryKey,
  getGetAnalysisRuleSetQueryKey,
  getListAnalysisProjectsQueryKey,
  getListAnalysisRuleSetsQueryKey,
  useCreateAnalysisRuleSet,
  useDeleteAnalysisRuleSet,
  useDiffAnalysisRuleVersions,
  useExplainAnalysisRuleImpact,
  useGetAnalysisRuleSet,
  useListAnalysisProjects,
  useListAnalysisRuleSets,
  usePublishAnalysisRuleVersion,
} from '@/api/generated/react-query/analysis/analysis'
import { ProChip } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import { ScopeFilterBar } from '@/features/analysis-deliverables/components/ScopeFilterBar'
import {
  describeRuleEntry,
  DIFF_CHANGE_LABELS,
  DIFF_CHANGE_TONES,
  IMPACT_ASSET_LABELS,
  RULE_KIND_LABELS,
  RULE_KIND_TONES,
} from '@/features/analysis-deliverables/rules/rule-helpers'
import { RuleEditorModal } from '@/features/analysis-deliverables/rules/RuleEditorModal'
import { RuleRecommendModal } from '@/features/analysis-deliverables/rules/RuleRecommendModal'
import { formatDeliverableError } from '@/features/analysis-deliverables/utils/errors'
import {
  buildScopeFilterOptions,
  buildScopeQueryParams,
  resolveScopeLabel,
  SCOPE_ALL,
} from '@/features/analysis-deliverables/utils/scope'
import { EMPTY_DISPLAY, formatDateTimeMinute, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

export interface RulesLibraryPageProps {
  onOpenCanvas?: (canvasId: string) => void
  onOpenReports?: () => void
}

type DetailTab = 'versions' | 'diff' | 'impact'

export function RulesLibraryPage({ onOpenCanvas, onOpenReports }: RulesLibraryPageProps) {
  const queryClient = useQueryClient()
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)

  const [scope, setScope] = useState<string>(SCOPE_ALL)
  const [keyword, setKeyword] = useState('')
  const [selectedRuleSetId, setSelectedRuleSetId] = useState<string | null>(null)
  const [activeTab, setActiveTab] = useState<DetailTab>('versions')
  const [selectedVersionNo, setSelectedVersionNo] = useState<number | null>(null)
  const [diffFromVersion, setDiffFromVersion] = useState<number | null>(null)
  const [diffToVersion, setDiffToVersion] = useState<number | null>(null)
  const [editorState, setEditorState] = useState<{
    mode: 'create' | 'publish'
    target: RuleSetItem | null
    prefilledEntries?: StandardizationRuleEntry[]
    prefilledChangeNote?: string
    nonce?: number
  } | null>(null)
  const [recommendOpen, setRecommendOpen] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<RuleSetItem | null>(null)
  const [feedback, setFeedback] = useState<{ tone: 'success' | 'danger'; message: string } | null>(null)

  const scopeParams = useMemo(() => buildScopeQueryParams(scope), [scope])

  const projectsQuery = useListAnalysisProjects({
    query: {
      queryKey: withTenantQueryKey(getListAnalysisProjectsQueryKey(), tenantId),
    },
  })
  const projects = useMemo(
    () => (projectsQuery.data?.status === 200 ? projectsQuery.data.data.items : []),
    [projectsQuery.data],
  )
  const projectMap = useMemo(() => new Map(projects.map((p) => [p.id, p])), [projects])
  const scopeOptions = useMemo(() => buildScopeFilterOptions(projects), [projects])

  const listQuery = useListAnalysisRuleSets(scopeParams, {
    query: {
      queryKey: withTenantQueryKey(getListAnalysisRuleSetsQueryKey(scopeParams), tenantId),
    },
  })

  const rawItems = useMemo(() => (listQuery.data?.status === 200 ? listQuery.data.data.items : []), [listQuery.data])
  const canCreate = listQuery.data?.status === 200 ? listQuery.data.data.can_create : false

  const filteredItems = useMemo(() => {
    const q = keyword.trim().toLowerCase()
    if (!q) {
      return rawItems
    }
    return rawItems.filter(
      (item) =>
        item.name.toLowerCase().includes(q) ||
        (item.description ?? '').toLowerCase().includes(q) ||
        RULE_KIND_LABELS[item.rule_kind].toLowerCase().includes(q),
    )
  }, [keyword, rawItems])

  const effectiveSelectedId = useMemo(() => {
    if (selectedRuleSetId && filteredItems.some((item) => item.id === selectedRuleSetId)) {
      return selectedRuleSetId
    }
    return filteredItems[0]?.id ?? null
  }, [filteredItems, selectedRuleSetId])

  const detailQuery = useGetAnalysisRuleSet(effectiveSelectedId ?? '', {
    query: {
      enabled: Boolean(effectiveSelectedId),
      queryKey: withTenantQueryKey(getGetAnalysisRuleSetQueryKey(effectiveSelectedId ?? ''), tenantId),
    },
  })

  const activeRuleSet: RuleSetItem | null =
    detailQuery.data?.status === 200
      ? detailQuery.data.data
      : (filteredItems.find((item) => item.id === effectiveSelectedId) ?? null)

  const versions = useMemo(() => {
    const list = activeRuleSet?.versions ?? []
    return [...list].sort((a, b) => b.version_no - a.version_no)
  }, [activeRuleSet?.versions])

  const effectiveViewVersionNo = useMemo(() => {
    if (selectedVersionNo !== null && versions.some((v) => v.version_no === selectedVersionNo)) {
      return selectedVersionNo
    }
    return activeRuleSet?.latest_version ?? versions[0]?.version_no ?? null
  }, [activeRuleSet?.latest_version, selectedVersionNo, versions])

  const viewedVersion = useMemo(
    () => versions.find((v) => v.version_no === effectiveViewVersionNo) ?? null,
    [effectiveViewVersionNo, versions],
  )

  const resolvedDiffTo = useMemo(() => {
    if (diffToVersion !== null && versions.some((v) => v.version_no === diffToVersion)) {
      return diffToVersion
    }
    return activeRuleSet?.latest_version ?? 1
  }, [activeRuleSet?.latest_version, diffToVersion, versions])

  const resolvedDiffFrom = useMemo(() => {
    if (diffFromVersion !== null && versions.some((v) => v.version_no === diffFromVersion)) {
      return diffFromVersion
    }
    if (resolvedDiffTo > 1) {
      return resolvedDiffTo - 1
    }
    return 1
  }, [diffFromVersion, resolvedDiffTo, versions])

  const diffQuery = useDiffAnalysisRuleVersions(
    effectiveSelectedId ?? '',
    { from_version: resolvedDiffFrom, to_version: resolvedDiffTo },
    {
      query: {
        enabled: Boolean(effectiveSelectedId) && activeTab === 'diff' && versions.length >= 2,
        queryKey: withTenantQueryKey(
          [
            '/api/v1/tenant/analysis/rules',
            effectiveSelectedId ?? '',
            'diff',
            resolvedDiffFrom,
            resolvedDiffTo,
          ] as const,
          tenantId,
        ),
      },
    },
  )

  const impactQuery = useExplainAnalysisRuleImpact(effectiveSelectedId ?? '', {
    query: {
      enabled: Boolean(effectiveSelectedId) && activeTab === 'impact',
      queryKey: withTenantQueryKey(getExplainAnalysisRuleImpactQueryKey(effectiveSelectedId ?? ''), tenantId),
    },
  })

  const createMutation = useCreateAnalysisRuleSet()
  const publishMutation = usePublishAnalysisRuleVersion()
  const deleteMutation = useDeleteAnalysisRuleSet()

  const invalidateRuleQueries = async (targetId?: string) => {
    await queryClient.invalidateQueries({ queryKey: ['/api/v1/tenant/analysis/rules'] })
    if (targetId) {
      await queryClient.invalidateQueries({ queryKey: getGetAnalysisRuleSetQueryKey(targetId) })
      await queryClient.invalidateQueries({ queryKey: getExplainAnalysisRuleImpactQueryKey(targetId) })
    }
  }

  const handleCreate = (payload: RuleSetCreate) => {
    setFeedback(null)
    createMutation.mutate(
      { data: payload },
      {
        onSuccess: (res) => {
          if (res.status === 200) {
            setEditorState(null)
            setSelectedRuleSetId(res.data.id)
            setSelectedVersionNo(res.data.latest_version)
            setFeedback({ tone: 'success', message: `已创建规则集并发布不可变 v${String(res.data.latest_version)}` })
            void invalidateRuleQueries(res.data.id)
          }
        },
      },
    )
  }

  const handlePublish = (ruleSetId: string, payload: RuleVersionPublish) => {
    setFeedback(null)
    publishMutation.mutate(
      { ruleSetId, data: payload },
      {
        onSuccess: (res) => {
          if (res.status === 200) {
            setEditorState(null)
            setSelectedVersionNo(res.data.latest_version)
            setDiffToVersion(res.data.latest_version)
            setDiffFromVersion(Math.max(1, res.data.latest_version - 1))
            setFeedback({ tone: 'success', message: `已发布不可变新版本 v${String(res.data.latest_version)}` })
            void invalidateRuleQueries(ruleSetId)
          }
        },
      },
    )
  }

  const handleConfirmDelete = () => {
    if (!deleteTarget) {
      return
    }
    setFeedback(null)
    deleteMutation.mutate(
      { ruleSetId: deleteTarget.id, params: { expected_version: deleteTarget.version } },
      {
        onSuccess: () => {
          const removedId = deleteTarget.id
          setDeleteTarget(null)
          if (selectedRuleSetId === removedId) {
            setSelectedRuleSetId(null)
          }
          setFeedback({ tone: 'success', message: `已删除规则集「${deleteTarget.name}」` })
          void invalidateRuleQueries(removedId)
        },
      },
    )
  }

  const versionOptions = useMemo(
    () =>
      versions.map((ver) => ({
        value: String(ver.version_no),
        label: `v${String(ver.version_no)}${ver.change_note ? ` · ${ver.change_note}` : ''}`,
      })),
    [versions],
  )

  const impactData = impactQuery.data?.status === 200 ? impactQuery.data.data : null
  const diffData = diffQuery.data?.status === 200 ? diffQuery.data.data : null

  const impactGroups: Array<{
    key: string
    title: string
    items: readonly RuleImpactAssetRef[]
  }> = impactData
    ? [
        { key: 'canvases', title: IMPACT_ASSET_LABELS.canvas, items: impactData.canvases ?? [] },
        { key: 'subflows', title: IMPACT_ASSET_LABELS.subflow, items: impactData.subflows ?? [] },
        {
          key: 'derived_datasets',
          title: IMPACT_ASSET_LABELS.derived_dataset,
          items: impactData.derived_datasets ?? [],
        },
        { key: 'reports', title: IMPACT_ASSET_LABELS.report, items: impactData.reports ?? [] },
      ]
    : []

  const editorSubmitError =
    editorState?.mode === 'create'
      ? createMutation.error
        ? formatDeliverableError(createMutation.error, '新建规则集失败，请检查条目配置')
        : null
      : publishMutation.error
        ? formatDeliverableError(publishMutation.error, '发布新版本失败，请刷新确认版本后重试')
        : null

  return (
    <div className="flex min-w-0 flex-col gap-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <h1 className="text-base font-semibold text-foreground">标准化规则库</h1>
          <p className="text-xs text-muted">
            管理版本化业务口径标准化规则集，追踪不可变版本差异与下游画布、子流程、派生数据集影响面。
          </p>
        </div>
        <div className="flex items-center gap-2 text-xs text-muted tabular-nums">
          <span>可见规则集 {formatNumber(rawItems.length)} 个</span>
          {(canCreate || activeRuleSet?.can_edit) && (
            <Button
              size="sm"
              variant="secondary"
              data-testid="rules-ai-recommend-btn"
              onPress={() => {
                setRecommendOpen(true)
              }}
            >
              <Sparkles className="size-3.5" aria-hidden="true" />
              AI 推荐映射
            </Button>
          )}
        </div>
      </div>

      {feedback ? (
        <Alert status={feedback.tone === 'success' ? 'success' : 'danger'}>
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>{feedback.message}</Alert.Title>
          </Alert.Content>
        </Alert>
      ) : null}

      <ScopeFilterBar
        scope={scope}
        onScopeChange={(next) => {
          setScope(next)
          setSelectedRuleSetId(null)
        }}
        scopeOptions={scopeOptions}
        keyword={keyword}
        onKeywordChange={setKeyword}
        searchPlaceholder="搜索规则集名称或说明…"
        onRefresh={() => {
          void listQuery.refetch()
          if (effectiveSelectedId) {
            void detailQuery.refetch()
          }
        }}
        isRefreshing={listQuery.isFetching}
        createLabel="新建规则集"
        canCreate={canCreate}
        onCreate={() => {
          createMutation.reset()
          setEditorState({ mode: 'create', target: null })
        }}
      />

      {listQuery.isError ? (
        <Alert status="danger">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>{formatDeliverableError(listQuery.error, '加载规则集列表失败')}</Alert.Title>
          </Alert.Content>
        </Alert>
      ) : null}

      <div className="grid min-w-0 grid-cols-1 gap-3 lg:grid-cols-[320px_minmax(0,1fr)]">
        {/* 左侧规则集清单 */}
        <Card className="flex min-w-0 flex-col gap-2 rounded-lg border border-separator bg-surface p-3">
          <div className="flex items-center justify-between border-b border-separator pb-2">
            <span className="text-xs font-semibold text-foreground">规则集清单</span>
            <span className="text-xs text-muted tabular-nums">共 {formatNumber(filteredItems.length)} 项</span>
          </div>

          {listQuery.isPending ? (
            <div className="flex flex-col gap-2">
              <Skeleton className="h-16 w-full rounded-md" />
              <Skeleton className="h-16 w-full rounded-md" />
              <Skeleton className="h-16 w-full rounded-md" />
            </div>
          ) : filteredItems.length === 0 ? (
            <div className="flex flex-col items-center gap-2 rounded-md border border-dashed border-separator bg-surface-secondary px-4 py-8 text-center">
              <ListChecks className="size-6 text-muted" aria-hidden="true" />
              <p className="text-sm font-medium text-foreground">暂无符合条件的规则集</p>
              <p className="text-xs text-muted">切换范围筛选或点击「新建规则集」发布首个业务标准版本。</p>
            </div>
          ) : (
            <div className="flex flex-col gap-1.5" role="listbox" aria-label="标准化规则集列表">
              {filteredItems.map((item) => {
                const isSelected = item.id === effectiveSelectedId
                return (
                  <button
                    key={item.id}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    onClick={() => {
                      setSelectedRuleSetId(item.id)
                      setSelectedVersionNo(null)
                      setDiffFromVersion(null)
                      setDiffToVersion(null)
                    }}
                    className={`flex w-full flex-col gap-1.5 rounded-md border p-2.5 text-left transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent motion-reduce:transition-none ${
                      isSelected
                        ? 'border-accent-border bg-accent-soft text-accent-soft-foreground'
                        : 'border-separator bg-surface text-foreground hover:bg-surface-secondary'
                    }`}
                  >
                    <div className="flex min-w-0 items-center justify-between gap-2">
                      <span className="truncate text-sm font-medium text-foreground" title={item.name}>
                        {item.name}
                      </span>
                      <span className="shrink-0 rounded-sm border border-separator bg-surface px-1.5 py-0.5 font-mono text-[11px] font-medium text-foreground tabular-nums">
                        v{item.latest_version}
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      <ProChip tone={RULE_KIND_TONES[item.rule_kind]}>{RULE_KIND_LABELS[item.rule_kind]}</ProChip>
                      <span className="truncate text-xs text-muted">
                        {resolveScopeLabel(item.project_id, projectMap)}
                      </span>
                    </div>
                    <div className="text-[11px] text-muted tabular-nums">
                      更新于 {formatDateTimeMinute(item.updated_at)}
                    </div>
                  </button>
                )
              })}
            </div>
          )}
        </Card>

        {/* 右侧规则详情、版本差异与影响面工作台 */}
        <Card className="flex min-w-0 flex-col gap-3 rounded-lg border border-separator bg-surface p-4">
          {!activeRuleSet ? (
            <div className="flex flex-1 flex-col items-center justify-center gap-2 py-12 text-center">
              <Layers className="size-8 text-muted" aria-hidden="true" />
              <p className="text-sm font-medium text-foreground">请选择左侧规则集查看详情</p>
              <p className="text-xs text-muted">支持浏览不可变历史版本、精确对比两版口径差异并检查下游影响面。</p>
            </div>
          ) : (
            <>
              <div className="flex flex-wrap items-start justify-between gap-3 border-b border-separator pb-3">
                <div className="flex min-w-0 flex-col gap-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 className="text-base font-semibold text-foreground">{activeRuleSet.name}</h2>
                    <ProChip tone={RULE_KIND_TONES[activeRuleSet.rule_kind]}>
                      {RULE_KIND_LABELS[activeRuleSet.rule_kind]}
                    </ProChip>
                    <ProChip tone="accent">当前最新 v{activeRuleSet.latest_version}</ProChip>
                    <ProChip tone="default">{resolveScopeLabel(activeRuleSet.project_id, projectMap)}</ProChip>
                  </div>
                  {activeRuleSet.description ? (
                    <p className="text-xs leading-relaxed text-muted">{activeRuleSet.description}</p>
                  ) : null}
                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted tabular-nums">
                    <span>更新时间：{formatDateTimeMinute(activeRuleSet.updated_at)}</span>
                    {activeRuleSet.latest_rules_sha256 ? (
                      <span className="font-mono" title={activeRuleSet.latest_rules_sha256}>
                        SHA-256：{activeRuleSet.latest_rules_sha256.slice(0, 12)}
                      </span>
                    ) : null}
                  </div>
                </div>

                <div className="flex shrink-0 flex-wrap items-center gap-2">
                  <Button
                    type="button"
                    size="sm"
                    variant="primary"
                    isDisabled={!activeRuleSet.can_edit}
                    onPress={() => {
                      publishMutation.reset()
                      setEditorState({ mode: 'publish', target: activeRuleSet })
                    }}
                  >
                    <Plus className="size-3.5" aria-hidden="true" />
                    <span>发布新版本</span>
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="text-danger"
                    isDisabled={!activeRuleSet.can_edit}
                    onPress={() => {
                      deleteMutation.reset()
                      setDeleteTarget(activeRuleSet)
                    }}
                  >
                    <Trash2 className="size-3.5" aria-hidden="true" />
                    <span>删除</span>
                  </Button>
                </div>
              </div>

              <Tabs
                selectedKey={activeTab}
                onSelectionChange={(key) => {
                  setActiveTab(String(key) as DetailTab)
                }}
              >
                <Tabs.ListContainer>
                  <Tabs.List aria-label="规则集详情视图">
                    <Tabs.Tab id="versions">
                      <History className="me-1 inline size-3.5" aria-hidden="true" />
                      版本历史与规则条目
                      <Tabs.Indicator />
                    </Tabs.Tab>
                    <Tabs.Tab id="diff">
                      <GitCompare className="me-1 inline size-3.5" aria-hidden="true" />
                      版本差异对比
                      <Tabs.Indicator />
                    </Tabs.Tab>
                    <Tabs.Tab id="impact">
                      <Network className="me-1 inline size-3.5" aria-hidden="true" />
                      下游影响面分析
                      <Tabs.Indicator />
                    </Tabs.Tab>
                  </Tabs.List>
                </Tabs.ListContainer>

                {/* Tab 1: 版本历史与不可变条目 */}
                <Tabs.Panel id="versions" className="flex flex-col gap-3 pt-3">
                  {detailQuery.isPending && versions.length === 0 ? (
                    <Skeleton className="h-32 w-full rounded-md" />
                  ) : (
                    <>
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-xs font-medium text-muted">历史版本快照：</span>
                        {versions.map((ver) => {
                          const isActive = ver.version_no === effectiveViewVersionNo
                          return (
                            <Button
                              key={ver.id}
                              type="button"
                              size="sm"
                              variant={isActive ? 'secondary' : 'outline'}
                              aria-pressed={isActive}
                              onPress={() => {
                                setSelectedVersionNo(ver.version_no)
                              }}
                              className="tabular-nums"
                            >
                              v{ver.version_no}
                              {ver.version_no === activeRuleSet.latest_version ? '（最新）' : ''}
                            </Button>
                          )
                        })}
                      </div>

                      {viewedVersion ? (
                        <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface-secondary p-3 text-xs">
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <span className="font-semibold text-foreground tabular-nums">
                              不可变版本 v{viewedVersion.version_no}
                            </span>
                            <span className="text-muted tabular-nums">
                              发布于 {formatDateTimeMinute(viewedVersion.created_at)}
                            </span>
                          </div>
                          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-muted">
                            <span>变更说明：{viewedVersion.change_note || '未填写变更说明'}</span>
                            <span className="font-mono" title={viewedVersion.rules_sha256}>
                              摘要：{viewedVersion.rules_sha256.slice(0, 16)}
                            </span>
                          </div>
                        </div>
                      ) : null}

                      <div className="overflow-x-auto rounded-md border border-separator">
                        <table className="w-full min-w-[600px] border-separate border-spacing-0 text-left text-xs">
                          <thead>
                            <tr className="bg-surface-secondary text-foreground">
                              <th className="border-b border-separator px-3 py-2 font-semibold">规则标识</th>
                              <th className="border-b border-separator px-3 py-2 font-semibold">类型</th>
                              <th className="border-b border-separator px-3 py-2 font-semibold">规则定义</th>
                              <th className="border-b border-separator px-3 py-2 font-semibold">大小写</th>
                              <th className="border-b border-separator px-3 py-2 font-semibold">优先级</th>
                              <th className="border-b border-separator px-3 py-2 font-semibold">业务口径说明</th>
                            </tr>
                          </thead>
                          <tbody>
                            {(viewedVersion?.rules ?? activeRuleSet.latest_rules ?? []).map((entry, idx) => (
                              <tr
                                key={`${entry.rule_id ?? 'row'}-${String(idx)}`}
                                className="hover:bg-surface-secondary"
                              >
                                <td className="border-b border-separator px-3 py-2 font-mono text-foreground">
                                  {entry.rule_id || `#${String(idx + 1)}`}
                                </td>
                                <td className="border-b border-separator px-3 py-2 whitespace-nowrap">
                                  <ProChip tone="default">
                                    {RULE_KIND_LABELS[entry.kind ?? activeRuleSet.rule_kind]}
                                  </ProChip>
                                </td>
                                <td className="border-b border-separator px-3 py-2 font-medium text-foreground">
                                  {describeRuleEntry(entry, activeRuleSet.rule_kind)}
                                </td>
                                <td className="border-b border-separator px-3 py-2 whitespace-nowrap text-muted">
                                  {entry.case_sensitive === false ? '忽略大小写' : '严格区分'}
                                </td>
                                <td className="border-b border-separator px-3 py-2 text-muted tabular-nums">
                                  {formatNumber(entry.priority ?? 0)}
                                </td>
                                <td className="border-b border-separator px-3 py-2 text-muted">
                                  {entry.note || EMPTY_DISPLAY}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </>
                  )}
                </Tabs.Panel>

                {/* Tab 2: 版本差异对比 */}
                <Tabs.Panel id="diff" className="flex flex-col gap-3 pt-3">
                  {versions.length < 2 ? (
                    <div
                      role="status"
                      className="rounded-md border border-dashed border-separator bg-surface-secondary p-6 text-center text-xs text-muted"
                    >
                      当前规则集仅有 1 个版本，发布 v2 及以上版本后即可对比精确差异与口径变化。
                    </div>
                  ) : (
                    <>
                      <div className="grid grid-cols-1 items-end gap-2.5 sm:grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)]">
                        <ProSelect
                          label="基准版本（from）"
                          value={String(resolvedDiffFrom)}
                          options={versionOptions}
                          onChange={(val) => {
                            setDiffFromVersion(Number(val))
                          }}
                        />
                        <div className="hidden pb-2 text-muted sm:flex">
                          <ArrowRight className="size-4" aria-hidden="true" />
                        </div>
                        <ProSelect
                          label="目标版本（to）"
                          value={String(resolvedDiffTo)}
                          options={versionOptions}
                          onChange={(val) => {
                            setDiffToVersion(Number(val))
                          }}
                        />
                      </div>

                      {diffQuery.isPending ? (
                        <Skeleton className="h-28 w-full rounded-md" />
                      ) : diffQuery.isError ? (
                        <Alert status="danger">
                          <Alert.Indicator />
                          <Alert.Content>
                            <Alert.Title>{formatDeliverableError(diffQuery.error, '加载版本差异失败')}</Alert.Title>
                          </Alert.Content>
                        </Alert>
                      ) : diffData ? (
                        <div className="flex flex-col gap-3">
                          <div className="flex flex-col gap-1.5 rounded-md border border-accent-border bg-accent-soft p-3">
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <span className="text-xs font-semibold text-accent-soft-foreground">
                                口径变化摘要（v{diffData.from_version} → v{diffData.to_version}）
                              </span>
                              <div className="flex flex-wrap items-center gap-1.5 tabular-nums">
                                <ProChip tone="success">新增 {formatNumber(diffData.added?.length ?? 0)}</ProChip>
                                <ProChip tone="warning">修改 {formatNumber(diffData.modified?.length ?? 0)}</ProChip>
                                <ProChip tone="danger">移除 {formatNumber(diffData.removed?.length ?? 0)}</ProChip>
                              </div>
                            </div>
                            <p className="text-xs leading-relaxed text-foreground">{diffData.impact_summary}</p>
                          </div>

                          {[...(diffData.added ?? []), ...(diffData.modified ?? []), ...(diffData.removed ?? [])]
                            .length === 0 ? (
                            <p role="status" className="py-4 text-center text-xs text-muted">
                              所选两个版本规则条目完全一致，无口径变化。
                            </p>
                          ) : (
                            <div className="flex flex-col gap-2">
                              {[
                                ...(diffData.added ?? []),
                                ...(diffData.modified ?? []),
                                ...(diffData.removed ?? []),
                              ].map((entry) => {
                                const toneClass =
                                  entry.change_type === 'added'
                                    ? 'border-success-border bg-success-soft'
                                    : entry.change_type === 'removed'
                                      ? 'border-danger-border bg-danger-soft'
                                      : 'border-warning-border bg-warning-soft'
                                return (
                                  <div
                                    key={`${entry.change_type}-${entry.key}`}
                                    className={`flex flex-col gap-2 rounded-md border p-3 ${toneClass}`}
                                  >
                                    <div className="flex flex-wrap items-center justify-between gap-2">
                                      <div className="flex items-center gap-2">
                                        <ProChip tone={DIFF_CHANGE_TONES[entry.change_type]}>
                                          {DIFF_CHANGE_LABELS[entry.change_type]}
                                        </ProChip>
                                        <span className="font-mono text-xs font-semibold text-foreground">
                                          {entry.key}
                                        </span>
                                      </div>
                                      <span className="text-xs text-muted">{RULE_KIND_LABELS[entry.kind]}</span>
                                    </div>

                                    <p className="text-xs font-medium text-foreground">{entry.explanation}</p>

                                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                                      <div className="rounded-sm border border-separator bg-surface p-2 text-xs">
                                        <div className="mb-1 text-[11px] font-medium text-muted">
                                          变更前（v{diffData.from_version}）
                                        </div>
                                        <div className="text-foreground">
                                          {describeRuleEntry(entry.before, activeRuleSet.rule_kind)}
                                        </div>
                                      </div>
                                      <div className="rounded-sm border border-separator bg-surface p-2 text-xs">
                                        <div className="mb-1 text-[11px] font-medium text-muted">
                                          变更后（v{diffData.to_version}）
                                        </div>
                                        <div className="text-foreground">
                                          {describeRuleEntry(entry.after, activeRuleSet.rule_kind)}
                                        </div>
                                      </div>
                                    </div>
                                  </div>
                                )
                              })}
                            </div>
                          )}
                        </div>
                      ) : null}
                    </>
                  )}
                </Tabs.Panel>

                {/* Tab 3: 下游影响面分析 */}
                <Tabs.Panel id="impact" className="flex flex-col gap-3 pt-3">
                  {impactQuery.isPending ? (
                    <Skeleton className="h-28 w-full rounded-md" />
                  ) : impactQuery.isError ? (
                    <Alert status="danger">
                      <Alert.Indicator />
                      <Alert.Content>
                        <Alert.Title>{formatDeliverableError(impactQuery.error, '加载下游影响面失败')}</Alert.Title>
                      </Alert.Content>
                    </Alert>
                  ) : impactData ? (
                    <>
                      <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2.5 text-xs">
                        <span className="text-foreground">
                          当前可见受影响资产共计{' '}
                          <strong className="font-semibold tabular-nums">
                            {formatNumber(impactData.total_visible_affected)}
                          </strong>{' '}
                          个（严格按您当前实时权限过滤）
                        </span>
                        <span className="text-muted tabular-nums">规则集最新版：v{impactData.latest_version}</span>
                      </div>

                      {impactData.total_visible_affected === 0 ? (
                        <div
                          role="status"
                          className="rounded-md border border-dashed border-separator bg-surface-secondary p-6 text-center text-xs text-muted"
                        >
                          当前暂无可见的下游画布、子流程、派生数据集或报告引用该规则集。
                        </div>
                      ) : (
                        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                          {impactGroups.map((group) => (
                            <div
                              key={group.key}
                              className="flex flex-col gap-2 rounded-md border border-separator bg-surface p-3"
                            >
                              <div className="flex items-center justify-between border-b border-separator pb-1.5">
                                <span className="text-xs font-semibold text-foreground">{group.title}</span>
                                <span className="text-xs text-muted tabular-nums">
                                  {formatNumber(group.items.length)} 项
                                </span>
                              </div>
                              {group.items.length === 0 ? (
                                <p className="py-2 text-xs text-muted">无引用</p>
                              ) : (
                                <div className="flex flex-col gap-1.5">
                                  {group.items.map((asset) => (
                                    <div
                                      key={asset.asset_id}
                                      className="flex flex-wrap items-center justify-between gap-2 rounded-sm border border-separator bg-surface-secondary px-2.5 py-2 text-xs"
                                    >
                                      <div className="flex min-w-0 flex-col gap-1">
                                        <div className="flex flex-wrap items-center gap-1.5">
                                          <span className="truncate font-medium text-foreground" title={asset.name}>
                                            {asset.name}
                                          </span>
                                          {asset.outdated ? (
                                            <ProChip tone="warning">
                                              <AlertTriangle className="me-1 inline size-3" aria-hidden="true" />
                                              待升级
                                            </ProChip>
                                          ) : (
                                            <ProChip tone="success">已同步最新</ProChip>
                                          )}
                                        </div>
                                        <span className="text-[11px] text-muted tabular-nums">
                                          引用版本：
                                          {asset.referenced_versions?.length
                                            ? asset.referenced_versions.map((v) => `v${String(v)}`).join('、')
                                            : '未固定'}
                                        </span>
                                      </div>

                                      {asset.asset_type === 'canvas' && onOpenCanvas ? (
                                        <Button
                                          type="button"
                                          size="sm"
                                          variant="ghost"
                                          className="text-link"
                                          onPress={() => {
                                            onOpenCanvas(asset.asset_id)
                                          }}
                                        >
                                          <span>打开画布</span>
                                          <ExternalLink className="size-3" aria-hidden="true" />
                                        </Button>
                                      ) : asset.asset_type === 'report' && onOpenReports ? (
                                        <Button
                                          type="button"
                                          size="sm"
                                          variant="ghost"
                                          className="text-link"
                                          onPress={onOpenReports}
                                        >
                                          <span>查看报告</span>
                                          <ExternalLink className="size-3" aria-hidden="true" />
                                        </Button>
                                      ) : null}
                                    </div>
                                  ))}
                                </div>
                              )}
                            </div>
                          ))}
                        </div>
                      )}
                    </>
                  ) : null}
                </Tabs.Panel>
              </Tabs>
            </>
          )}
        </Card>
      </div>

      {/* AI 推荐业务值映射弹窗（勾选后载入规则编辑器，绝不自动保存） */}
      <RuleRecommendModal
        isOpen={recommendOpen}
        onClose={() => {
          setRecommendOpen(false)
        }}
        projectId={scopeParams.project_id ?? null}
        activeRuleSet={activeRuleSet}
        onApplySelected={(entries, targetMode) => {
          setRecommendOpen(false)
          if (targetMode === 'publish' && activeRuleSet) {
            publishMutation.reset()
            setEditorState({
              mode: 'publish',
              target: activeRuleSet,
              prefilledEntries: entries,
              prefilledChangeNote: `引入 ${String(entries.length)} 条人工勾选的 AI 推荐值映射`,
              nonce: Date.now(),
            })
          } else {
            createMutation.reset()
            setEditorState({
              mode: 'create',
              target: null,
              prefilledEntries: entries,
              prefilledChangeNote: `基于 ${String(entries.length)} 条人工勾选的 AI 推荐值映射创建 v1`,
              nonce: Date.now(),
            })
          }
        }}
      />

      {/* 新建 / 发布新版本弹窗 */}
      {editorState ? (
        <RuleEditorModal
          key={`${editorState.mode}-${editorState.target?.id ?? 'new'}-${String(editorState.target?.version ?? 0)}-${String(editorState.nonce ?? 0)}`}
          mode={editorState.mode}
          isOpen
          initialRuleSet={editorState.target}
          prefilledEntries={editorState.prefilledEntries}
          prefilledChangeNote={editorState.prefilledChangeNote}
          projects={projects}
          isSubmitting={createMutation.isPending || publishMutation.isPending}
          submitError={editorSubmitError}
          onClose={() => {
            setEditorState(null)
          }}
          onSubmitCreate={handleCreate}
          onSubmitPublish={handlePublish}
        />
      ) : null}

      {/* 删除规则集居中确认弹窗 */}
      <AlertDialog.Backdrop
        isOpen={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open && !deleteMutation.isPending) {
            setDeleteTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center" className="p-4 sm:p-6">
          <AlertDialog.Dialog className="w-full max-w-[480px] rounded-lg">
            <AlertDialog.CloseTrigger />
            <AlertDialog.Header>
              <AlertDialog.Icon status="danger" />
              <AlertDialog.Heading>确认删除规则集？</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body className="flex flex-col gap-2">
              <p className="text-sm text-foreground">
                即将删除标准化规则集 <strong>{deleteTarget?.name}</strong>（共{' '}
                <span className="tabular-nums">{deleteTarget?.latest_version ?? 1}</span> 个历史版本）。
              </p>
              <p className="text-xs text-muted">
                若该规则集仍被任意画布或子流程引用，系统将拒绝删除以保障历史口径可复核。
              </p>
              {deleteMutation.isError ? (
                <Alert status="danger">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>{formatDeliverableError(deleteMutation.error, '删除规则集失败')}</Alert.Title>
                  </Alert.Content>
                </Alert>
              ) : null}
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                type="button"
                variant="outline"
                isDisabled={deleteMutation.isPending}
                onPress={() => {
                  setDeleteTarget(null)
                }}
              >
                取消
              </Button>
              <Button type="button" variant="danger" isPending={deleteMutation.isPending} onPress={handleConfirmDelete}>
                确认删除
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </div>
  )
}
