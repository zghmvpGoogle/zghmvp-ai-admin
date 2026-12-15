/**
 * 三期受控高级分析算子专属配置表单（P3-06 / #353，ADR 0024 Q31）：
 * - MlClusterNodeEditor：确定性 K-Means++ 聚类分群（ml_cluster）
 * - MlSupervisedNodeEditor：受控 Ridge/OLS 回归与 L2 逻辑回归二分类（ml_supervised）
 * - AnomalyDetectNodeEditor：纯 Polars 向量化异常检测（anomaly_detect）
 * - TsForecastNodeEditor：移动平均与 Holt 线性平滑时间序列预测（ts_forecast）
 * - AssociationRulesNodeEditor：Apriori 关联规则挖掘（association_rules）
 *
 * 所有算子均强制展示涉人明细拒绝、群体/汇总评估与预测/方法局限提示，严禁地理/地图字段。
 */

import { Button, Chip, Input, InputGroup } from '@heroui/react'
import { Search, ShieldAlert, X } from 'lucide-react'
import { useMemo, useState } from 'react'

import type {
  AnomalyDetectConfig,
  AnomalyDetectConfigMethod,
  AnomalyDetectNode,
  AssociationRulesConfig,
  AssociationRulesNode,
  MlClusterConfig,
  MlClusterNode,
  MlSupervisedConfig,
  MlSupervisedConfigTaskKind,
  MlSupervisedNode,
  TsForecastConfig,
  TsForecastConfigMethod,
  TsForecastNode,
} from '@/api/generated/model'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect } from '@/components/common/ProSelect'
import { formatNumber } from '@/lib/format'
import type { Step, Structure } from './model'

export type Phase3MlNode = MlClusterNode | MlSupervisedNode | AnomalyDetectNode | TsForecastNode | AssociationRulesNode

export function isPhase3MlNode(node: Step | undefined | null): node is Phase3MlNode {
  return (
    node?.type === 'ml_cluster' ||
    node?.type === 'ml_supervised' ||
    node?.type === 'anomaly_detect' ||
    node?.type === 'ts_forecast' ||
    node?.type === 'association_rules'
  )
}

const RESERVED_COLUMN_NAMES = new Set(['suppressed', 'persons'])

const SUPERVISED_TASK_OPTIONS: ReadonlyArray<{ value: MlSupervisedConfigTaskKind; label: string }> = [
  { value: 'regression', label: '线性 / 岭回归（Ridge / OLS）' },
  { value: 'binary_classification', label: 'L2 逻辑回归二分类' },
]

const ANOMALY_METHOD_OPTIONS: ReadonlyArray<{ value: AnomalyDetectConfigMethod; label: string }> = [
  { value: 'mad_z', label: '稳健中位数绝对偏差（MAD Z-Score）' },
  { value: 'zscore', label: '均值标准差（Z-Score）' },
  { value: 'iqr', label: '四分位距（IQR）' },
]

const FORECAST_METHOD_OPTIONS: ReadonlyArray<{ value: TsForecastConfigMethod; label: string }> = [
  { value: 'holt_linear', label: 'Holt 线性趋势指数平滑' },
  { value: 'moving_avg', label: '移动平均外推' },
]

function ControlledMlGuardrailNotice({ operatorNote }: { operatorNote: string }) {
  return (
    <div
      role="note"
      data-testid="phase3-ml-guardrail-notice"
      className="grid gap-1 rounded-md border border-warning-border bg-warning-soft/50 p-2.5 text-[11px] leading-relaxed text-warning-soft-foreground"
    >
      <div className="flex items-center gap-1.5 font-semibold">
        <ShieldAlert className="size-3.5 shrink-0" aria-hidden="true" />
        <span>受控高级分析与合规约束</span>
      </div>
      <p>自动拒绝涉人明细键及已保护涉人汇总输入；仅输出群体/汇总级模型评估与局限提示，不作为绝对事实或因果结论。</p>
      <p className="opacity-90">{operatorNote}</p>
    </div>
  )
}

