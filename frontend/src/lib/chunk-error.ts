import { createStore } from 'zustand/vanilla'

/**
 * 检测动态分包加载失败（如发版后旧版本 JS/CSS/Zod 契约分片被替换或弱网拉取分片失败），
 * 并维护全局「页面已更新，请刷新」阻断提示状态，防止服务端已落库的写操作被误报为通用失败诱发重复提交。
 */

const CHUNK_LOAD_ERROR_PATTERNS: readonly RegExp[] = [
  /Failed to fetch dynamically imported module/i,
  /error loading dynamically imported module/i,
  /Importing a module script failed/i,
  /Unable to preload CSS/i,
  /Loading chunk [\w-]+ failed/i,
  /Loading CSS chunk [\w-]+ failed/i,
]

export const CHUNK_RELOAD_READ_MESSAGE = '页面已更新，请刷新页面后继续操作。'
export const CHUNK_RELOAD_MUTATION_SUCCEEDED_MESSAGE =
  '刚才提交的操作已在服务端执行成功，请勿重复提交。页面已更新，请刷新页面查看最新结果。'

export class SchemaChunkLoadError extends Error {
  readonly status: number
  readonly method: string
  readonly operationId: string
  readonly mutationSucceeded: boolean

  constructor(options: {
    status: number
    method: string
    operationId: string
    mutationSucceeded: boolean
    cause: unknown
  }) {
    super(options.mutationSucceeded ? CHUNK_RELOAD_MUTATION_SUCCEEDED_MESSAGE : CHUNK_RELOAD_READ_MESSAGE, {
      cause: options.cause,
    })
    this.name = 'ChunkLoadError'
    this.status = options.status
    this.method = options.method
    this.operationId = options.operationId
    this.mutationSucceeded = options.mutationSucceeded
  }
}

export function isSchemaChunkLoadError(error: unknown): error is SchemaChunkLoadError {
  return error instanceof SchemaChunkLoadError
}

export function isChunkLoadError(error: unknown, seen: Set<unknown> = new Set()): boolean {
  if (error == null || seen.has(error)) {
    return false
  }
  seen.add(error)

  if (error instanceof SchemaChunkLoadError) {
    return true
  }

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

export function resolveUnexpectedErrorMessage(error: unknown, fallbackMessage: string): string {
  if (error instanceof SchemaChunkLoadError) {
    return error.message
  }
  if (isChunkLoadError(error)) {
    return CHUNK_RELOAD_READ_MESSAGE
  }
  return fallbackMessage
}

export interface ChunkReloadPromptState {
  readonly isOpen: boolean
  readonly mutationSucceeded: boolean
}

export const chunkReloadStore = createStore<ChunkReloadPromptState>(() => ({
  isOpen: false,
  mutationSucceeded: false,
}))

export function notifyChunkReloadRequired(options?: { mutationSucceeded?: boolean }): void {
  const nextMutationSucceeded = Boolean(options?.mutationSucceeded)
  chunkReloadStore.setState((prev) => ({
    isOpen: true,
    mutationSucceeded: prev.mutationSucceeded || nextMutationSucceeded,
  }))
}

export function resetChunkReloadPrompt(): void {
  chunkReloadStore.setState({ isOpen: false, mutationSucceeded: false })
}
