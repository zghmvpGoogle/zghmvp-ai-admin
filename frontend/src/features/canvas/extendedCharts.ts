/**
 * 二期分析画布扩展图表按需注册模块（异步懒加载，严禁进入首屏入口包）。
 * 仅注册散点图、非地理二维数值热力矩阵、漏斗图、箱线图与视觉映射组件，严格不包含任何地理/地图组件（Q32）。
 */
import { BoxplotChart, FunnelChart, HeatmapChart, ScatterChart } from 'echarts/charts'
import { VisualMapComponent } from 'echarts/components'
import { use as registerEChartsModules } from 'echarts/core'

let registered = false

export function registerExtendedCharts(): void {
  if (registered) {
    return
  }
  registerEChartsModules([ScatterChart, HeatmapChart, FunnelChart, BoxplotChart, VisualMapComponent])
  registered = true
}