function ColumnMultiCheckPicker({
  label,
  choices,
  selected,
  maxItems,
  required = false,
  readOnly,
  emptyHint = '上游暂无可选列',
  testId,
  onChange,
}: {
  label: string
  choices: readonly string[]
  selected: readonly string[]
  maxItems: number
  required?: boolean
  readOnly: boolean
  emptyHint?: string
  testId?: string
  onChange: (next: string[]) => void
}) {
  const [query, setQuery] = useState('')
  const mergedChoices = useMemo(() => {
    const stale = selected.filter((col) => !choices.includes(col))
    return [...choices, ...stale]
  }, [choices, selected])

  const needle = query.trim().toLowerCase()
  const visible = needle ? mergedChoices.filter((c) => c.toLowerCase().includes(needle)) : mergedChoices
  const showSearch = mergedChoices.length >= 6

  return (
    <div className="grid gap-1.5" data-testid={testId}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-medium text-foreground">
          {label}
          <span className="ms-1 text-[11px] font-normal text-muted tabular-nums">
            （已选 {formatNumber(selected.length)} / 上限 {formatNumber(maxItems)}）
          </span>
        </span>
        {!readOnly && selected.length > 0 && !required && (
          <Button
            size="sm"
            variant="ghost"
            className="h-5 px-1.5 text-[11px]"
            onPress={() => {
              onChange([])
            }}
          >
            清空
          </Button>
        )}
      </div>

      {showSearch && (
        <InputGroup className="h-7">
          <InputGroup.Prefix className="border-e-0 pe-1 text-muted">
            <Search size={12} aria-hidden />
          </InputGroup.Prefix>
          <InputGroup.Input
            aria-label={`搜索${label}`}
            placeholder="搜索列名…"
            className="min-w-0 flex-1 text-xs"
            value={query}
            onChange={(e) => {
              setQuery(e.target.value)
            }}
          />
          {query && (
            <InputGroup.Suffix className="border-s-0 ps-0">
              <Button
                size="sm"
                variant="ghost"
                isIconOnly
                className="size-5 min-w-5"
                aria-label="清空列搜索"
                onPress={() => {
                  setQuery('')
                }}
              >
                <X size={11} aria-hidden />
              </Button>
            </InputGroup.Suffix>
          )}
        </InputGroup>
      )}

      <div className="flex max-h-36 flex-wrap gap-x-3 gap-y-1.5 overflow-y-auto overscroll-contain rounded-md border border-separator/80 bg-surface-secondary/30 p-2">
        {visible.length === 0 ? (
          <span className="text-[11px] text-muted">{needle ? '无匹配列' : emptyHint}</span>
        ) : (
          visible.map((col) => {
            const isChecked = selected.includes(col)
            const isStale = !choices.includes(col)
            const reachedLimit = !isChecked && selected.length >= maxItems
            return (
              <ProCheckbox
                key={col}
                label={isStale ? `${col}（上游已移除）` : col}
                disabled={readOnly || reachedLimit}
                checked={isChecked}
                className="break-all"
                onChange={(checked) => {
                  if (checked) {
                    if (selected.length >= maxItems) return
                    onChange([...selected, col])
                  } else {
                    onChange(selected.filter((item) => item !== col))
                  }
                }}
              />
            )
          })
        )}
      </div>

      {required && selected.length === 0 && (
        <p role="alert" className="text-[11px] text-danger">
          请至少选择 1 个有效字段列。
        </p>
      )}
    </div>
  )
}

function buildColumnOptions(columns: readonly string[], current?: string | null) {
  const options = columns.map((col) => ({ value: col, label: col }))
  if (current && !columns.includes(current)) {
    options.unshift({ value: current, label: `${current}（上游已移除）` })
  }
  return options
}

export interface MlClusterNodeEditorProps {
  config: MlClusterConfig
  upstream: Structure
  readOnly: boolean
  onChange: (next: MlClusterConfig) => void
}

