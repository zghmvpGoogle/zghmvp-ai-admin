/**
 * 前端构建产物首屏体积门禁校验逻辑（纯逻辑，供 scripts/check-bundle-size.ts 与 Vitest 共用）。
 * 仅使用可擦除 TS 语法，支持 Node 26 原生执行。
 */

export interface BundleBudgetConfig {
  /** 首屏初始加载 JS（entry + index.html 静态 modulepreload）压缩前字节上限 */
  readonly maxInitialJsRawBytes: number
  /** 首屏初始加载 JS gzip 压缩后字节上限 */
  readonly maxInitialJsGzipBytes: number
  /** 构建产物最少 JS 分片数（防止桶导出回归重新将全站合并回单包） */
  readonly minJsChunkCount: number
  /** 禁止出现在首屏初始加载 JS sourcemap 中的模块路径片段 */
  readonly forbiddenInitialSourcePatterns: readonly string[]
}

export interface JsAssetMetric {
  readonly fileName: string
  readonly rawBytes: number
  readonly gzipBytes: number
  readonly isInitial: boolean
  readonly sources?: readonly string[]
}

export interface BundleBudgetReport {
  readonly ok: boolean
  readonly violations: readonly string[]
  readonly initialFiles: readonly JsAssetMetric[]
  readonly initialRawBytes: number
  readonly initialGzipBytes: number
  readonly totalJsRawBytes: number
  readonly totalJsGzipBytes: number
  readonly jsChunkCount: number
  readonly largestChunks: readonly JsAssetMetric[]
}

export const DEFAULT_BUNDLE_BUDGET: BundleBudgetConfig = {
  // 基线 738.5 kB raw / ~220 kB gzip，留约 22% 合理演进余量（E-08）
  maxInitialJsRawBytes: 900_000,
  maxInitialJsGzipBytes: 270_000,
  minJsChunkCount: 80,
  forbiddenInitialSourcePatterns: [
    '@tiptap/',
    'prosemirror-',
    '@ai-sdk/',
    'streamdown',
    'parse5',
    '@sentry/',
    '@tanstack/react-table',
    '@tanstack/table-core',
    '@tanstack/react-virtual',
    '@internationalized/date',
    'echarts',
    'zrender',
    '@xyflow/react',
    'elkjs',
    'yjs',
    'y-protocols',
    '@antv/s2',
    'monaco-editor',
    'src/features/canvas/',
    'src/features/analysis/',
    'src/features/data-sources/',
    'src/api/generated/zod/',
    'src/features/users/components/UsersPage.tsx',
    'src/features/announcements/components/AnnouncementEditorPage.tsx',
    'src/features/session/components/TenantLayout.tsx',
    'src/features/platform/components/PlatformLayout.tsx',
  ],
}

export function extractInitialJsAssetNames(indexHtml: string): string[] {
  const names = new Set<string>()
  const scriptRegex = /<script\b[^>]*\bsrc=["']\/assets\/([^"']+\.js)["'][^>]*>/gi
  const preloadRegex = /<link\b[^>]*\brel=["']modulepreload["'][^>]*\bhref=["']\/assets\/([^"']+\.js)["'][^>]*>/gi
  const preloadReverseRegex =
    /<link\b[^>]*\bhref=["']\/assets\/([^"']+\.js)["'][^>]*\brel=["']modulepreload["'][^>]*>/gi

  for (const regex of [scriptRegex, preloadRegex, preloadReverseRegex]) {
    for (const match of indexHtml.matchAll(regex)) {
      const fileName = match[1]?.trim()
      if (fileName) {
        names.add(fileName)
      }
    }
  }

  return [...names]
}

export function formatKb(bytes: number): string {
  return `${(bytes / 1000).toFixed(2)} kB`
}

export function evaluateBundleBudget(
  assets: readonly JsAssetMetric[],
  budget: BundleBudgetConfig = DEFAULT_BUNDLE_BUDGET,
): BundleBudgetReport {
  const violations: string[] = []
  const initialFiles = assets.filter((asset) => asset.isInitial)

  if (initialFiles.length === 0) {
    violations.push('未在 dist/index.html 中发现任何首屏 JS 入口脚本，请检查构建产物。')
  }

  const initialRawBytes = initialFiles.reduce((sum, item) => sum + item.rawBytes, 0)
  const initialGzipBytes = initialFiles.reduce((sum, item) => sum + item.gzipBytes, 0)
  const totalJsRawBytes = assets.reduce((sum, item) => sum + item.rawBytes, 0)
  const totalJsGzipBytes = assets.reduce((sum, item) => sum + item.gzipBytes, 0)
  const jsChunkCount = assets.length

  if (initialRawBytes > budget.maxInitialJsRawBytes) {
    violations.push(
      `首屏初始 JS 原始体积超限：${formatKb(initialRawBytes)} > 预算 ${formatKb(budget.maxInitialJsRawBytes)}（初始文件：${initialFiles.map((f) => f.fileName).join(', ')}）`,
    )
  }

  if (initialGzipBytes > budget.maxInitialJsGzipBytes) {
    violations.push(
      `首屏初始 JS gzip 体积超限：${formatKb(initialGzipBytes)} > 预算 ${formatKb(budget.maxInitialJsGzipBytes)}（初始文件：${initialFiles.map((f) => f.fileName).join(', ')}）`,
    )
  }

  if (jsChunkCount < budget.minJsChunkCount) {
    violations.push(
      `JS 分片数过少：${String(jsChunkCount)} < 最低要求 ${String(budget.minJsChunkCount)}（疑似路由级代码分割失效）`,
    )
  }

  for (const asset of initialFiles) {
    const sources = asset.sources
    if (!sources?.length || sources.some((source) => !source.trim())) {
      violations.push(`首屏初始分片 ${asset.fileName} 的源码映射缺失或来源无效`)
      continue
    }
    for (const pattern of budget.forbiddenInitialSourcePatterns) {
      const matchedSource = sources.find((src) => src.includes(pattern))
      if (matchedSource) {
        violations.push(`首屏初始分片 ${asset.fileName} 禁止包含按需模块 "${pattern}"（命中：${matchedSource}）`)
      }
    }
  }

  const largestChunks = [...assets].sort((a, b) => b.rawBytes - a.rawBytes).slice(0, 10)

  return {
    ok: violations.length === 0,
    violations,
    initialFiles,
    initialRawBytes,
    initialGzipBytes,
    totalJsRawBytes,
    totalJsGzipBytes,
    jsChunkCount,
    largestChunks,
  }
}
