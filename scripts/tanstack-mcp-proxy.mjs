#!/usr/bin/env node
/**
 * Antigravity（agy）使用的 TanStack 远程 MCP stdio 桥接脚本。
 *
 * 原因：Antigravity 的 .agents/mcp_config.json 不会在 headers 中展开 ${ENV_VAR}
 * （会按字面量发送 "${TANSTACK_API_KEY}"），但会向 stdio 子进程继承父环境中的
 * TANSTACK_API_KEY（由 scripts/with-agent-env.sh agy 从 .env.local 注入）。
 *
 * 本脚本零外部依赖（基于 Node 26 内置 fetch），将标准输入/输出上的换行分隔 JSON-RPC
 * 消息转发到固定的 Streamable HTTP 端点 https://tanstack.com/api/mcp。
 * 绝不向 stdout/stderr 打印 TANSTACK_API_KEY。
 */

import { realpathSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

export const TANSTACK_MCP_URL = 'https://tanstack.com/api/mcp'
const DEFAULT_TIMEOUT_MS = 30_000

/**
 * 解析 Streamable HTTP 返回的 text/event-stream（SSE）响应体，提取所有非空 data 事件。
 */
export function parseSseEvents(text) {
  const events = []
  let dataLines = []

  const flush = () => {
    if (dataLines.length > 0) {
      const payload = dataLines.join('\n').trim()
      if (payload.length > 0) {
        events.push(payload)
      }
      dataLines = []
    }
  }

  for (const rawLine of text.split(/\r?\n/)) {
    if (rawLine === '') {
      flush()
      continue
    }
    if (rawLine.startsWith(':')) {
      continue
    }
    if (rawLine.startsWith('data:')) {
      const value = rawLine.slice(5)
      dataLines.push(value.startsWith(' ') ? value.slice(1) : value)
    }
  }
  flush()

  return events
}

function makeJsonRpcError(id, code, message) {
  return {
    jsonrpc: '2.0',
    id,
    error: { code, message },
  }
}

function normalizeJsonRpcErrorId(payload, fallbackId) {
  if (
    payload &&
    typeof payload === 'object' &&
    !Array.isArray(payload) &&
    'error' in payload &&
    (payload.id === null || payload.id === undefined) &&
    fallbackId !== undefined
  ) {
    return { ...payload, id: fallbackId }
  }
  return payload
}

/**
 * 创建可测试的 stdio ↔ Streamable HTTP 桥接处理器。
 */
export function createTanStackMcpBridge({
  url = TANSTACK_MCP_URL,
  apiKey = process.env.TANSTACK_API_KEY ?? '',
  fetchImpl = globalThis.fetch,
  timeoutMs = DEFAULT_TIMEOUT_MS,
  writeLine = (line) => {
    process.stdout.write(`${line}\n`)
  },
  logError = (msg) => {
    process.stderr.write(`[tanstack-mcp-proxy] ${msg}\n`)
  },
} = {}) {
  let sessionId = null
  let protocolVersion = null

  function emitPayload(payload, fallbackId) {
    if (Array.isArray(payload)) {
      for (const item of payload) {
        emitPayload(item, fallbackId)
      }
      return
    }
    if (payload && typeof payload === 'object') {
      if (typeof payload.result?.protocolVersion === 'string') {
        protocolVersion = payload.result.protocolVersion
      }
      const normalized = normalizeJsonRpcErrorId(payload, fallbackId)
      writeLine(JSON.stringify(normalized))
    }
  }

  async function handleLine(rawLine) {
    const trimmed = rawLine.trim()
    if (!trimmed) return

    let message
    try {
      message = JSON.parse(trimmed)
    } catch {
      writeLine(JSON.stringify(makeJsonRpcError(null, -32700, 'Parse error')))
      return
    }

    const requestId =
      message && typeof message === 'object' && !Array.isArray(message) && Object.hasOwn(message, 'id')
        ? message.id
        : undefined
    const isNotification = requestId === undefined

    const headers = {
      'Content-Type': 'application/json',
      Accept: 'application/json, text/event-stream',
    }
    const trimmedKey = typeof apiKey === 'string' ? apiKey.trim() : ''
    if (trimmedKey.length > 0) {
      headers.Authorization = `Bearer ${trimmedKey}`
    }
    if (sessionId) {
      headers['Mcp-Session-Id'] = sessionId
    }
    if (protocolVersion) {
      headers['MCP-Protocol-Version'] = protocolVersion
    }

    let response
    try {
      response = await fetchImpl(url, {
        method: 'POST',
        headers,
        body: JSON.stringify(message),
        signal: AbortSignal.timeout(timeoutMs),
      })
    } catch (err) {
      const reason = err instanceof Error ? err.message : 'Network error'
      if (!isNotification) {
        writeLine(JSON.stringify(makeJsonRpcError(requestId, -32000, `TanStack MCP request failed: ${reason}`)))
      } else {
        logError(`notification failed: ${reason}`)
      }
      return
    }

    const nextSessionId = response.headers.get('mcp-session-id')
    if (nextSessionId) {
      sessionId = nextSessionId
    }

    if (response.status === 202 || response.status === 204) {
      return
    }

    const contentType = (response.headers.get('content-type') ?? '').toLowerCase()
    const bodyText = await response.text()

    if (contentType.includes('text/event-stream')) {
      for (const data of parseSseEvents(bodyText)) {
        try {
          emitPayload(JSON.parse(data), requestId)
        } catch {
          logError('ignored non-JSON SSE event from TanStack MCP')
        }
      }
      return
    }

    if (bodyText.trim().length > 0) {
      try {
        const parsed = JSON.parse(bodyText)
        if (!isNotification || response.ok) {
          emitPayload(parsed, requestId)
        } else {
          logError(`HTTP ${response.status} for notification`)
        }
        return
      } catch {
        // 回退到下方 HTTP 错误包装
      }
    }

    if (!response.ok) {
      if (!isNotification) {
        writeLine(
          JSON.stringify(makeJsonRpcError(requestId, -32000, `TanStack MCP HTTP ${response.status}`)),
        )
      } else {
        logError(`HTTP ${response.status} for notification`)
      }
    }
  }

  return { handleLine }
}

function runStdioBridge() {
  const bridge = createTanStackMcpBridge({ url: TANSTACK_MCP_URL })
  const pending = new Set()
  let buffer = ''
  let ended = false

  const maybeExit = () => {
    if (ended && pending.size === 0) {
      process.exit(0)
    }
  }

  const enqueueLine = (line) => {
    const task = bridge
      .handleLine(line)
      .catch((err) => {
        const reason = err instanceof Error ? err.message : 'Unexpected bridge error'
        process.stderr.write(`[tanstack-mcp-proxy] ${reason}\n`)
      })
      .finally(() => {
        pending.delete(task)
        maybeExit()
      })
    pending.add(task)
  }

  process.stdin.setEncoding('utf8')
  process.stdin.on('data', (chunk) => {
    buffer += chunk
    const lines = buffer.split(/\r?\n/)
    buffer = lines.pop() ?? ''
    for (const line of lines) {
      enqueueLine(line)
    }
  })

  process.stdin.on('end', () => {
    if (buffer.trim().length > 0) {
      enqueueLine(buffer)
      buffer = ''
    }
    ended = true
    maybeExit()
  })
}

function isMainModule() {
  if (!process.argv[1]) return false
  try {
    return realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url))
  } catch {
    return false
  }
}

if (isMainModule()) {
  runStdioBridge()
}