export function MlClusterNodeEditor({ config, upstream, readOnly, onChange }: MlClusterNodeEditorProps) {
  const measureChoices = upstream.measures.length > 0 ? upstream.measures : upstream.columns
  const outCol = config.output_column?.trim() || 'cluster_id'
  const distCol = outCol === 'cluster_id' ? 'centroid_distance' : `${outCol}_centroid_distance`
  const reservedConflict = RESERVED_COLUMN_NAMES.has(outCol)

  return (
    <div className="grid min-w-0 gap-3 text-xs" data-testid="ml-cluster-editor">
      <ControlledMlGuardrailNotice operatorNote="确定性 K-Means++ 聚类假设特征空间簇近似球形且对异常值与预设簇数 k 敏感，结果附轮廓系数评估与局限提示。" />

      <ColumnMultiCheckPicker
        label="聚类特征列（数值度量）"
        choices={measureChoices}
        selected={config.feature_columns}
        maxItems={16}
        required
        readOnly={readOnly}
        emptyHint="上游暂无可用数值度量列"
        testId="ml-cluster-features-picker"
        onChange={(feature_columns) => {
          onChange({ ...config, feature_columns })
        }}
      />

      <div className="grid grid-cols-2 gap-2">
        <ProNumberInput
          label="聚类簇数（k）"
          size="sm"
          min={2}
          max={12}
          step={1}
          disabled={readOnly}
          value={config.k ?? 3}
          data-testid="ml-cluster-k-input"
          onChange={(val) => {
            if (val != null) onChange({ ...config, k: Math.max(2, Math.min(12, Math.round(val))) })
          }}
        />
        <ProNumberInput
          label="最大迭代轮数"
          size="sm"
          min={1}
          max={200}
          step={1}
          disabled={readOnly}
          value={config.max_iter ?? 50}
          onChange={(val) => {
            if (val != null) onChange({ ...config, max_iter: Math.max(1, Math.min(200, Math.round(val))) })
          }}
        />
      </div>

      <ProCheckbox
        label="Z-Score 特征标准化"
        description="按特征均值与标准差归一化，避免大数值量纲主导聚类结果"
        disabled={readOnly}
        checked={config.standardize !== false}
        data-testid="ml-cluster-standardize-checkbox"
        onChange={(standardize) => {
          onChange({ ...config, standardize })
        }}
      />

      <div className="grid grid-cols-2 gap-2">
        <ProNumberInput
          label="确定性随机种子"
          size="sm"
          min={0}
          max={2_147_483_647}
          step={1}
          disabled={readOnly}
          value={config.seed ?? 42}
          onChange={(val) => {
            if (val != null) onChange({ ...config, seed: Math.max(0, Math.round(val)) })
          }}
        />
        <label className="grid gap-1">
          <span className="font-medium text-foreground">聚类编号输出列</span>
          <Input
            aria-label="聚类编号输出列"
            maxLength={63}
            disabled={readOnly}
            value={config.output_column ?? 'cluster_id'}
            onChange={(e) => {
              onChange({ ...config, output_column: e.target.value.trim() || 'cluster_id' })
            }}
          />
        </label>
      </div>

      {reservedConflict && (
        <p role="alert" className="text-[11px] text-danger">
          聚类输出列名与系统保留字（suppressed / persons）冲突，请修改。
        </p>
      )}

      <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted">
        <span>新增输出列：</span>
        <Chip size="sm" variant="soft" className="font-mono">
          {outCol}
        </Chip>
        <Chip size="sm" variant="soft" className="font-mono">
          {distCol}
        </Chip>
      </div>
    </div>
  )
}

export interface MlSupervisedNodeEditorProps {
  config: MlSupervisedConfig
  upstream: Structure
  readOnly: boolean
  onChange: (next: MlSupervisedConfig) => void
}

