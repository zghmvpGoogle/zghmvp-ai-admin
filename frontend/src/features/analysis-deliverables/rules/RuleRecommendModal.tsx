/**
 * AI 业务标准化值映射推荐弹窗（#413 / BL-017，ADR 0024 Q16 & Q28）。
 *
 * 严格遵循安全与人工审核边界：
 * - 仅允许选择非涉人数据集与文本类维度列，经核准模型网关外发脱敏唯一列值代号（D1/F1/V1..Vn）；
 * - 所有推荐候选默认不预选（含高/中置信项），必须由人工逐条审阅后主动勾选；绝不自动保存或发布到规则库；
 * - 切换数据集、列、风格、目标规则集或关闭弹窗时立即中止并废弃在途响应，防止旧候选写入错误规则。
 */

import { Alert, Button, Chip, Modal, Spinner } from '@heroui/react'
import { CheckSquare, Sparkles, Square } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useStore } from 'zustand'

import {
  ErrorCode,
  StandardizationRuleEntryKind,
  type DatasetItem,
  type RuleMappingCandidateConfidence,
  type RuleMappingRecommendRequest,
  type RuleMappingRecommendRequestMappingStyle,
  type RuleMappingRecommendResponse,
  type RuleSetItem,
  type StandardizationRuleEntry,
} from '@/api/generated/model'
import {
  getListAnalysisDatasetsQueryKey,
  recommendAnalysisRuleMappings as recommendAnalysisRuleMappingsRaw,
  useListAnalysisDatasets,
} from '@/api/generated/react-query/analysis/analysis'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProSelect } from '@/components/common/ProSelect'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

export type RecommendRuleMappingsApi = (
  payload: RuleMappingRecommendRequest,
  options?: { signal?: AbortSignal },
) => Promise<RuleMappingRecommendResponse>

const DEFAULT_RECOMMEND_API: RecommendRuleMappingsApi = async (payload, options) => {
  const res = await recommendAnalysisRuleMappingsRaw(payload, { signal: options?.signal })
  if (res.status !== 200) throw new Error('获取 AI 规则映射推荐失败')
  return res.data
}

const STYLE_OPTIONS: ReadonlyArray<{ value: RuleMappingRecommendRequestMappingStyle; label: string }> = [
  { value: 'merge_synonyms', label: '合并同义/大小写变体（推荐）' },
  { value: 'canonical_short', label: '统一为简洁标准简称' },
  { value: 'official_full', label: '统一为正式标准全称' },
]

const CONFIDENCE_META: Record<
  RuleMappingCandidateConfidence,
  { label: string; color: 'success' | 'accent' | 'warning' }
> = {
  high: { label: '高置信', color: 'success' },
  medium: { label: '中置信', color: 'accent' },
  low: { label: '低置信 · 重点复核', color: 'warning' },
}

export interface RuleRecommendModalProps {
  isOpen: boolean
  onClose: () => void
  projectId?: string | null
  activeRuleSet?: RuleSetItem | null
  /** 可选：测试或上层直接传入数据集清单，未传时自动查询当前租户可见数据集。 */
  datasetsOverride?: readonly DatasetItem[]
  recommendApi?: RecommendRuleMappingsApi
  onApplySelected: (entries: StandardizationRuleEntry[], target: 'create' | 'publish') => void
}

function resolveRecommendError(error: unknown): string | null {
  if (isGloballyHandledClientError(error)) return null
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.PERMISSION_DENIED:
        return '当前模型访问档位、数据集授权或脱敏/涉人策略不允许发起 AI 样本推荐，请核对租户模型授权与列策略。'
      case ErrorCode.VALIDATION_FAILED:
        return '所选字段不是有效文本列或提示词版本不兼容，请检查后重试。'
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        return '推荐期间数据集或授权状态发生变化，请重新发起推荐。'
      case ErrorCode.AI_UNAVAILABLE:
        return '核准模型服务暂不可用或未返回合法候选，请稍后重试或手工编辑规则。'
      default:
        return 'AI 规则映射推荐失败，请稍后重试。'
    }
  }
  return '网络异常，未能获取 AI 规则映射推荐，请重试。'
}

