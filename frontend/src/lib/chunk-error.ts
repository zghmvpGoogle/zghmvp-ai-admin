/**
 * 检测动态分包加载失败（如发版后旧版本 JS/CSS 分片被替换或弱网拉取分片失败）。
 */

const CHUNK_LOAD_ERROR_PATTERNS: readonly RegExp[] = [
  /Failed to fetch dynamically imported module/i,
  /error loading dynamically imported module/i,
  /Importing a module script failed/i,
  /Unable to preload CSS/i,
  /Loading chunk [\w-]+ failed/i,
  /Loading CSS chunk [\w-]+ failed/i,
]

export function isChunkLoadError(error: unknown, seen: Set<unknown> = new Set()): boolean {
  if (error == null || seen.has(error)) {
    return false
  }
  seen.add(error)

  if (error instanceof Error) {
    if (error.name === 'ChunkLoadError') {
      return true
    }
    if (CHUNK_LOAD_ERROR_PATTERNS.some((pattern) => pattern.test(error.message))) {
      return true
    }
    if ('cause' in error && error.cause !== undefined) {
      return isChunkLoadError(error.cause, seen)
    }
    return false
  }

  if (typeof error === 'string') {
    return CHUNK_LOAD_ERROR_PATTERNS.some((pattern) => pattern.test(error))
  }

  return false
}
