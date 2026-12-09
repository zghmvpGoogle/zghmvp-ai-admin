/**
 * 图表主题令牌解析器（无 ECharts 运行时依赖）。
 * 统一从根节点 CSS 变量读取颜色与字体，将 OKLCH 转换为 ZRender 可解析的 rgb/rgba，
 * 确保 ECharts 的悬停高亮、透明度渐变与亮暗模式切换完全遵循 DESIGN.md。
 */

export interface ChartThemeTokens {
  readonly palette: readonly string[]
  readonly foreground: string
  readonly muted: string
  readonly surface: string
  readonly surfaceSecondary: string
  readonly overlay: string
  readonly separator: string
  readonly border: string
  readonly chartGrid: string
  readonly chartAxis: string
  readonly success: string
  readonly warning: string
  readonly danger: string
  readonly fontSans: string
}

const CHART_PALETTE_VARS = [
  '--chart-1',
  '--chart-2',
  '--chart-3',
  '--chart-4',
  '--chart-5',
  '--chart-6',
  '--chart-7',
  '--chart-8',
] as const

const OKLCH_PATTERN = /^oklch\(\s*([0-9.]+%?)\s+([0-9.]+)\s+([0-9.]+(?:deg)?|none)(?:\s*\/\s*([0-9.]+%?))?\s*\)$/i

const CSS_VAR_PATTERN = /^var\(\s*(--[a-z0-9-]+)(?:\s*,\s*([^)]+))?\s*\)$/i

function linearToSrgbByte(linear: number): number {
  const clamped = Math.min(1, Math.max(0, linear))
  const encoded = clamped <= 0.0031308 ? 12.92 * clamped : 1.055 * clamped ** (1 / 2.4) - 0.055
  return Math.round(encoded * 255)
}

function parseUnitRatio(raw: string): number {
  const trimmed = raw.trim()
  if (trimmed.endsWith('%')) {
    return Number.parseFloat(trimmed.slice(0, -1)) / 100
  }
  return Number.parseFloat(trimmed)
}

/**
 * 将 `oklch(L C H [/ A])` 转为 ZRender 可直接解析的 `rgb(r, g, b)` / `rgba(r, g, b, a)`；
 * 非 OKLCH 格式（hex / rgb / rgba / hsl / 关键字）原样透传。
 */
export function oklchToRgbString(color: string): string {
  const trimmed = color.trim()
  if (!trimmed) {
    return ''
  }

  const match = OKLCH_PATTERN.exec(trimmed)
  if (!match) {
    return trimmed
  }

  const rawL = match[1]
  const rawC = match[2]
  const rawH = match[3]
  const rawA = match[4]
  if (!rawL || !rawC || !rawH) {
    return trimmed
  }

  const L = parseUnitRatio(rawL)
  const C = Number.parseFloat(rawC)
  const H = rawH.toLowerCase() === 'none' ? 0 : Number.parseFloat(rawH)
  if (Number.isNaN(L) || Number.isNaN(C) || Number.isNaN(H)) {
    return trimmed
  }

  const hRad = (H * Math.PI) / 180
  const a = C * Math.cos(hRad)
  const b = C * Math.sin(hRad)

  const lPrime = L + 0.3963377774 * a + 0.2158037573 * b
  const mPrime = L - 0.1055613458 * a - 0.0638541728 * b
  const sPrime = L - 0.0894841775 * a - 1.291485548 * b

  const l = lPrime * lPrime * lPrime
  const m = mPrime * mPrime * mPrime
  const s = sPrime * sPrime * sPrime

  const r = linearToSrgbByte(4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s)
  const g = linearToSrgbByte(-1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s)
  const bl = linearToSrgbByte(-0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s)

  if (rawA !== undefined) {
    const alpha = Math.min(1, Math.max(0, parseUnitRatio(rawA)))
    if (!Number.isNaN(alpha) && alpha < 1) {
      const normalizedAlpha = Number(alpha.toFixed(4))
      return `rgba(${String(r)}, ${String(g)}, ${String(bl)}, ${String(normalizedAlpha)})`
    }
  }

  return `rgb(${String(r)}, ${String(g)}, ${String(bl)})`
}

function resolveCssVarValue(style: CSSStyleDeclaration, name: string, depth = 0): string {
  if (depth > 8) {
    return ''
  }
  const raw = style.getPropertyValue(name).trim()
  if (!raw) {
    return ''
  }
  const varMatch = CSS_VAR_PATTERN.exec(raw)
  if (varMatch?.[1]) {
    const nested = resolveCssVarValue(style, varMatch[1], depth + 1)
    if (nested) {
      return nested
    }
    return varMatch[2]?.trim() ?? ''
  }
  return raw
}

