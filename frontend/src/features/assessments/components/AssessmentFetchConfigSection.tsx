import { Alert, Button, Card, CloseButton, Description, Label, TextArea } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Code2, Database, Eye, Info, RefreshCw, Save, ShieldCheck } from 'lucide-react'
import { useMemo, useState } from 'react'

import type { AssessmentSchemeFetchConfigResponse, AssessmentSchemeItem } from '@/api/generated/model'
import { ProChip, ProStatusDot } from '@/components/common/ProChip'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { AssessmentFetchPreviewModal } from '@/features/assessments/components/AssessmentFetchPreviewModal'
import { ASSESSMENT_FETCH_MONTH_PARAMETER } from '@/features/assessments/constants'
import {
  getGetAssessmentSchemeFetchConfigQueryKey,
  getGetAssessmentSchemeQueryKey,
  getListAssessmentSchemesQueryKey,
  useAssessmentSchemeFetchConfigQuery,
  useUpdateAssessmentSchemeFetchConfig,
} from '@/features/assessments/hooks'
import {
  extractAssessmentValidationFieldErrors,
  resolveAssessmentActionError,
} from '@/features/assessments/utils/assessment-helpers'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AssessmentFetchConfigSectionProps {
  scheme: AssessmentSchemeItem
  canManageScheme: boolean
  canReadDataSources: boolean
  dataSourceOptions: readonly ProSelectOption[]
  sessionManager?: SessionManager
  onSchemeUpdated?: () => void
}

interface FetchConfigFormBodyProps {
  scheme: AssessmentSchemeItem
  config: AssessmentSchemeFetchConfigResponse
  canEditFetch: boolean
  canReadDataSources: boolean
  dataSourceOptions: readonly ProSelectOption[]
  isFetching: boolean
  feedback: { status: 'success' | 'danger'; message: string } | null
  onFeedbackChange: (next: { status: 'success' | 'danger'; message: string } | null) => void
  onRefresh: () => void
  onSaved: () => void
}

const DEFAULT_SQL_PLACEHOLDER = `SELECT
    s.employee_no,
    s.department_code,
    s.sales_actual,
    s.sales_target
FROM monthly_sales s
WHERE s.effective_month = $effective_month
ORDER BY s.employee_no ASC`

const INPUT_TYPE_LABELS: Readonly<Record<string, string>> = {
  string: '文本',
  float: '数值',
  int: '整数',
  date: '日期',
}