export function RuleRecommendModal(props: RuleRecommendModalProps) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  if (!props.isOpen) return null
  const scopeKey = `${tenantId ?? ''}:${props.projectId ?? ''}:${props.activeRuleSet?.id ?? ''}`
  return <RuleRecommendModalContent key={scopeKey} {...props} tenantId={tenantId} />
}

function RuleRecommendModalContent({
  onClose,
  projectId,
  activeRuleSet,
  datasetsOverride,
  recommendApi = DEFAULT_RECOMMEND_API,
  onApplySelected,
  tenantId,
}: RuleRecommendModalProps & { tenantId: string | null }) {
  const datasetsQuery = useListAnalysisDatasets(undefined, {
    query: {
      enabled: !datasetsOverride,
      queryKey: withTenantQueryKey(getListAnalysisDatasetsQueryKey(), tenantId),
    },
  })

  const eligibleDatasets = useMemo(() => {
    const raw = datasetsOverride ?? (datasetsQuery.data?.status === 200 ? datasetsQuery.data.data.items : [])
    return raw.filter((ds) => !ds.person_related)
  }, [datasetsOverride, datasetsQuery.data])

  const [datasetId, setDatasetId] = useState('')
  const [column, setColumn] = useState('')
  const [mappingStyle, setMappingStyle] = useState<RuleMappingRecommendRequestMappingStyle>('merge_synonyms')
  const [loading, setLoading] = useState(false)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [result, setResult] = useState<RuleMappingRecommendResponse | null>(null)
  const [resultScopeKey, setResultScopeKey] = useState<string | null>(null)
  const [checkedIds, setCheckedIds] = useState<string[]>([])

  const activeControllerRef = useRef<AbortController | null>(null)
  const requestGenRef = useRef(0)

  const effectiveDatasetId = useMemo(() => {
    if (datasetId && eligibleDatasets.some((ds) => ds.id === datasetId)) return datasetId
    return eligibleDatasets[0]?.id ?? ''
  }, [datasetId, eligibleDatasets])

  const selectedDataset = useMemo(
    () => eligibleDatasets.find((ds) => ds.id === effectiveDatasetId) ?? null,
    [eligibleDatasets, effectiveDatasetId],
  )

  const textColumns = useMemo(() => {
    if (!selectedDataset) return []
    const maskedSet = new Set(selectedDataset.masked_columns ?? [])
    return Object.entries(selectedDataset.columns)
      .filter(([colName, role]) => role === 'dimension' && !maskedSet.has(colName))
      .map(([colName]) => colName)
  }, [selectedDataset])

  const effectiveColumn = useMemo(() => {
    if (column && textColumns.includes(column)) return column
    return textColumns[0] ?? ''
  }, [column, textColumns])

  const canAppendToActive = Boolean(
    activeRuleSet?.can_edit && (activeRuleSet.rule_kind === 'value_mapping' || activeRuleSet.rule_kind === 'composite'),
  )
  const activeRuleId = activeRuleSet?.id ?? ''
  const currentScopeKey = `${tenantId ?? ''}:${projectId ?? ''}:${activeRuleId}:${effectiveDatasetId}:${effectiveColumn}:${mappingStyle}`

  const invalidateInFlight = useCallback((clearResult = true) => {
    requestGenRef.current += 1
    activeControllerRef.current?.abort()
    activeControllerRef.current = null
    setLoading(false)
    setErrorMessage(null)
    if (clearResult) {
      setResult(null)
      setResultScopeKey(null)
      setCheckedIds([])
    }
  }, [])

  // 弹窗关闭或目标规则集/项目/租户变更触发卸载时，立即中止并废弃任何在途请求。
  useEffect(() => {
    return () => {
      requestGenRef.current += 1
      activeControllerRef.current?.abort()
      activeControllerRef.current = null
    }
  }, [])

  const handleClose = () => {
    invalidateInFlight(true)
    onClose()
  }

  const handleRequestRecommend = async () => {
    if (!effectiveDatasetId || !effectiveColumn) return
    invalidateInFlight(true)
    const gen = requestGenRef.current
    const scopeAtStart = currentScopeKey
    const controller = new AbortController()
    activeControllerRef.current = controller
    setLoading(true)
    try {
      const resp = await recommendApi(
        {
          dataset_id: effectiveDatasetId,
          column: effectiveColumn,
          ...(projectId ? { project_id: projectId } : {}),
          ...(canAppendToActive && activeRuleSet ? { rule_set_id: activeRuleSet.id } : {}),
          mapping_style: mappingStyle,
          max_distinct_values: 40,
        },
        { signal: controller.signal },
      )
      if (controller.signal.aborted || gen !== requestGenRef.current) return
      setResult(resp)
      setResultScopeKey(scopeAtStart)
      // 严禁默认预勾任何候选项（含高/中置信项）；必须由人工逐条复核后主动勾选。
      setCheckedIds([])
    } catch (err: unknown) {
      if (controller.signal.aborted || gen !== requestGenRef.current) return
      const msg = resolveRecommendError(err)
      if (msg) setErrorMessage(msg)
    } finally {
      if (activeControllerRef.current === controller) {
        activeControllerRef.current = null
      }
      if (!controller.signal.aborted && gen === requestGenRef.current) {
        setLoading(false)
      }
    }
  }

  const toggleCandidate = (candidateId: string, selected: boolean) => {
    setCheckedIds((prev) =>
      selected ? (prev.includes(candidateId) ? prev : [...prev, candidateId]) : prev.filter((id) => id !== candidateId),
    )
  }

  const validResult = result && resultScopeKey === currentScopeKey ? result : null

  const buildSelectedEntries = (): StandardizationRuleEntry[] => {
    if (!validResult) return []
    const checkedSet = new Set(checkedIds)
    return (validResult.candidates ?? [])
      .filter((c) => checkedSet.has(c.candidate_id))
      .map((c) => ({
        kind: StandardizationRuleEntryKind.value_mapping,
        ...(c.sources.length === 1 ? { source: c.sources[0] } : { sources: [...c.sources] }),
        target: c.target,
        case_sensitive: c.case_sensitive,
        priority: 100,
        note: `AI 建议（经人工勾选）：${c.rationale}`,
      }))
  }

  const allCandidates = validResult?.candidates ?? []
  const selectedCount = validResult
    ? checkedIds.filter((id) => allCandidates.some((c) => c.candidate_id === id)).length
    : 0

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open) handleClose()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(85dvh,820px)] w-full max-w-[780px] flex-col overflow-hidden rounded-lg">
          <Modal.CloseTrigger />
          <Modal.Header className="shrink-0">
            <div className="flex items-center gap-2.5 pe-6">
              <Sparkles className="size-5 shrink-0 text-accent" aria-hidden="true" />
              <div className="min-w-0">
                <Modal.Heading>AI 辅助推荐业务值映射</Modal.Heading>
                <p className="mt-0.5 text-xs text-muted">
                  仅对获准非涉人文本列抽样脱敏唯一值生成候选；所有候选项默认不预选，须由人工审阅并主动勾选后经规则编辑器确认保存，绝不自动生效。
                </p>
              </div>
            </div>
          </Modal.Header>

          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-sm">
            <div className="grid min-w-0 gap-3.5">
              <div className="grid grid-cols-1 gap-2.5 rounded-lg border border-separator bg-surface-secondary/50 p-3 sm:grid-cols-3">
                <ProSelect
                  label="非涉人数据源"
                  value={effectiveDatasetId}
                  options={eligibleDatasets.map((ds) => ({ value: ds.id, label: ds.name }))}
                  placeholder="选择非涉人数据集"
                  onChange={(val) => {
                    invalidateInFlight(true)
                    setDatasetId(val)
                    setColumn('')
                  }}
                  data-testid="rule-recommend-dataset-select"
                />
                <ProSelect
                  label="待标准化文本列"
                  value={effectiveColumn}
                  options={textColumns.map((col) => ({ value: col, label: col }))}
                  placeholder={textColumns.length ? '选择文本列' : '暂无可选非脱敏文本列'}
                  disabled={textColumns.length === 0}
                  onChange={(val) => {
                    invalidateInFlight(true)
                    setColumn(val)
                  }}
                  data-testid="rule-recommend-column-select"
                />
                <ProSelect
                  label="规范化风格"
                  value={mappingStyle}
                  options={[...STYLE_OPTIONS]}
                  onChange={(val) => {
                    invalidateInFlight(true)
                    setMappingStyle(val as RuleMappingRecommendRequestMappingStyle)
                  }}
                  data-testid="rule-recommend-style-select"
                />
                <div className="flex items-center justify-between gap-2 sm:col-span-3">
                  <span className="text-[11px] text-muted">
                    安全边界：涉人表、隐藏列、脱敏列与敏感字段自动拦截；外发仅含批准代号（D1/F1/V1..Vn）。
                  </span>
                  <Button
                    size="sm"
                    variant="primary"
                    isPending={loading}
                    isDisabled={loading || !effectiveDatasetId || !effectiveColumn}
                    data-testid="rule-recommend-submit-btn"
                    onPress={() => {
                      void handleRequestRecommend()
                    }}
                  >
                    <Sparkles className="size-3.5" aria-hidden="true" />
                    {loading ? '生成候选中…' : '生成推荐候选'}
                  </Button>
                </div>
              </div>

              {errorMessage && (
                <Alert status="danger" role="alert" data-testid="rule-recommend-error">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>无法生成推荐</Alert.Title>
                    <Alert.Description>{errorMessage}</Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {loading && (
                <div className="flex items-center justify-center gap-2 rounded-lg border border-separator py-8 text-xs text-muted">
                  <Spinner size="sm" />
                  <span>正在经核准模型网关分析脱敏唯一值样本…</span>
                </div>
              )}

              {validResult && !loading && (
                <div className="grid gap-3" data-testid="rule-recommend-results">
                  <Alert status="warning">
                    <Alert.Indicator />
                    <Alert.Content>
                      <Alert.Title>待人工审阅勾选（默认未选，不会自动保存）</Alert.Title>
                      <Alert.Description>
                        <div className="grid gap-1 text-xs">
                          <span>{validResult.sample_limitation}</span>
                          <div className="flex flex-wrap items-center gap-1.5 pt-0.5 text-[11px]">
                            <Chip size="sm" variant="soft" color="accent">
                              发送档位：{validResult.effective_model_access_level}
                            </Chip>
                            {validResult.used_model_name && (
                              <Chip size="sm" variant="soft">
                                核准模型：{validResult.used_model_name}
                                {validResult.used_attempt === 'fallback' ? '（备选切备）' : ''}
                              </Chip>
                            )}
                            <Chip size="sm" variant="soft" className="tabular-nums">
                              采样唯一值：{formatNumber(validResult.sampled_distinct_count)} 项
                            </Chip>
                          </div>
                        </div>
                      </Alert.Description>
                    </Alert.Content>
                  </Alert>

                  {allCandidates.length === 0 ? (
                    <p className="rounded-lg border border-dashed border-separator bg-surface-secondary/40 px-4 py-6 text-center text-xs text-muted">
                      模型未在当前样本中发现需要合并的同义或变体取值，您仍可在规则编辑器中手工配置。
                    </p>
                  ) : (
                    <div className="grid gap-2">
                      <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                        <span className="font-semibold text-foreground tabular-nums">
                          推荐映射候选（已人工勾选 {formatNumber(selectedCount)} / 共{' '}
                          {formatNumber(allCandidates.length)} 条）
                        </span>
                        <div className="flex items-center gap-1">
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-6 gap-1 px-2 text-xs"
                            data-testid="rule-recommend-select-all-btn"
                            onPress={() => {
                              setCheckedIds(allCandidates.map((c) => c.candidate_id))
                            }}
                          >
                            <CheckSquare className="size-3.5" aria-hidden="true" />
                            全选
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-6 gap-1 px-2 text-xs"
                            data-testid="rule-recommend-clear-all-btn"
                            onPress={() => {
                              setCheckedIds([])
                            }}
                          >
                            <Square className="size-3.5" aria-hidden="true" />
                            清空
                          </Button>
                        </div>
                      </div>

                      <ul className="grid gap-2" data-testid="rule-recommend-candidate-list">
                        {allCandidates.map((cand) => {
                          const isChecked = checkedIds.includes(cand.candidate_id)
                          const conf = CONFIDENCE_META[cand.confidence ?? 'medium']
                          return (
                            <li
                              key={cand.candidate_id}
                              className={`grid gap-1.5 rounded-lg border p-3 text-xs transition-colors ${
                                isChecked ? 'border-accent bg-accent-soft/20' : 'border-separator bg-surface'
                              }`}
                            >
                              <div className="flex flex-wrap items-start justify-between gap-2">
                                <div className="flex min-w-0 flex-1 items-start gap-2">
                                  <ProCheckbox
                                    aria-label={`勾选映射至 ${cand.target}`}
                                    data-testid={`rule-recommend-check-${cand.candidate_id}`}
                                    checked={isChecked}
                                    onChange={(selected) => {
                                      toggleCandidate(cand.candidate_id, selected)
                                    }}
                                  />
                                  <div className="grid min-w-0 gap-1">
                                    <div className="flex flex-wrap items-center gap-1.5">
                                      {cand.sources.map((src) => (
                                        <Chip key={src} size="sm" variant="soft">
                                          {src}
                                        </Chip>
                                      ))}
                                      <span className="text-muted">→</span>
                                      <Chip size="sm" variant="soft" color="accent" className="font-semibold">
                                        {cand.target}
                                      </Chip>
                                    </div>
                                    <p className="text-[11px] text-muted">{cand.rationale}</p>
                                  </div>
                                </div>
                                <div className="flex shrink-0 flex-wrap items-center gap-1">
                                  <Chip size="sm" variant="soft" color={conf.color}>
                                    {conf.label}
                                  </Chip>
                                  {cand.sample_count != null && (
                                    <Chip size="sm" variant="soft" className="tabular-nums">
                                      命中 {formatNumber(cand.sample_count)} 行
                                    </Chip>
                                  )}
                                </div>
                              </div>
                            </li>
                          )
                        })}
                      </ul>
                    </div>
                  )}
                </div>
              )}
            </div>
          </Modal.Body>

          <Modal.Footer className="shrink-0 flex-wrap justify-between gap-2">
            <Button variant="ghost" onPress={handleClose}>
              取消
            </Button>
            <div className="flex flex-wrap items-center gap-2">
              {canAppendToActive && activeRuleSet && (
                <Button
                  size="sm"
                  variant="outline"
                  isDisabled={loading || !validResult || selectedCount === 0}
                  data-testid="rule-recommend-load-publish-btn"
                  onPress={() => {
                    const entries = buildSelectedEntries()
                    if (entries.length === 0) return
                    onApplySelected(entries, 'publish')
                  }}
                >
                  载入「{activeRuleSet.name}」新版本草稿（{formatNumber(selectedCount)}）
                </Button>
              )}
              <Button
                size="sm"
                variant="primary"
                isDisabled={loading || !validResult || selectedCount === 0}
                data-testid="rule-recommend-load-create-btn"
                onPress={() => {
                  const entries = buildSelectedEntries()
                  if (entries.length === 0) return
                  onApplySelected(entries, 'create')
                }}
              >
                载入新建规则编辑器（{formatNumber(selectedCount)}）
              </Button>
            </div>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