function readColorToken(style: CSSStyleDeclaration, primaryVar: string, fallbackVar?: string): string {
  const raw = resolveCssVarValue(style, primaryVar) || (fallbackVar ? resolveCssVarValue(style, fallbackVar) : '')
  return raw ? oklchToRgbString(raw) : ''
}

export function readChartThemeTokens(root: HTMLElement = document.documentElement): ChartThemeTokens {
  const style = getComputedStyle(root)

  const palette = CHART_PALETTE_VARS.map((cssVar) => readColorToken(style, cssVar)).filter(Boolean)
  const separator = readColorToken(style, '--separator')
  const border = readColorToken(style, '--border')

  return {
    palette,
    foreground: readColorToken(style, '--foreground'),
    muted: readColorToken(style, '--muted'),
    surface: readColorToken(style, '--surface'),
    surfaceSecondary: readColorToken(style, '--surface-secondary', '--surface'),
    overlay: readColorToken(style, '--overlay', '--surface'),
    separator,
    border,
    chartGrid: readColorToken(style, '--chart-grid', '--separator') || separator,
    chartAxis: readColorToken(style, '--chart-axis', '--border') || border,
    success: readColorToken(style, '--success'),
    warning: readColorToken(style, '--warning'),
    danger: readColorToken(style, '--danger'),
    fontSans: resolveCssVarValue(style, '--font-sans') || style.fontFamily || 'sans-serif',
  }
}

export function buildEChartsTheme(tokens: ChartThemeTokens): Record<string, unknown> {
  const axisCommon = {
    axisLine: {
      show: true,
      lineStyle: { color: tokens.chartAxis },
    },
    axisTick: {
      show: false,
      lineStyle: { color: tokens.chartAxis },
    },
    axisLabel: {
      color: tokens.muted,
      fontSize: 12,
    },
    nameTextStyle: {
      color: tokens.muted,
      fontSize: 12,
    },
    splitArea: {
      show: false,
    },
  }

  return {
    ...(tokens.palette.length > 0 ? { color: [...tokens.palette] } : {}),
    backgroundColor: 'transparent',
    textStyle: {
      color: tokens.foreground,
      fontFamily: tokens.fontSans,
    },
    title: {
      textStyle: {
        color: tokens.foreground,
        fontSize: 14,
        fontWeight: 600,
      },
      subtextStyle: {
        color: tokens.muted,
        fontSize: 12,
      },
    },
    legend: {
      textStyle: {
        color: tokens.muted,
        fontSize: 12,
      },
      pageTextStyle: {
        color: tokens.muted,
      },
      pageIconColor: tokens.foreground,
      pageIconInactiveColor: tokens.chartAxis,
    },
    tooltip: {
      backgroundColor: tokens.overlay,
      borderColor: tokens.separator,
      borderWidth: 1,
      textStyle: {
        color: tokens.foreground,
        fontSize: 12,
      },
      axisPointer: {
        lineStyle: {
          color: tokens.chartAxis,
          width: 1,
        },
        crossStyle: {
          color: tokens.chartAxis,
          width: 1,
        },
      },
    },
    grid: {
      borderColor: tokens.chartGrid,
    },
    categoryAxis: {
      ...axisCommon,
      splitLine: {
        show: false,
        lineStyle: { color: [tokens.chartGrid] },
      },
    },
    valueAxis: {
      ...axisCommon,
      axisLine: {
        show: false,
        lineStyle: { color: tokens.chartAxis },
      },
      splitLine: {
        show: true,
        lineStyle: { color: [tokens.chartGrid], type: 'dashed' },
      },
    },
    timeAxis: {
      ...axisCommon,
      splitLine: {
        show: false,
        lineStyle: { color: [tokens.chartGrid] },
      },
    },
    logAxis: {
      ...axisCommon,
      splitLine: {
        show: true,
        lineStyle: { color: [tokens.chartGrid], type: 'dashed' },
      },
    },
    dataZoom: {
      borderColor: tokens.separator,
      fillerColor: tokens.surfaceSecondary,
      textStyle: {
        color: tokens.muted,
      },
    },
  }
}

/**
 * 监听根节点 `data-theme` 与 `class` 变化，驱动亮暗模式切换时同步刷新图表主题。
 */
export function observeDocumentThemeChange(
  onChange: () => void,
  root: HTMLElement = document.documentElement,
): () => void {
  if (typeof MutationObserver === 'undefined') {
    return () => {}
  }

  const observer = new MutationObserver(() => {
    onChange()
  })

  observer.observe(root, {
    attributes: true,
    attributeFilter: ['data-theme', 'class'],
  })

  return () => {
    observer.disconnect()
  }
}
