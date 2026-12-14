import { describe, expect, it } from 'vitest'

import {
  DEFAULT_BUNDLE_BUDGET,
  evaluateBundleBudget,
  extractInitialJsAssetNames,
  type JsAssetMetric,
} from '@/lib/bundle-budget'

function makeChunkList(count: number, entryOverrides?: Partial<JsAssetMetric>): JsAssetMetric[] {
  const chunks: JsAssetMetric[] = [
    {
      fileName: 'index-abc123.js',
      rawBytes: 720_000,
      gzipBytes: 215_000,
      isInitial: true,
      sources: ['src/main.tsx', 'src/app/router.tsx', 'src/routes/__root.tsx'],
      ...entryOverrides,
    },
  ]
  for (let i = 1; i < count; i += 1) {
    chunks.push({
      fileName: `chunk-${String(i)}.js`,
      rawBytes: 20_000,
      gzipBytes: 6_000,
      isInitial: false,
    })
  }
  return chunks
}

describe('首屏包体积与代码分割门禁 (E-08)', () => {
  it('能从 dist/index.html 准确解析入口脚本与静态 modulepreload JS 清单', () => {
    const html = `
      <!doctype html>
      <html>
        <head>
          <script type="module" crossorigin src="/assets/index-AAA.js"></script>
          <link rel="modulepreload" crossorigin href="/assets/rolldown-runtime-BBB.js">
          <link href="/assets/vendor-CCC.js" rel="modulepreload">
          <link rel="stylesheet" crossorigin href="/assets/index-DDD.css">
        </head>
      </html>
    `
    expect(extractInitialJsAssetNames(html)).toEqual(['index-AAA.js', 'rolldown-runtime-BBB.js', 'vendor-CCC.js'])
  })

  it('在预算范围内且无按需模块泄漏时校验通过', () => {
    const report = evaluateBundleBudget(makeChunkList(100), DEFAULT_BUNDLE_BUDGET)
    expect(report.ok).toBe(true)
    expect(report.violations).toEqual([])
    expect(report.initialRawBytes).toBe(720_000)
    expect(report.initialGzipBytes).toBe(215_000)
    expect(report.jsChunkCount).toBe(100)
  })

  it('首屏 JS 原始体积或 gzip 体积超过预算时失败', () => {
    const rawReport = evaluateBundleBudget(
      makeChunkList(100, { rawBytes: DEFAULT_BUNDLE_BUDGET.maxInitialJsRawBytes + 1 }),
      DEFAULT_BUNDLE_BUDGET,
    )
    expect(rawReport.ok).toBe(false)
    expect(rawReport.violations.some((msg) => msg.includes('原始体积超限'))).toBe(true)

    const gzipReport = evaluateBundleBudget(
      makeChunkList(100, { gzipBytes: DEFAULT_BUNDLE_BUDGET.maxInitialJsGzipBytes + 1 }),
      DEFAULT_BUNDLE_BUDGET,
    )
    expect(gzipReport.ok).toBe(false)
    expect(gzipReport.violations.some((msg) => msg.includes('gzip 体积超限'))).toBe(true)
  })

  it('JS 分片数跌破最低阈值（路由分割失效回归）时失败', () => {
    const report = evaluateBundleBudget(makeChunkList(DEFAULT_BUNDLE_BUDGET.minJsChunkCount - 1), DEFAULT_BUNDLE_BUDGET)
    expect(report.ok).toBe(false)
    expect(report.violations.some((msg) => msg.includes('JS 分片数过少'))).toBe(true)
  })

  it('首屏分片 sourcemap 混入禁止的重量级库或业务页时失败', () => {
    const report = evaluateBundleBudget(
      makeChunkList(100, {
        sources: [
          'src/main.tsx',
          'node_modules/.pnpm/@tiptap+core/node_modules/@tiptap/core/index.js',
          'node_modules/.pnpm/echarts@6.1.0/node_modules/echarts/core.js',
          'src/api/generated/zod/users/users.zod.ts',
          'src/features/users/components/UsersPage.tsx',
        ],
      }),
      DEFAULT_BUNDLE_BUDGET,
    )
    expect(report.ok).toBe(false)
    expect(report.violations.some((msg) => msg.includes('@tiptap/'))).toBe(true)
    expect(report.violations.some((msg) => msg.includes('echarts'))).toBe(true)
    expect(report.violations.some((msg) => msg.includes('src/api/generated/zod/'))).toBe(true)
    expect(report.violations.some((msg) => msg.includes('UsersPage.tsx'))).toBe(true)
  })

  it.each(['@xyflow/react', 'elkjs', '@antv/s2', 'monaco-editor'])('首屏禁止加载 %s', (name) => {
    const report = evaluateBundleBudget(makeChunkList(100, { sources: [`node_modules/${name}/index.js`] }))
    expect(report.ok).toBe(false)
    expect(report.violations.some((msg) => msg.includes(name))).toBe(true)
  })

  it('缺少首屏入口 JS 时直接失败', () => {
    const report = evaluateBundleBudget(
      [{ fileName: 'lazy-1.js', rawBytes: 10_000, gzipBytes: 3_000, isInitial: false }],
      DEFAULT_BUNDLE_BUDGET,
    )
    expect(report.ok).toBe(false)
    expect(report.violations.some((msg) => msg.includes('未在 dist/index.html 中发现任何首屏 JS 入口脚本'))).toBe(true)
  })
})

it.each([undefined, [], [''], ['src/main.tsx', ' ']].map((sources) => ({ sources })))(
  '首屏映射缺失或来源无效时拒绝构建 $sources',
  ({ sources }) => {
    const report = evaluateBundleBudget(makeChunkList(100, { sources }))
    expect(report.ok).toBe(false)
    expect(report.violations.join(' ')).toContain('index-abc123.js')
  },
)
