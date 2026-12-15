import {
  DashboardGlobalFilterKind,
  DashboardWidgetWidgetType,
  type DashboardWidget,
  type JsonValue,
} from '@/api/generated/model'
import type { ProSelectOption } from '@/components/common/ProSelect'
import {
  DELIVERABLE_CHART_TYPE_LABELS,
  resolveChartTypeFromConfig,
  type DeliverableChartType,
} from '@/features/analysis-deliverables/utils/chart-builder'

export type DashboardCardVisualType = 'kpi' | 'table' | DeliverableChartType | 'text'

export const DASHBOARD_CARD_VISUAL_LABELS: Readonly<Record<DashboardCardVisualType, string>> = {
  kpi: 'KPI 指标卡',
  table: '数据表格',
  bar: DELIVERABLE_CHART_TYPE_LABELS.bar,
  line: DELIVERABLE_CHART_TYPE_LABELS.line,
  pie: DELIVERABLE_CHART_TYPE_LABELS.pie,
  scatter: DELIVERABLE_CHART_TYPE_LABELS.scatter,
  heatmap: DELIVERABLE_CHART_TYPE_LABELS.heatmap,
  funnel: DELIVERABLE_CHART_TYPE_LABELS.funnel,
  boxplot: DELIVERABLE_CHART_TYPE_LABELS.boxplot,
  text: '说明文本',
}

export const DASHBOARD_CARD_VISUAL_OPTIONS: readonly ProSelectOption[] = [
  { value: 'kpi', label: 'KPI 指标卡（汇总核心数值）' },
  { value: 'table', label: '数据表格（明细/汇总表与行联动）' },
  { value: 'bar', label: '柱状图（分类对比）' },
  { value: 'line', label: '折线图（趋势变化）' },
  { value: 'pie', label: '饼图（占比结构）' },
  { value: 'scatter', label: '散点图（双指标分布）' },
  { value: 'heatmap', label: '矩阵热力图（非地理二维矩阵）' },
  { value: 'funnel', label: '漏斗图（阶段转化）' },
  { value: 'boxplot', label: '箱线图（分组分位数分布）' },
  { value: 'text', label: '说明文本（口径注释与要点）' },
]

export const GLOBAL_FILTER_KIND_LABELS: Readonly<Record<DashboardGlobalFilterKind, string>> = {
  [DashboardGlobalFilterKind.dimension]: '文本/维度值',
  [DashboardGlobalFilterKind.department]: '部门筛选',
  [DashboardGlobalFilterKind.number]: '数值参数',
}

export const GLOBAL_FILTER_KIND_OPTIONS: readonly ProSelectOption[] = [
  { value: DashboardGlobalFilterKind.dimension, label: '文本/维度值' },
  { value: DashboardGlobalFilterKind.department, label: '部门筛选' },
  { value: DashboardGlobalFilterKind.number, label: '数值参数' },
]

export const WIDGET_WIDTH_PRESETS: ReadonlyArray<{ w: number; label: string }> = [
  { w: 4, label: '1/3 宽（4列）' },
  { w: 6, label: '半宽（6列）' },
  { w: 8, label: '2/3 宽（8列）' },
  { w: 12, label: '全宽（12列）' },
]

export function resolveVisualTypeFromWidget(widget: DashboardWidget): DashboardCardVisualType {
  if (widget.widget_type === DashboardWidgetWidgetType.metric) {
    return 'kpi'
  }
  if (widget.widget_type === DashboardWidgetWidgetType.table) {
    return 'table'
  }
  if (widget.widget_type === DashboardWidgetWidgetType.text) {
    return 'text'
  }
  return resolveChartTypeFromConfig(widget.chart_config, 'bar')
}

export function mapVisualTypeToBackendWidgetType(visualType: DashboardCardVisualType): DashboardWidgetWidgetType {
  if (visualType === 'kpi') {
    return DashboardWidgetWidgetType.metric
  }
  if (visualType === 'table') {
    return DashboardWidgetWidgetType.table
  }
  if (visualType === 'text') {
    return DashboardWidgetWidgetType.text
  }
  return DashboardWidgetWidgetType.chart
}

export function isChartVisualType(visualType: DashboardCardVisualType): visualType is DeliverableChartType {
  return visualType !== 'kpi' && visualType !== 'table' && visualType !== 'text'
}

export function buildWidgetChartConfig(
  visualType: DashboardCardVisualType,
  fields: { xField?: string; yField?: string; valueField?: string },
): Record<string, JsonValue> {
  if (!isChartVisualType(visualType)) {
    return {}
  }
  const next: Record<string, JsonValue> = { chart_type: visualType }
  if (fields.xField?.trim()) {
    next.x_field = fields.xField.trim()
  }
  if (fields.yField?.trim()) {
    next.y_field = fields.yField.trim()
  }
  if (fields.valueField?.trim()) {
    next.value_field = fields.valueField.trim()
  }
  return next
}

export function getGridColSpanClass(width: number | undefined): string {
  const clamped = Math.max(1, Math.min(12, Math.round(width ?? 6)))
  if (clamped <= 3) return 'col-span-12 md:col-span-6 xl:col-span-3'
  if (clamped <= 4) return 'col-span-12 md:col-span-6 xl:col-span-4'
  if (clamped <= 6) return 'col-span-12 lg:col-span-6'
  if (clamped <= 8) return 'col-span-12 lg:col-span-8'
  if (clamped <= 9) return 'col-span-12 lg:col-span-9'
  return 'col-span-12'
}

export function cycleWidgetWidth(currentWidth: number | undefined): number {
  const w = currentWidth ?? 6
  if (w < 6) return 6
  if (w < 8) return 8
  if (w < 12) return 12
  return 4
}