export function MlSupervisedNodeEditor({ config, upstream, readOnly, onChange }: MlSupervisedNodeEditorProps) {
  const measureChoices = upstream.measures.length > 0 ? upstream.measures : upstream.columns
  const targetPool = config.task_kind === 'binary_classification' ? upstream.columns : measureChoices
  const targetOptions = useMemo(
    () => buildColumnOptions(targetPool, config.target_column),
    [targetPool, config.target_column],
  )
  const featureChoices = useMemo(
    () => measureChoices.filter((col) => col !== config.target_column),
    [measureChoices, config.target_column],
  )
  const predCol = config.prediction_column?.trim() || 'predicted_value'
  const auxCol =
    config.task_kind === 'regression'
      ? predCol === 'predicted_value'
        ? 'residual'
        : `${predCol}_residual`
      : predCol === 'predicted_value'
        ? 'predicted_probability'
        : `${predCol}_probability`
  const leakageConflict = config.feature_columns.includes(config.target_column)
  const reservedConflict = RESERVED_COLUMN_NAMES.has(predCol)

  return (
    <div className="grid min-w-0 gap-3 text-xs" data-testid="ml-supervised-editor">
      <ControlledMlGuardrailNotice operatorNote="受控线性/逻辑回归输出留出集评估指标与置换特征重要性；预测相关性不代表因果关系，目标列自动与特征列隔离。" />

      <ProSelect
        label="建模任务类型"
        size="sm"
        disabled={readOnly}
        value={config.task_kind}
        options={SUPERVISED_TASK_OPTIONS}
        data-testid="ml-supervised-task-kind-select"
        onChange={(nextKind) => {
          if (nextKind === 'regression' || nextKind === 'binary_classification') {
            onChange({ ...config, task_kind: nextKind })
          }
        }}
      />

      <ProSelect
        label="目标列（因变量）"
        description={
          config.task_kind === 'binary_classification'
            ? '二分类任务仅接受 0/1 数值列或布尔值列'
            : '回归任务需连续数值度量列'
        }
        size="sm"
        searchable
        disabled={readOnly}
        value={config.target_column}
        options={targetOptions}
        data-testid="ml-supervised-target-select"
        onChange={(target_column) => {
          const nextFeatures = config.feature_columns.filter((c) => c !== target_column)
          onChange({ ...config, target_column, feature_columns: nextFeatures })
        }}
      />

      <ColumnMultiCheckPicker
        label="特征列（自变量）"
        choices={featureChoices}
        selected={config.feature_columns}
        maxItems={32}
        required
        readOnly={readOnly}
        emptyHint="除目标列外暂无可用数值度量列"
        testId="ml-supervised-features-picker"
        onChange={(feature_columns) => {
          onChange({ ...config, feature_columns })
        }}
      />

      {leakageConflict && (
        <p role="alert" className="text-[11px] text-danger">
          目标列不能同时出现在特征列中，请移除重叠字段以避免数据泄漏。
        </p>
      )}

      <div className="grid grid-cols-2 gap-2">
        <ProNumberInput
          label="L2 正则化系数"
          size="sm"
          min={0}
          max={10_000}
          step={0.01}
          formatOptions={{ maximumFractionDigits: 6, useGrouping: false }}
          disabled={readOnly}
          value={config.regularization ?? 0.0001}
          onChange={(val) => {
            if (val != null) onChange({ ...config, regularization: Math.max(0, Math.min(10_000, val)) })
          }}
        />
        <ProNumberInput
          label="留出测试集比例"
          size="sm"
          min={0.05}
          max={0.5}
          step={0.05}
          formatOptions={{ maximumFractionDigits: 2, useGrouping: false }}
          disabled={readOnly}
          value={config.test_ratio ?? 0.2}
          data-testid="ml-supervised-test-ratio-input"
          onChange={(val) => {
            if (val != null) onChange({ ...config, test_ratio: Math.max(0.05, Math.min(0.5, val)) })
          }}
        />
      </div>

      <div className="grid grid-cols-2 gap-2">
        <ProNumberInput
          label="确定性随机种子"
          size="sm"
          min={0}
          max={2_147_483_647}
          step={1}
          disabled={readOnly}
          value={config.seed ?? 42}
          onChange={(val) => {
            if (val != null) onChange({ ...config, seed: Math.max(0, Math.round(val)) })
          }}
        />
        <label className="grid gap-1">
          <span className="font-medium text-foreground">预测值输出列</span>
          <Input
            aria-label="预测值输出列"
            maxLength={63}
            disabled={readOnly}
            value={config.prediction_column ?? 'predicted_value'}
            onChange={(e) => {
              onChange({ ...config, prediction_column: e.target.value.trim() || 'predicted_value' })
            }}
          />
        </label>
      </div>

      {reservedConflict && (
        <p role="alert" className="text-[11px] text-danger">
          预测输出列名与系统保留字冲突，请修改。
        </p>
      )}

      <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted">
        <span>新增输出列：</span>
        <Chip size="sm" variant="soft" className="font-mono">
          {predCol}
        </Chip>
        <Chip size="sm" variant="soft" className="font-mono">
          {auxCol}
        </Chip>
      </div>
    </div>
  )
}

