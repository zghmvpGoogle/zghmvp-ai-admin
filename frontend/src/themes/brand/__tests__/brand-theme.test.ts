/// <reference types="node" />
import { readdirSync, readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { describe, expect, it } from 'vitest'

const FRONTEND_ROOT = resolve(import.meta.dirname, '../../../..')
const BRAND_DIR = resolve(FRONTEND_ROOT, 'src/themes/brand')
const HEROUI_COMPONENTS_DIR = resolve(FRONTEND_ROOT, 'node_modules/@heroui/styles/dist/components')

function readText(filePath: string): string {
  return readFileSync(filePath, 'utf8')
}

function extractThemeBlock(css: string, marker: string): string {
  const start = css.indexOf(marker)
  expect(start, `未找到主题块 ${marker}`).toBeGreaterThanOrEqual(0)
  const braceStart = css.indexOf('{', start)
  let depth = 0
  for (let i = braceStart; i < css.length; i += 1) {
    if (css[i] === '{') depth += 1
    if (css[i] === '}') depth -= 1
    if (depth === 0) return css.slice(braceStart + 1, i)
  }
  throw new Error(`主题块 ${marker} 括号未闭合`)
}

function parseTokenMap(block: string): Map<string, string> {
  const stripped = block.replace(/\/\*[\s\S]*?\*\//g, '')
  const map = new Map<string, string>()
  for (const match of stripped.matchAll(/(--[a-z0-9-]+)\s*:\s*([^;]+);/gi)) {
    const name = match[1]
    const value = match[2]
    if (name && value) {
      map.set(name.trim(), value.trim())
    }
  }
  return map
}

function resolveTokenValue(tokens: Map<string, string>, name: string, depth = 0): string {
  expect(depth, `令牌 ${name} 存在循环引用`).toBeLessThan(10)
  const raw = tokens.get(name)
  expect(raw, `缺少令牌 ${name}`).toBeDefined()
  const value = raw ?? ''
  const varMatch = /^var\((--[a-z0-9-]+)\)$/.exec(value)
  if (varMatch?.[1]) {
    return resolveTokenValue(tokens, varMatch[1], depth + 1)
  }
  return value
}

function parseOklch(color: string): [number, number, number] {
  const match = /^oklch\(\s*([0-9.]+%?)\s+([0-9.]+)\s+([0-9.]+)\s*\)$/.exec(color)
  expect(match, `无法解析 OKLCH 色值: ${color}`).not.toBeNull()
  const rawL = match?.[1] ?? '0'
  const L = rawL.endsWith('%') ? Number.parseFloat(rawL) / 100 : Number.parseFloat(rawL)
  const C = Number.parseFloat(match?.[2] ?? '0')
  const H = Number.parseFloat(match?.[3] ?? '0')
  return [L, C, H]
}

function oklchToLinearSrgb(L: number, C: number, H: number): [number, number, number] {
  const hRad = (H * Math.PI) / 180
  const a = C * Math.cos(hRad)
  const b = C * Math.sin(hRad)

  const lPrime = L + 0.3963377774 * a + 0.2158037573 * b
  const mPrime = L - 0.1055613458 * a - 0.0638541728 * b
  const sPrime = L - 0.0894841775 * a - 1.291485548 * b

  const l = lPrime * lPrime * lPrime
  const m = mPrime * mPrime * mPrime
  const s = sPrime * sPrime * sPrime

  const r = 4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s
  const g = -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s
  const bl = -0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s
  return [r, g, bl]
}

function relativeLuminance(color: string): number {
  const [L, C, H] = parseOklch(color)
  const [r, g, b] = oklchToLinearSrgb(L, C, H)
  const eps = 1e-3
  expect(r, `${color} 超出 sRGB 红通道色域`).toBeGreaterThanOrEqual(-eps)
  expect(r, `${color} 超出 sRGB 红通道色域`).toBeLessThanOrEqual(1 + eps)
  expect(g, `${color} 超出 sRGB 绿通道色域`).toBeGreaterThanOrEqual(-eps)
  expect(g, `${color} 超出 sRGB 绿通道色域`).toBeLessThanOrEqual(1 + eps)
  expect(b, `${color} 超出 sRGB 蓝通道色域`).toBeGreaterThanOrEqual(-eps)
  expect(b, `${color} 超出 sRGB 蓝通道色域`).toBeLessThanOrEqual(1 + eps)

  const clamp = (v: number) => Math.min(1, Math.max(0, v))
  return 0.2126 * clamp(r) + 0.7152 * clamp(g) + 0.0722 * clamp(b)
}

function contrastRatio(colorA: string, colorB: string): number {
  const yA = relativeLuminance(colorA)
  const yB = relativeLuminance(colorB)
  return (Math.max(yA, yB) + 0.05) / (Math.min(yA, yB) + 0.05)
}

describe('极客蓝混合品牌主题（brand-light / brand-dark）', () => {
  const appStylesCss = readText(resolve(FRONTEND_ROOT, 'src/styles/index.css'))
  const indexHtml = readText(resolve(FRONTEND_ROOT, 'index.html'))
  const designMd = readText(resolve(FRONTEND_ROOT, 'DESIGN.md'))
  const brandIndexCss = readText(resolve(BRAND_DIR, 'index.css'))
  const utilitiesCss = readText(resolve(BRAND_DIR, 'utilities.css'))
  const variablesCss = readText(resolve(BRAND_DIR, 'variables.css'))
  const componentsIndexCss = readText(resolve(BRAND_DIR, 'components/index.css'))
  const buttonCss = readText(resolve(BRAND_DIR, 'components/button.css'))
  const fieldCss = readText(resolve(BRAND_DIR, 'components/field.css'))
  const navigationCss = readText(resolve(BRAND_DIR, 'components/navigation.css'))

  const componentFiles = ['button.css', 'card.css', 'chip.css', 'field.css', 'overlay.css', 'navigation.css']
  const componentCssList = componentFiles.map((file) => readText(resolve(BRAND_DIR, 'components', file)))
  const allBrandCss = [brandIndexCss, utilitiesCss, variablesCss, componentsIndexCss, ...componentCssList]

  it('主样式入口按 tailwindcss → @heroui/styles → 品牌主题顺序导入', () => {
    const twIdx = appStylesCss.indexOf("@import 'tailwindcss'")
    const heroIdx = appStylesCss.indexOf("@import '@heroui/styles'")
    const brandIdx = appStylesCss.indexOf("@import '../themes/brand/index.css'")

    expect(twIdx).toBeGreaterThanOrEqual(0)
    expect(heroIdx).toBeGreaterThan(twIdx)
    expect(brandIdx).toBeGreaterThan(heroIdx)
  })

  it('品牌主题入口正确按层导入 utilities、variables(theme) 与 components', () => {
    expect(brandIndexCss).toContain("@import './utilities.css';")
    expect(brandIndexCss).toContain("@import './variables.css' layer(theme);")
    expect(brandIndexCss).toContain("@import './components/index.css' layer(components);")
    for (const file of componentFiles) {
      expect(componentsIndexCss).toContain(`@import './${file}';`)
    }
    expect(utilitiesCss).toContain('@custom-variant dark')
    expect(utilitiesCss).toContain('brand-dark')
  })

  it('index.html 默认挂载 brand-light 并设置语义背景与前景类', () => {
    expect(indexHtml).toContain('data-theme="brand-light"')
    expect(indexHtml).toContain('bg-background')
    expect(indexHtml).toContain('text-foreground')
  })

  it('brand-light 与 brand-dark 完整声明全部核心语义令牌、微圆角与图表色板', () => {
    const lightBlock = extractThemeBlock(variablesCss, "[data-theme='brand-light']")
    const darkBlock = extractThemeBlock(variablesCss, "[data-theme='brand-dark']")

    expect(lightBlock).toContain('color-scheme: light;')
    expect(darkBlock).toContain('color-scheme: dark;')

    const requiredTokens = [
      '--background:',
      '--foreground:',
      '--muted:',
      '--surface:',
      '--surface-secondary:',
      '--surface-tertiary:',
      '--overlay:',
      '--border:',
      '--separator:',
      '--accent:',
      '--accent-foreground:',
      '--accent-soft:',
      '--accent-soft-foreground:',
      '--success:',
      '--success-soft:',
      '--success-soft-foreground:',
      '--warning:',
      '--warning-soft:',
      '--warning-soft-foreground:',
      '--danger:',
      '--danger-foreground:',
      '--danger-soft:',
      '--danger-soft-foreground:',
      '--field-border:',
      '--field-border-width: 1px;',
      '--radius: 0.5rem;',
      '--field-radius: 0.375rem;',
      '--surface-shadow:',
      '--overlay-shadow:',
      '--field-shadow: 0 0 0 0 transparent;',
      '--chart-1:',
      '--chart-8:',
    ]

    for (const token of requiredTokens) {
      expect(lightBlock, `brand-light 缺少 ${token}`).toContain(token)
      expect(darkBlock, `brand-dark 缺少 ${token}`).toContain(token)
    }

    // 关键基准数值校验（极客蓝混合）
    expect(lightBlock).toContain('--background: oklch(1 0 0);')
    expect(lightBlock).toContain('--surface: var(--white);')
    expect(lightBlock).toContain('--accent: oklch(0.5218 0.2301 266.85);')
    expect(darkBlock).toContain('--background: oklch(0.1448 0 0);')
    expect(darkBlock).toContain('--surface: oklch(0.1913 0 0);')
    expect(darkBlock).toContain('--accent: oklch(0.5423 0.2118 267.88);')
    expect(darkBlock).toContain('--surface-shadow: 0 0 0 0 transparent;')
  })

  it('亮暗双模式下 OKLCH 文本对比度 ≥ 4.5:1 且交互控件静止态描边对比度 ≥ 3.0:1', () => {
    const modes = [
      { name: 'brand-light', tokens: parseTokenMap(extractThemeBlock(variablesCss, "[data-theme='brand-light']")) },
      { name: 'brand-dark', tokens: parseTokenMap(extractThemeBlock(variablesCss, "[data-theme='brand-dark']")) },
    ]

    for (const { name, tokens } of modes) {
      const resolveColor = (tokenName: string) => resolveTokenValue(tokens, tokenName)

      // 1. 文本与状态语义色 WCAG 2.2 AA（≥ 4.5:1）
      const textPairs: ReadonlyArray<readonly [string, string, string]> = [
        ['--foreground', '--surface', '主文本 / 主容器'],
        ['--foreground', '--background', '主文本 / 画布'],
        ['--muted', '--surface', '次级文本 / 主容器'],
        ['--muted', '--background', '次级文本 / 画布'],
        ['--accent-foreground', '--accent', '主按钮文字 / 极客蓝'],
        ['--accent-soft-foreground', '--accent-soft', '浅底高亮文字 / 浅底'],
        ['--link', '--surface', '链接文字 / 主容器'],
        ['--success-foreground', '--success', '实心成功文字 / 成功色'],
        ['--success-soft-foreground', '--success-soft', '软态成功文字 / 软态成功底'],
        ['--warning-foreground', '--warning', '实心警告文字 / 警告色'],
        ['--warning-soft-foreground', '--warning-soft', '软态警告文字 / 软态警告底'],
        ['--danger', '--surface', 'FieldError 与无效 Label / 主容器'],
        ['--danger', '--background', 'FieldError 与无效 Label / 画布'],
        ['--danger', '--overlay', '危险菜单项与浮层错误文字 / 浮层'],
        ['--danger-foreground', '--danger', '实心 danger Chip 与校验图标 / 危险色'],
        ['--danger-soft-foreground', '--danger-soft', '软态危险文字 / 软态危险底'],
        ['--snow', '--brand-danger-solid', '实心危险按钮文字 / 危险按钮底色'],
      ]

      for (const [fg, bg, desc] of textPairs) {
        const ratio = contrastRatio(resolveColor(fg), resolveColor(bg))
        expect(
          ratio,
          `${name} 下 ${desc}（${fg} vs ${bg}）对比度 ${ratio.toFixed(2)}:1 低于 4.5:1`,
        ).toBeGreaterThanOrEqual(4.5)
      }

      // 2. 交互控件静止态描边 WCAG 1.4.11（≥ 3.0:1）
      const borderPairs: ReadonlyArray<readonly [string, string, string]> = [
        ['--field-border', '--surface', '表单静止描边 / 主容器'],
        ['--field-border', '--overlay', '表单静止描边 / 浮层'],
        ['--border', '--surface', '描边按钮与控件边框 / 主容器'],
        ['--border', '--overlay', '描边按钮与控件边框 / 浮层'],
      ]

      for (const [borderToken, surfaceToken, desc] of borderPairs) {
        const ratio = contrastRatio(resolveColor(borderToken), resolveColor(surfaceToken))
        expect(
          ratio,
          `${name} 下 ${desc}（${borderToken} vs ${surfaceToken}）对比度 ${ratio.toFixed(2)}:1 低于 3.0:1`,
        ).toBeGreaterThanOrEqual(3.0)
      }

      // 3. 装饰性分隔线与交互控件描边保持独立层级
      expect(resolveColor('--separator')).not.toBe(resolveColor('--border'))
    }
  })

  it('ButtonGroup / ToggleButtonGroup 覆写外侧微圆角（默认/lg 6px、sm 4px）且表格 hover 不覆盖 selected / drop-target', () => {
    expect(buttonCss).toContain('.button-group .button,')
    expect(buttonCss).toContain('.toggle-button-group .toggle-button {')
    expect(buttonCss).toContain('--button-group-radius: var(--ui-radius);')
    expect(buttonCss).toContain('.button-group .button--sm,')
    expect(buttonCss).toContain('.toggle-button-group .toggle-button--sm {')
    expect(buttonCss).toContain('--button-group-radius: var(--radius-sm);')
    expect(buttonCss).not.toContain('--button-group-radius: var(--radius);')
    expect(buttonCss).toContain('.button-group--horizontal .button:first-child')
    expect(buttonCss).toContain('.button-group--vertical .button:first-child')
    expect(buttonCss).toContain('.button-group--horizontal .button:first-child:last-child')
    expect(buttonCss).toContain('.toggle-button-group--horizontal .toggle-button:first-child')
    expect(buttonCss).toContain('.toggle-button-group--detached .toggle-button')

    expect(navigationCss).toContain(":not([data-selected='true']):not([data-drop-target='true'])")
    expect(navigationCss).toContain("&[data-selected='true'] .table__cell")
    expect(navigationCss).toContain("&[data-drop-target='true'] .table__cell")
    expect(navigationCss).toContain('.pagination__link {')
    expect(navigationCss).toContain('height: var(--ui-control);')
    expect(navigationCss).toContain('border: 1px solid var(--border);')
    expect(navigationCss).toContain('border-color: var(--separator);')
    expect(navigationCss).toContain('font-variant-numeric: tabular-nums;')
    expect(navigationCss).toContain('.pagination--sm {')

    expect(fieldCss).toContain('.input-group {')
    expect(fieldCss).toContain('.input-group__input {')
    expect(fieldCss).toContain('min-width: 0;')
    expect(fieldCss).toContain('.input-group__suffix')
    expect(fieldCss).toContain('&:has(.select__indicator),')
    expect(fieldCss).toContain('padding-inline-end: 2rem;')
    expect(fieldCss).toContain('.select__value,')
    expect(fieldCss).toContain('text-overflow: ellipsis;')
    expect(fieldCss).toContain('.select__indicator,')
    expect(fieldCss).toContain('pointer-events: none;')
    expect(fieldCss).toContain('.radio-group {')
    expect(fieldCss).toContain('.radio__content {')
    expect(fieldCss).toContain('.radio__control {')
    expect(fieldCss).toContain('padding-inline-start: 1.5rem;')
  })

  it('严格遵守 HeroUI v3 样式红线：禁用 !important，禁用阴影令牌写 none', () => {
    for (const css of allBrandCss) {
      expect(css).not.toMatch(/!important/i)
      expect(css).not.toMatch(/--[\w-]*shadow\s*:\s*none\b/i)
    }
  })

  it('全部覆写的 HeroUI BEM 类名均真实存在于已安装的 @heroui/styles 源码中', () => {
    const herouiAllCss = readdirSync(HEROUI_COMPONENTS_DIR)
      .filter((name) => name.endsWith('.css'))
      .map((name) => readText(resolve(HEROUI_COMPONENTS_DIR, name)))
      .join('\n')

    // 剥离注释与属性/值中的小数点，仅提取真实 CSS 类选择器
    const stripped = componentCssList
      .join('\n')
      .replace(/\/\*[\s\S]*?\*\//g, '')
      .replace(/@apply[^;]+;/g, '')
    const classMatches = stripped.match(/(^|[\s,>+~(:])\.[a-z][a-z0-9_-]*/gm) ?? []
    const uniqueClasses = [...new Set(classMatches.map((m) => m.slice(m.indexOf('.'))))]

    expect(uniqueClasses.length).toBeGreaterThan(20)
    for (const className of uniqueClasses) {
      expect(herouiAllCss, `HeroUI 源码中不存在类名 ${className}`).toContain(className)
    }
  })

  it('DESIGN.md 已同步极客蓝混合规范且不包含未采用的认证方式表述', () => {
    expect(designMd).toContain('极客蓝混合')
    expect(designMd).toContain('brand-light')
    expect(designMd).toContain('brand-dark')
    expect(designMd).toContain('Mix ProLayout')
    expect(designMd).toContain('oklch(0.56 0.215 25.5)')
    expect(designMd).toContain('oklch(0.7 0.185 24)')
    expect(designMd).toContain('oklch(0.64 0 0)')
    expect(designMd).toContain('oklch(0.53 0 0)')
    expect(designMd).not.toMatch(/\bMFA\b/i)
    expect(designMd).not.toMatch(/\b2FA\b/i)
  })
})
