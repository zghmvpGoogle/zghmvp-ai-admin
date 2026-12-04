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

describe('极客蓝混合品牌主题（brand-light / brand-dark）', () => {
  const appStylesCss = readText(resolve(FRONTEND_ROOT, 'src/styles/index.css'))
  const indexHtml = readText(resolve(FRONTEND_ROOT, 'index.html'))
  const designMd = readText(resolve(FRONTEND_ROOT, 'DESIGN.md'))
  const brandIndexCss = readText(resolve(BRAND_DIR, 'index.css'))
  const utilitiesCss = readText(resolve(BRAND_DIR, 'utilities.css'))
  const variablesCss = readText(resolve(BRAND_DIR, 'variables.css'))
  const componentsIndexCss = readText(resolve(BRAND_DIR, 'components/index.css'))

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

    // 关键基准数值校验（方案 2 · 极客蓝混合）
    expect(lightBlock).toContain('--background: oklch(0.9702 0 0);')
    expect(lightBlock).toContain('--surface: var(--white);')
    expect(lightBlock).toContain('--accent: oklch(0.5218 0.2301 266.85);')
    expect(darkBlock).toContain('--background: oklch(0.1448 0 0);')
    expect(darkBlock).toContain('--surface: oklch(0.1913 0 0);')
    expect(darkBlock).toContain('--accent: oklch(0.5423 0.2118 267.88);')
    expect(darkBlock).toContain('--surface-shadow: 0 0 0 0 transparent;')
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

  it('DESIGN.md 已重写为极客蓝混合规范且不包含未采用的认证方式表述', () => {
    expect(designMd).toContain('极客蓝混合')
    expect(designMd).toContain('brand-light')
    expect(designMd).toContain('brand-dark')
    expect(designMd).toContain('Mix ProLayout')
    expect(designMd).not.toMatch(/\bMFA\b/i)
    expect(designMd).not.toMatch(/\b2FA\b/i)
  })
})