export interface AnomalyDetectNodeEditorProps {
  config: AnomalyDetectConfig
  upstream: Structure
  readOnly: boolean
  onChange: (next: AnomalyDetectConfig) => void
}

export function AnomalyDetectNodeEditor({ config, upstream, readOnly, onChange }: AnomalyDetectNodeEditorProps) {
  const measureChoices = upstream.measures.length > 0 ? upstream.measures : upstream.columns
  const valueOptions = useMemo(
    () => buildColumnOptions(measureChoices, config.value_column),
    [measureChoices, config.value_column],
  )
  const scoreCol = config.output_score_column?.trim() || 'anomaly_score'
  const flagCol = config.output_flag_column?.trim() || 'is_anomaly'
  const sameOutputCol = scoreCol === flagCol
  const reservedConflict = RESERVED_COLUMN_NAMES.has(scoreCol) || RESERVED_COLUMN_NAMES.has(flagCol)

  return (
    <div className="grid min-w-0 gap-3 text-xs" data-testid="anomaly-detect-editor">
      <ControlledMlGuardrailNotice operatorNote="统计异常检测仅识别数值分布极端点，不等同于业务差错或舞弊，处置前须结合业务背景核查。" />

      <ProSelect
        label="检测数值列"
        size="sm"
        searchable
        disabled={readOnly}
        value={config.value_column}
        options={valueOptions}
        data-testid="anomaly-value-column-select"
        onChange={(value_column) => {
          onChange({ ...config, value_column })
        }}
      />

      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
        <ProSelect
          label="异常检测算法"
          size="sm"
          disabled={readOnly}
          value={config.method ?? 'mad_z'}
          options={ANOMALY_METHOD_OPTIONS}
          data-testid="anomaly-method-select"
          onChange={(nextMethod) => {
            if (nextMethod === 'iqr' || nextMethod === 'zscore' || nextMethod === 'mad_z') {
              onChange({ ...config, method: nextMethod })
            }
          }}
        />
        <ProNumberInput
          label="异常判定阈值"
          size="sm"
          min={0.1}
          max={100}
          step={0.1}
          formatOptions={{ maximumFractionDigits: 2, useGrouping: false }}
          disabled={readOnly}
          value={config.threshold ?? 3}
          data-testid="anomaly-threshold-input"
          onChange={(val) => {
            if (val != null && val > 0) onChange({ ...config, threshold: Math.min(100, val) })
          }}
        />
      </div>
      <p className="text-[11px] text-muted">高于该阈值标记为异常（MAD / Z-Score 常用 3.0，IQR 常用 1.5）。</p>

      <ColumnMultiCheckPicker
        label="可选分组维度"
        choices={upstream.dimensions}
        selected={config.group_by ?? []}
        maxItems={8}
        readOnly={readOnly}
        emptyHint="上游暂无维度列，将执行全表检测"
        onChange={(group_by) => {
          onChange({ ...config, group_by })
        }}
      />

      <div className="grid grid-cols-2 gap-2">
        <label className="grid gap-1">
          <span className="font-medium text-foreground">异常分值输出列</span>
          <Input
            aria-label="异常分值输出列"
            maxLength={63}
            disabled={readOnly}
            value={config.output_score_column ?? 'anomaly_score'}
            onChange={(e) => {
              onChange({ ...config, output_score_column: e.target.value.trim() || 'anomaly_score' })
            }}
          />
        </label>
        <label className="grid gap-1">
          <span className="font-medium text-foreground">异常标记输出列</span>
          <Input
            aria-label="异常标记输出列"
            maxLength={63}
            disabled={readOnly}
            value={config.output_flag_column ?? 'is_anomaly'}
            onChange={(e) => {
              onChange({ ...config, output_flag_column: e.target.value.trim() || 'is_anomaly' })
            }}
          />
        </label>
      </div>

      {sameOutputCol && (
        <p role="alert" className="text-[11px] text-danger">
          异常分值列与异常标记列不能同名。
        </p>
      )}
      {reservedConflict && (
        <p role="alert" className="text-[11px] text-danger">
          异常检测输出列名与系统保留字冲突，请修改。
        </p>
      )}
    </div>
  )
}

