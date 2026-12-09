/**
 * ECharts 按需注册运行时（独立模块，供 <Chart> 异步懒加载，严禁进入首屏入口包）。
 */
import {
  BarChart,
  LineChart,
  PieChart,
  ScatterChart,
  type BarSeriesOption,
  type LineSeriesOption,
  type PieSeriesOption,
  type ScatterSeriesOption,
} from 'echarts/charts'
import {
  AriaComponent,
  DatasetComponent,
  DataZoomComponent,
  GridComponent,
  LegendComponent,
  MarkAreaComponent,
  MarkLineComponent,
  MarkPointComponent,
  TitleComponent,
  TooltipComponent,
  TransformComponent,
  type AriaComponentOption,
  type DatasetComponentOption,
  type DataZoomComponentOption,
  type GridComponentOption,
  type LegendComponentOption,
  type MarkAreaComponentOption,
  type MarkLineComponentOption,
  type MarkPointComponentOption,
  type TitleComponentOption,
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

export type AppChartOption = ComposeOption<
  | BarSeriesOption
  | LineSeriesOption
  | PieSeriesOption
  | ScatterSeriesOption
  | TitleComponentOption
  | TooltipComponentOption
  | GridComponentOption
  | LegendComponentOption
  | DatasetComponentOption
  | DataZoomComponentOption
  | MarkLineComponentOption
  | MarkPointComponentOption
  | MarkAreaComponentOption
  | AriaComponentOption
>

export type { ECElementEvent, EChartsType, SetOptionOpts }

registerEChartsModules([
  BarChart,
  LineChart,
  PieChart,
  ScatterChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  TitleComponent,
  DatasetComponent,
  TransformComponent,
  DataZoomComponent,
  MarkLineComponent,
  MarkPointComponent,
  MarkAreaComponent,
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