function FetchConfigFormBody({
  scheme,
  config,
  canEditFetch,
  canReadDataSources,
  dataSourceOptions,
  isFetching,
  feedback,
  onFeedbackChange,
  onRefresh,
  onSaved,
}: FetchConfigFormBodyProps) {
  const queryClient = useQueryClient()
  const initialDataSourceId = config.effective_data_source_id ?? ''
  const initialSql = config.fetch_sql ?? ''

  const [dataSourceId, setDataSourceId] = useState<string>(initialDataSourceId)
  const [fetchSql, setFetchSql] = useState<string>(initialSql)
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({})
  const [previewOpen, setPreviewOpen] = useState(false)

  const updateMutation = useUpdateAssessmentSchemeFetchConfig()

  const effectiveOptions = useMemo<ProSelectOption[]>(() => {
    const base = dataSourceOptions.filter((opt) => opt.value !== '')
    if (
      dataSourceId &&
      !base.some((opt) => opt.value === dataSourceId) &&
      (config.data_source_name || config.data_source_code)
    ) {
      return [
        {
          value: dataSourceId,
          label: config.data_source_code
            ? `${config.data_source_name ?? config.data_source_code}（${config.data_source_code}）`
            : (config.data_source_name ?? dataSourceId),
        },
        ...base,
      ]
    }
    return base
  }, [config.data_source_code, config.data_source_name, dataSourceId, dataSourceOptions])

  const isDirty = useMemo(() => {
    const savedDs = config.data_source_id ?? ''
    const savedSql = (config.fetch_sql ?? '').trim()
    return dataSourceId !== savedDs || fetchSql.trim() !== savedSql
  }, [config.data_source_id, config.fetch_sql, dataSourceId, fetchSql])

  const monthParamName = config.month_parameter_name ?? ASSESSMENT_FETCH_MONTH_PARAMETER
  const requiredColumns = config.required_columns ?? []

  const handleInsertMonthParam = () => {
    setFieldErrors((prev) => {
      if (!prev.fetch_sql) return prev
      const next = { ...prev }
      delete next.fetch_sql
      return next
    })
    setFetchSql((prev) => {
      if (!prev.trim()) {
        return `SELECT employee_no\nFROM your_table\nWHERE effective_month = ${monthParamName}`
      }
      return `${prev}${prev.endsWith(' ') || prev.endsWith('\n') ? '' : ' '}${monthParamName}`
    })
  }

  const handleSave = async () => {
    onFeedbackChange(null)
    const nextErrors: Record<string, string> = {}
    if (!dataSourceId) {
      nextErrors.data_source_id = '请选择取数使用的只读业务数据源'
    }
    if (!fetchSql.trim()) {
      nextErrors.fetch_sql = '请填写只读取数 SQL'
    }
    if (Object.keys(nextErrors).length > 0) {
      setFieldErrors(nextErrors)
      return
    }
    setFieldErrors({})

    try {
      const res = await updateMutation.mutateAsync({
        schemeId: scheme.id,
        data: {
          expected_version: config.scheme_version,
          data_source_id: dataSourceId,
          fetch_sql: fetchSql.trim(),
        },
      })
      if (res.status === 200) {
        onFeedbackChange({
          status: 'success',
          message: `已保存考核方案「${scheme.name}」取数配置（版本号更新至 v${formatNumber(res.data.scheme_version)}）`,
        })
        await Promise.all([
          queryClient.invalidateQueries({ queryKey: getGetAssessmentSchemeFetchConfigQueryKey(scheme.id) }),
          queryClient.invalidateQueries({ queryKey: getGetAssessmentSchemeQueryKey(scheme.id) }),
          queryClient.invalidateQueries({ queryKey: getListAssessmentSchemesQueryKey() }),
        ])
        onSaved()
      }
    } catch (error) {
      const extracted = extractAssessmentValidationFieldErrors(error, ['data_source_id', 'fetch_sql'])
      if (Object.keys(extracted).length > 0) {
        setFieldErrors(extracted)
      }
      const resolved = resolveAssessmentActionError(error, {
        expectedVersion: config.scheme_version,
        context: 'fetch-config',
      })
      if (resolved) {
        onFeedbackChange({ status: 'danger', message: resolved.message })
        if (resolved.shouldRefresh) {
          onRefresh()
        }
      }
    }
  }

  const canOpenPreview = canEditFetch ? Boolean(dataSourceId && fetchSql.trim()) : config.configured

  return (
    <div className="flex flex-col gap-3">
      <Card className="rounded-lg border border-separator bg-surface p-4">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="flex min-w-0 flex-col gap-1">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-sm font-semibold text-foreground">方案取数配置</h2>
              <ProStatusDot
                tone={config.configured ? 'success' : 'warning'}
                label={config.configured ? '已配置' : '待配置'}
              />
              <ProChip tone="default" className="font-mono tabular-nums">
                v{formatNumber(config.scheme_version)}
              </ProChip>
              {isDirty && canEditFetch ? <ProChip tone="warning">有未保存修改</ProChip> : null}
            </div>
            <p className="text-xs text-muted">
              {config.updated_at
                ? `最近保存时间：${formatDateTime(config.updated_at)}`
                : '尚未保存取数配置；配置完成后可按月份预览取数结果，供月度正式计算自动取数。'}
            </p>
          </div>

          <div className="flex shrink-0 flex-wrap items-center gap-2">
            <Button type="button" size="sm" variant="outline" isPending={isFetching} onPress={onRefresh}>
              <RefreshCw className="size-3.5" aria-hidden="true" />
              刷新
            </Button>
            <Button
              type="button"
              size="sm"
              variant={canEditFetch ? 'outline' : 'primary'}
              isDisabled={!canOpenPreview}
              onPress={() => {
                setPreviewOpen(true)
              }}
            >
              <Eye className="size-3.5" aria-hidden="true" />
              预览取数
            </Button>
            {canEditFetch ? (
              <Button
                type="button"
                size="sm"
                variant="primary"
                isPending={updateMutation.isPending}
                onPress={() => {
                  void handleSave()
                }}
              >
                <Save className="size-3.5" aria-hidden="true" />
                保存取数配置
              </Button>
            ) : null}
          </div>
        </div>
      </Card>

      {!canEditFetch ? (
        <Alert status="accent">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>当前为只读视图</Alert.Title>
            <Alert.Description>
              修改方案取数配置需要同时具备「方案管理」权限及该方案的编辑权。
              {config.configured ? '你仍可点击「预览取数」按月份查看已保存配置的取数结果。' : ''}
            </Alert.Description>
          </Alert.Content>
        </Alert>
      ) : null}

      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭取数配置提示"
              onPress={() => {
                onFeedbackChange(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <div className="grid grid-cols-1 gap-3 lg:grid-cols-3">
        <Card className="rounded-lg border border-separator bg-surface p-4 lg:col-span-2">
          <div className="flex flex-col gap-4">
            <div className="flex flex-col gap-1.5">
              <div className="flex items-center justify-between gap-2">
                <Label htmlFor="scheme-fetch-data-source" className="text-sm font-medium text-foreground">
                  业务数据源
                  <span className="ml-0.5 text-danger" aria-hidden="true">
                    *
                  </span>
                </Label>
                {scheme.default_data_source_id && !config.configured ? (
                  <span className="text-xs text-muted">已默认带入方案默认数据源</span>
                ) : null}
              </div>

              {canEditFetch && canReadDataSources ? (
                <ProSelect
                  id="scheme-fetch-data-source"
                  aria-label="选择业务数据源"
                  placeholder="请选择已启用的只读业务数据源"
                  value={dataSourceId}
                  onChange={(next) => {
                    setDataSourceId(next)
                    setFieldErrors((prev) => {
                      if (!prev.data_source_id) return prev
                      const copy = { ...prev }
                      delete copy.data_source_id
                      return copy
                    })
                  }}
                  options={effectiveOptions}
                  isInvalid={Boolean(fieldErrors.data_source_id)}
                  errorMessage={fieldErrors.data_source_id}
                  disabled={updateMutation.isPending}
                />
              ) : (
                <div className="flex min-h-8 items-center gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-1.5 text-sm text-foreground">
                  <Database className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
                  <span>
                    {config.data_source_name
                      ? `${config.data_source_name}${config.data_source_code ? `（${config.data_source_code}）` : ''}`
                      : EMPTY_DISPLAY}
                  </span>
                </div>
              )}

              {canEditFetch && !canReadDataSources ? (
                <Description className="text-xs text-muted">
                  当前账号缺少业务数据源读取权限（assessment:data_source:read），仅可保留现有数据源。
                </Description>
              ) : null}
            </div>

            <div className="flex flex-col gap-1.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <Label htmlFor="scheme-fetch-sql" className="text-sm font-medium text-foreground">
                  只读取数 SQL
                  <span className="ml-0.5 text-danger" aria-hidden="true">
                    *
                  </span>
                </Label>
                {canEditFetch ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="h-6 px-2 text-xs text-link"
                    isDisabled={updateMutation.isPending}
                    onPress={handleInsertMonthParam}
                  >
                    <Code2 className="size-3.5" aria-hidden="true" />
                    插入 {monthParamName}
                  </Button>
                ) : null}
              </div>

              <TextArea
                id="scheme-fetch-sql"
                fullWidth
                rows={10}
                value={fetchSql}
                readOnly={!canEditFetch}
                disabled={updateMutation.isPending}
                aria-invalid={Boolean(fieldErrors.fetch_sql)}
                aria-describedby={
                  fieldErrors.fetch_sql ? 'scheme-fetch-sql-error scheme-fetch-sql-hint' : 'scheme-fetch-sql-hint'
                }
                placeholder={DEFAULT_SQL_PLACEHOLDER}
                className="min-h-[220px] rounded-md font-mono text-base leading-relaxed sm:text-xs"
                onChange={(event) => {
                  setFetchSql(event.target.value)
                  setFieldErrors((prev) => {
                    if (!prev.fetch_sql) return prev
                    const copy = { ...prev }
                    delete copy.fetch_sql
                    return copy
                  })
                }}
              />

              {fieldErrors.fetch_sql ? (
                <p id="scheme-fetch-sql-error" role="alert" className="text-xs leading-normal text-danger">
                  {fieldErrors.fetch_sql}
                </p>
              ) : null}

              <div
                id="scheme-fetch-sql-hint"
                className="flex flex-col gap-1.5 rounded-md border border-separator bg-surface-secondary p-3 text-xs leading-relaxed text-muted"
              >
                <div className="flex items-center gap-1.5 font-medium text-foreground">
                  <Info className="size-3.5 shrink-0 text-link" aria-hidden="true" />
                  <span>编写规范与安全约束</span>
                </div>
                <ul className="list-disc space-y-1 pl-4">
                  <li>
                    考核月份参数固定为{' '}
                    <code className="rounded-sm border border-separator bg-surface px-1 py-0.5 font-mono text-foreground">
                      {monthParamName}
                    </code>
                    ，运行时自动按 <code className="font-mono text-foreground">YYYY-MM</code>（例如{' '}
                    <code className="font-mono text-foreground">2026-10</code>）参数化绑定，不支持其他命名或位置参数。
                  </li>
                  <li>
                    仅允许单条只读 <code className="font-mono text-foreground">SELECT</code> /{' '}
                    <code className="font-mono text-foreground">WITH</code>{' '}
                    查询，系统会自动拦截写入语句、多语句与非白名单表访问。
                  </li>
                  <li>
                    结果应为“每员工一行”的宽表；修改取数配置仅影响后续预览与新发起的计算批次，不会改动历史计算结果。
                  </li>
                </ul>
              </div>
            </div>
          </div>
        </Card>

        <Card className="rounded-lg border border-separator bg-surface p-4">
          <div className="flex flex-col gap-3">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <ShieldCheck className="size-4 text-link" aria-hidden="true" />
                <h3 className="text-sm font-semibold text-foreground">必填返回列核对</h3>
              </div>
              <ProChip tone="default" className="tabular-nums">
                {formatNumber(requiredColumns.length)} 列
              </ProChip>
            </div>

            <div className="rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs leading-relaxed text-muted">
              {config.latest_published_effective_month && config.latest_published_version_no ? (
                <span>
                  依据最新已发布公式{' '}
                  <strong className="font-medium text-foreground tabular-nums">
                    {config.latest_published_effective_month} · v{formatNumber(config.latest_published_version_no)}
                  </strong>{' '}
                  的输入声明，预览与正式计算均要求取数 SQL 返回以下全部列。
                </span>
              ) : (
                <span>
                  当前方案尚未发布公式版本，取数预览将先校验默认员工工号列{' '}
                  <code className="font-mono text-foreground">{config.key_column ?? 'employee_no'}</code>。
                </span>
              )}
            </div>

            <div className="flex flex-col divide-y divide-separator rounded-md border border-separator">
              {requiredColumns.map((col) => (
                <div key={col.column_name} className="flex items-center justify-between gap-2 px-3 py-2">
                  <div className="flex min-w-0 flex-col gap-0.5">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <code className="truncate font-mono text-xs font-medium text-foreground">{col.column_name}</code>
                      {col.is_key_column ? <ProChip tone="accent">工号主键</ProChip> : null}
                    </div>
                    <span className="truncate text-xs text-muted">{col.label}</span>
                  </div>
                  <ProChip tone="default" className="shrink-0">
                    {INPUT_TYPE_LABELS[col.data_type] ?? col.data_type}
                  </ProChip>
                </div>
              ))}
            </div>
          </div>
        </Card>
      </div>

      <AssessmentFetchPreviewModal
        isOpen={previewOpen}
        schemeId={scheme.id}
        schemeName={scheme.name}
        defaultMonth={config.latest_published_effective_month ?? null}
        canOverrideDraft={canEditFetch}
        isDraftDirty={isDirty || !config.configured}
        draftDataSourceId={dataSourceId}
        draftFetchSql={fetchSql}
        onClose={() => {
          setPreviewOpen(false)
        }}
      />
    </div>
  )
}

export function AssessmentFetchConfigSection({
  scheme,
  canManageScheme,
  canReadDataSources,
  dataSourceOptions,
  sessionManager = defaultSessionManager,
  onSchemeUpdated,
}: AssessmentFetchConfigSectionProps) {
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)
  const fetchConfigQuery = useAssessmentSchemeFetchConfigQuery(scheme.id, sessionManager)
  const config = fetchConfigQuery.data?.status === 200 ? fetchConfigQuery.data.data : null

  if (fetchConfigQuery.isPending) {
    return (
      <Card className="rounded-lg border border-separator bg-surface p-8">
        <div role="status" className="text-center text-sm text-muted">
          正在加载方案取数配置…
        </div>
      </Card>
    )
  }

  if (fetchConfigQuery.isError || !config) {
    const resolved = resolveAssessmentActionError(fetchConfigQuery.error, { context: 'fetch-config' })
    return (
      <Card className="rounded-lg border border-separator bg-surface p-6">
        <div role="alert" className="flex flex-col items-start gap-3">
          <Alert status="danger" className="w-full">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{resolved?.message ?? '加载方案取数配置失败，请重试'}</Alert.Title>
            </Alert.Content>
          </Alert>
          <Button
            type="button"
            size="sm"
            variant="outline"
            onPress={() => {
              void fetchConfigQuery.refetch()
            }}
          >
            重新加载
          </Button>
        </div>
      </Card>
    )
  }

  const canEditFetch = canManageScheme && config.can_edit

  return (
    <FetchConfigFormBody
      key={`${config.scheme_id}:${String(config.scheme_version)}:${config.effective_data_source_id ?? ''}`}
      scheme={scheme}
      config={config}
      canEditFetch={canEditFetch}
      canReadDataSources={canReadDataSources}
      dataSourceOptions={dataSourceOptions}
      isFetching={fetchConfigQuery.isFetching}
      feedback={feedback}
      onFeedbackChange={setFeedback}
      onRefresh={() => {
        void fetchConfigQuery.refetch()
      }}
      onSaved={() => {
        onSchemeUpdated?.()
      }}
    />
  )
}