export interface TsForecastNodeEditorProps {
  config: TsForecastConfig
  upstream: Structure
  readOnly: boolean
  onChange: (next: TsForecastConfig) => void
}

export function TsForecastNodeEditor({ config, upstream, readOnly, onChange }: TsForecastNodeEditorProps) {
  const method = config.method ?? 'holt_linear'
  const measureChoices = upstream.measures.length > 0 ? upstream.measures : upstream.columns
  const timeOptions = useMemo(
    () => buildColumnOptions(upstream.columns, config.time_column),
    [upstream.columns, config.time_column],
  )
  const valueOptions = useMemo(
    () =>
      buildColumnOptions(
        measureChoices.filter((c) => c !== config.time_column),
        config.value_column,
      ),
    [measureChoices, config.time_column, config.value_column],
  )
  const groupChoices = useMemo(
    () => upstream.dimensions.filter((d) => d !== config.time_column && d !== config.value_column),
    [upstream.dimensions, config.time_column, config.value_column],
  )
  const sameTimeAndValue = Boolean(config.time_column && config.time_column === config.value_column)

  return (
    <div className="grid min-w-0 gap-3 text-xs" data-testid="ts-forecast-editor">
      <ControlledMlGuardrailNotice operatorNote="时间序列预测基于历史水平与线性趋势外推并附回测误差与预测区间，无法预知突发外生冲击，仅供参考。" />

      <ProSelect
        label="时间周期列"
        description="支持日期、时间戳、递增期数或标准周期文本（如 2026-01 / 2026Q1）"
        size="sm"
        searchable
        disabled={readOnly}
        value={config.time_column}
        options={timeOptions}
        data-testid="ts-forecast-time-select"
        onChange={(time_column) => {
          const nextGroupBy = (config.group_by ?? []).filter((g) => g !== time_column)
          onChange({ ...config, time_column, group_by: nextGroupBy })
        }}
      />

      <ProSelect
        label="预测数值列"
        size="sm"
        searchable
        disabled={readOnly}
        value={config.value_column}
        options={valueOptions}
        data-testid="ts-forecast-value-select"
        onChange={(value_column) => {
          const nextGroupBy = (config.group_by ?? []).filter((g) => g !== value_column)
          onChange({ ...config, value_column, group_by: nextGroupBy })
        }}
      />

      {sameTimeAndValue && (
        <p role="alert" className="text-[11px] text-danger">
          时间周期列与预测数值列不能相同。
        </p>
      )}

      <ColumnMultiCheckPicker
        label="可选分组维度"
        choices={groupChoices}
        selected={config.group_by ?? []}
        maxItems={6}
        readOnly={readOnly}
        emptyHint="上游暂无可分组维度，将按单序列预测"
        onChange={(group_by) => {
          onChange({ ...config, group_by })
        }}
      />

      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
        <ProSelect
          label="预测方法"
          size="sm"
          disabled={readOnly}
          value={method}
          options={FORECAST_METHOD_OPTIONS}
          data-testid="ts-forecast-method-select"
          onChange={(nextMethod) => {
            if (nextMethod === 'moving_avg' || nextMethod === 'holt_linear') {
              onChange({ ...config, method: nextMethod })
            }
          }}
        />
        <ProNumberInput
          label="预测步长（期数）"
          size="sm"
          min={1}
          max={36}
          step={1}
          disabled={readOnly}
          value={config.horizon ?? 3}
          data-testid="ts-forecast-horizon-input"
          onChange={(val) => {
            if (val != null) onChange({ ...config, horizon: Math.max(1, Math.min(36, Math.round(val))) })
          }}
        />
      </div>

      {method === 'moving_avg' ? (
        <ProNumberInput
          label="移动平均窗口"
          size="sm"
          min={2}
          max={60}
          step={1}
          disabled={readOnly}
          value={config.window ?? 3}
          data-testid="ts-forecast-window-input"
          onChange={(val) => {
            if (val != null) onChange({ ...config, window: Math.max(2, Math.min(60, Math.round(val))) })
          }}
        />
      ) : (
        <div className="grid grid-cols-2 gap-2">
          <ProNumberInput
            label="水平平滑系数（alpha）"
            size="sm"
            min={0.01}
            max={0.99}
            step={0.05}
            formatOptions={{ maximumFractionDigits: 3, useGrouping: false }}
            disabled={readOnly}
            value={config.alpha ?? 0.4}
            onChange={(val) => {
              if (val != null && val > 0 && val < 1) onChange({ ...config, alpha: val })
            }}
          />
          <ProNumberInput
            label="趋势平滑系数（beta）"
            size="sm"
            min={0}
            max={0.99}
            step={0.05}
            formatOptions={{ maximumFractionDigits: 3, useGrouping: false }}
            disabled={readOnly}
            value={config.beta ?? 0.2}
            onChange={(val) => {
              if (val != null && val >= 0 && val < 1) onChange({ ...config, beta: val })
            }}
          />
        </div>
      )}

      <ProNumberInput
        label="预测区间置信水平"
        size="sm"
        min={0.5}
        max={0.999}
        step={0.01}
        formatOptions={{ maximumFractionDigits: 3, useGrouping: false }}
        disabled={readOnly}
        value={config.confidence_level ?? 0.95}
        onChange={(val) => {
          if (val != null) onChange({ ...config, confidence_level: Math.max(0.5, Math.min(0.999, val)) })
        }}
      />

      <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted">
        <span>预测输出列：</span>
        <Chip size="sm" variant="soft" className="font-mono">
          record_kind
        </Chip>
        <Chip size="sm" variant="soft" className="font-mono">
          forecast_lower
        </Chip>
        <Chip size="sm" variant="soft" className="font-mono">
          forecast_upper
        </Chip>
      </div>
    </div>
  )
}

