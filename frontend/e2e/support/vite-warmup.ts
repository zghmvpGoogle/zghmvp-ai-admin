// 全栈夹具把环境交给用例前，按浏览器的方式抓取 Vite 开发服务器的整张模块图（含 TanStack Router 按路由拆分的
// 懒加载分包 `?tsr-split=` 及其依赖），让每个模块在环境准备阶段就完成首次转换（React Compiler 转换较重）。
// 不预热时，用例首次进入某个路由要在 5 秒断言窗口里等一串逐级发现的冷转换；Vite 自带的 server.warmup
// 只会沿静态导入预转换，到不了动态导入的路由分包。

// Vite 改写后的导入都是以 / 开头的绝对路径：静态 import/export … from、副作用 import、动态 import()
const MODULE_IMPORT_PATTERN = /(?:\bfrom\s*|\bimport\s*\(?\s*)["'](\/[^"'\s]+)["']/g
const HTML_MODULE_SCRIPT_PATTERN = /<script[^>]*\btype="module"[^>]*\bsrc="(\/[^"]+)"/g
const DEFAULT_CONCURRENCY = 8
const REQUEST_TIMEOUT_MS = 60_000

export interface ViteWarmupResult {
  modules: number
  elapsedMs: number
}

export function extractModuleImports(source: string): string[] {
  return [...source.matchAll(MODULE_IMPORT_PATTERN)].map((match) => match[1])
}

/** 从入口 HTML 出发抓取全部可达模块；任一模块返回非 2xx/304 即抛错（转换失败是真实问题，不吞掉）。 */
export async function warmViteModuleGraph(
  baseURL: string,
  options?: { concurrency?: number },
): Promise<ViteWarmupResult> {
  const startedAt = Date.now()
  const htmlResponse = await fetch(`${baseURL}/`, { signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS) })
  if (!htmlResponse.ok) {
    throw new Error(`预热 Vite 模块图失败：入口页面 HTTP ${String(htmlResponse.status)}`)
  }
  const html = await htmlResponse.text()
  const queue = [...html.matchAll(HTML_MODULE_SCRIPT_PATTERN)].map((match) => match[1])
  if (queue.length === 0) {
    throw new Error('预热 Vite 模块图失败：入口页面没有 type="module" 脚本')
  }
  const seen = new Set<string>(queue)

  const fetchModule = async (path: string): Promise<void> => {
    const response = await fetch(`${baseURL}${path}`, { signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS) })
    const body = await response.text()
    if (!response.ok) {
      throw new Error(`预热 Vite 模块图失败：${path} 返回 HTTP ${String(response.status)}：${body.slice(0, 500)}`)
    }
    for (const imported of extractModuleImports(body)) {
      if (!seen.has(imported)) {
        seen.add(imported)
        queue.push(imported)
      }
    }
  }

  const concurrency = options?.concurrency ?? DEFAULT_CONCURRENCY
  const inFlight = new Set<Promise<void>>()
  // 首个失败记在对象里：在回调中赋值，直接用局部变量会被类型收窄成恒为 null
  const failure: { error: Error | null } = { error: null }
  while ((queue.length > 0 && failure.error === null) || inFlight.size > 0) {
    while (queue.length > 0 && failure.error === null && inFlight.size < concurrency) {
      const path = queue.shift() as string
      const task: Promise<void> = fetchModule(path)
        .catch((error: unknown) => {
          failure.error ??= error instanceof Error ? error : new Error('预热 Vite 模块图失败', { cause: error })
        })
        .finally(() => {
          inFlight.delete(task)
        })
      inFlight.add(task)
    }
    await Promise.race(inFlight)
  }
  if (failure.error !== null) {
    throw failure.error
  }
  return { modules: seen.size, elapsedMs: Date.now() - startedAt }
}
