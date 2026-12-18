/**
 * ECharts 按需注册运行时（独立模块，供 <Chart> 异步懒加载，严禁进入首屏入口包）。
 */
import {
  BarChart,
  LineChart,
  PieChart,
  type BarSeriesOption,
  type LineSeriesOption,
  type PieSeriesOption,
} from 'echarts/charts'
import {
  AriaComponent,
  BrushComponent,
  GridComponent,
  LegendComponent,
  TitleComponent,
  ToolboxComponent,
  TooltipComponent,
  type AriaComponentOption,
  type BrushComponentOption,
  type GridComponentOption,
  type LegendComponentOption,
  type TitleComponentOption,
  type ToolboxComponentOption,
  type TooltipComponentOption,
} from 'echarts/components'
import {
  init,
  use as registerEChartsModules,
  type ComposeOption,
  type ECElementEvent,
  type EChartsInitOpts,
  type EChartsType,
  type SetOptionOpts,
} from 'echarts/core'
import { CanvasRenderer, SVGRenderer } from 'echarts/renderers'

export type ChartRenderer = 'canvas' | 'svg'

// 只注册分析画布使用的柱状图、折线图、饼图与坐标轴、提示框、图例、框选、工具箱、无障碍组件；新图表类型随用随加
export type AppChartOption = ComposeOption<
  | BarSeriesOption
  | LineSeriesOption
  | PieSeriesOption
  | TooltipComponentOption
  | GridComponentOption
  | LegendComponentOption
  | TitleComponentOption
  | BrushComponentOption
  | ToolboxComponentOption
  | AriaComponentOption
>

export type { ECElementEvent, EChartsType, SetOptionOpts }

registerEChartsModules([
  BarChart,
  LineChart,
  PieChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  TitleComponent,
  BrushComponent,
  ToolboxComponent,
  AriaComponent,
  CanvasRenderer,
  SVGRenderer,
])

export function initChart(
  dom: HTMLElement,
  theme: Record<string, unknown>,
  opts?: Omit<EChartsInitOpts, 'locale'>,
): EChartsType {
  return init(dom, theme, {
    locale: 'ZH',
    renderer: opts?.renderer ?? 'canvas',
    ...opts,
  })
}