export interface AssociationRulesNodeEditorProps {
  config: AssociationRulesConfig
  upstream: Structure
  readOnly: boolean
  onChange: (next: AssociationRulesConfig) => void
}

export function AssociationRulesNodeEditor({ config, upstream, readOnly, onChange }: AssociationRulesNodeEditorProps) {
  const dimPool = upstream.dimensions.length > 0 ? upstream.dimensions : upstream.columns
  const txOptions = useMemo(
    () => buildColumnOptions(dimPool, config.transaction_column),
    [dimPool, config.transaction_column],
  )
  const itemOptions = useMemo(() => buildColumnOptions(dimPool, config.item_column), [dimPool, config.item_column])
  const sameColumns = Boolean(config.transaction_column && config.transaction_column === config.item_column)

  return (
    <div className="grid min-w-0 gap-3 text-xs" data-testid="association-rules-editor">
      <ControlledMlGuardrailNotice operatorNote="Apriori 仅度量事务内共现统计（支持度、置信度、提升度），显式输出非因果局限提示，不能直接推导因果驱动。" />

      <ProSelect
        label="事务/订单标识列"
        size="sm"
        searchable
        disabled={readOnly}
        value={config.transaction_column}
        options={txOptions}
        data-testid="assoc-transaction-select"
        onChange={(transaction_column) => {
          onChange({ ...config, transaction_column })
        }}
      />

      <ProSelect
        label="商品/项标识列"
        size="sm"
        searchable
        disabled={readOnly}
        value={config.item_column}
        options={itemOptions}
        data-testid="assoc-item-select"
        onChange={(item_column) => {
          onChange({ ...config, item_column })
        }}
      />

      {sameColumns && (
        <p role="alert" className="text-[11px] text-danger">
          事务/订单标识列与商品/项标识列不能相同。
        </p>
      )}

      <div className="grid grid-cols-2 gap-2">
        <ProNumberInput
          label="最小支持度"
          size="sm"
          min={0.001}
          max={1}
          step={0.01}
          formatOptions={{ maximumFractionDigits: 4, useGrouping: false }}
          disabled={readOnly}
          value={config.min_support ?? 0.05}
          data-testid="assoc-min-support-input"
          onChange={(val) => {
            if (val != null && val > 0) onChange({ ...config, min_support: Math.min(1, val) })
          }}
        />
        <ProNumberInput
          label="最小置信度"
          size="sm"
          min={0.01}
          max={1}
          step={0.05}
          formatOptions={{ maximumFractionDigits: 4, useGrouping: false }}
          disabled={readOnly}
          value={config.min_confidence ?? 0.3}
          onChange={(val) => {
            if (val != null && val > 0) onChange({ ...config, min_confidence: Math.min(1, val) })
          }}
        />
      </div>

      <div className="grid grid-cols-2 gap-2">
        <ProNumberInput
          label="最小提升度"
          size="sm"
          min={0}
          max={1000}
          step={0.1}
          formatOptions={{ maximumFractionDigits: 2, useGrouping: false }}
          disabled={readOnly}
          value={config.min_lift ?? 1}
          onChange={(val) => {
            if (val != null) onChange({ ...config, min_lift: Math.max(0, Math.min(1000, val)) })
          }}
        />
        <ProNumberInput
          label="最大输出规则数"
          size="sm"
          min={1}
          max={500}
          step={1}
          disabled={readOnly}
          value={config.max_rules ?? 50}
          onChange={(val) => {
            if (val != null) onChange({ ...config, max_rules: Math.max(1, Math.min(500, Math.round(val))) })
          }}
        />
      </div>

      <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted">
        <span>规则表输出列：</span>
        {['antecedent', 'consequent', 'support', 'confidence', 'lift', 'pair_count'].map((col) => (
          <Chip key={col} size="sm" variant="soft" className="font-mono">
            {col}
          </Chip>
        ))}
      </div>
    </div>
  )
}

