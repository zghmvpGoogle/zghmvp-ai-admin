/**
 * 构建后首屏包体积与代码分割门禁脚本。
 * 由 Node 26 原生执行（仅使用可擦除 TS 语法），绑定至 pnpm build / pnpm check:bundle。
 */

import { existsSync, readdirSync, readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { gzipSync } from 'node:zlib'

import {
  DEFAULT_BUNDLE_BUDGET,
  evaluateBundleBudget,
  extractInitialJsAssetNames,
  formatKb,
  type JsAssetMetric,
} from '../src/lib/bundle-budget.ts'

const SCRIPT_DIR = dirname(fileURLToPath(import.meta.url))
const FRONTEND_DIR = resolve(SCRIPT_DIR, '..')
const DIST_DIR = resolve(FRONTEND_DIR, 'dist')
const INDEX_HTML_PATH = resolve(DIST_DIR, 'index.html')
const ASSETS_DIR = resolve(DIST_DIR, 'assets')

interface SourceMapPayload {
  sources?: unknown
}

function readSourcemapSources(jsFileName: string): string[] {
  const mapPath = resolve(ASSETS_DIR, `${jsFileName}.map`)
  if (!existsSync(mapPath)) {
    return []
  }
  const parsed = JSON.parse(readFileSync(mapPath, 'utf8')) as SourceMapPayload | null
  if (!Array.isArray(parsed?.sources) || !parsed.sources.every((item): item is string => typeof item === 'string')) {
    return []
  }
  return parsed.sources
}

function main(): void {
  if (!existsSync(INDEX_HTML_PATH) || !existsSync(ASSETS_DIR)) {
    console.error('[bundle-gate] 未找到 dist/index.html 或 dist/assets/，请先执行 vite build。')
    process.exitCode = 1
    return
  }

  const indexHtml = readFileSync(INDEX_HTML_PATH, 'utf8')
  const initialSet = new Set(extractInitialJsAssetNames(indexHtml))
  const jsFiles = readdirSync(ASSETS_DIR)
    .filter((fileName) => fileName.endsWith('.js'))
    .sort((a, b) => a.localeCompare(b))

  for (const entry of initialSet) {
    if (!jsFiles.includes(entry)) throw new Error(`[bundle-gate] 首屏脚本缺失：${entry}`)
  }

  const metrics: JsAssetMetric[] = jsFiles.map((fileName) => {
    const buffer = readFileSync(resolve(ASSETS_DIR, fileName))
    const gzipped = gzipSync(buffer, { level: 9 })
    const isInitial = initialSet.has(fileName)
    return {
      fileName,
      rawBytes: buffer.length,
      gzipBytes: gzipped.length,
      isInitial,
      sources: isInitial ? readSourcemapSources(fileName) : undefined,
    }
  })

  const report = evaluateBundleBudget(metrics, DEFAULT_BUNDLE_BUDGET)

  console.log(
    `[bundle-gate] 首屏初始 JS: ${formatKb(report.initialRawBytes)} / 预算 ${formatKb(DEFAULT_BUNDLE_BUDGET.maxInitialJsRawBytes)} (gzip ${formatKb(report.initialGzipBytes)} / 预算 ${formatKb(DEFAULT_BUNDLE_BUDGET.maxInitialJsGzipBytes)})`,
  )
  console.log(
    `[bundle-gate] 全部 JS 分片: ${String(report.jsChunkCount)} 个 (最低 ${String(DEFAULT_BUNDLE_BUDGET.minJsChunkCount)} 个)，总计 ${formatKb(report.totalJsRawBytes)} (gzip ${formatKb(report.totalJsGzipBytes)})`,
  )

  if (!report.ok) {
    console.error('[bundle-gate] 首屏体积门禁未通过：')
    for (const violation of report.violations) {
      console.error(`  - ${violation}`)
    }
    process.exitCode = 1
    return
  }

  console.log('[bundle-gate] PASS')
}

main()