export interface Phase3MlNodeEditorProps {
  node: Phase3MlNode
  upstream: Structure
  readOnly: boolean
  onChange: (next: Phase3MlNode) => void
}

export function Phase3MlNodeEditor({ node, upstream, readOnly, onChange }: Phase3MlNodeEditorProps) {
  switch (node.type) {
    case 'ml_cluster':
      return (
        <MlClusterNodeEditor
          config={node.config}
          upstream={upstream}
          readOnly={readOnly}
          onChange={(config) => {
            onChange({ ...node, config })
          }}
        />
      )
    case 'ml_supervised':
      return (
        <MlSupervisedNodeEditor
          config={node.config}
          upstream={upstream}
          readOnly={readOnly}
          onChange={(config) => {
            onChange({ ...node, config })
          }}
        />
      )
    case 'anomaly_detect':
      return (
        <AnomalyDetectNodeEditor
          config={node.config}
          upstream={upstream}
          readOnly={readOnly}
          onChange={(config) => {
            onChange({ ...node, config })
          }}
        />
      )
    case 'ts_forecast':
      return (
        <TsForecastNodeEditor
          config={node.config}
          upstream={upstream}
          readOnly={readOnly}
          onChange={(config) => {
            onChange({ ...node, config })
          }}
        />
      )
    case 'association_rules':
      return (
        <AssociationRulesNodeEditor
          config={node.config}
          upstream={upstream}
          readOnly={readOnly}
          onChange={(config) => {
            onChange({ ...node, config })
          }}
        />
      )
  }
}
