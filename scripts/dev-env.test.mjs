import assert from 'node:assert/strict'
import { execFileSync, spawn } from 'node:child_process'
import {
  chmodSync,
  copyFileSync,
  existsSync,
  lstatSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  readlinkSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs'
import http from 'node:http'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { Writable } from 'node:stream'
import test from 'node:test'
import { fileURLToPath, pathToFileURL } from 'node:url'
import {
  createSseParser,
  createStdoutLineWriter,
  createTanStackMcpBridge,
  isValidJsonRpcMessage,
  parseSseEvents,
  TANSTACK_MCP_URL,
} from './tanstack-mcp-proxy.mjs'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')

function parseToml(filePath) {
  const py = 'import json, sys, tomllib; print(json.dumps(tomllib.load(open(sys.argv[1], "rb"))))'
  const out = execFileSync('uv', ['run', '--project', path.join(ROOT, 'backend'), 'python', '-c', py, filePath], {
    encoding: 'utf8',
  })
  return JSON.parse(out)
}

test('四客户端 MCP 配置语法有效且版本完全一致', () => {
  const claudeMcp = JSON.parse(readFileSync(path.join(ROOT, '.mcp.json'), 'utf8'))
  const agyMcp = JSON.parse(readFileSync(path.join(ROOT, '.agents/mcp_config.json'), 'utf8'))
  const codexToml = parseToml(path.join(ROOT, '.codex/config.toml'))
  const grokToml = parseToml(path.join(ROOT, '.grok/config.toml'))

  const expectedServers = ['heroui-react', 'playwright', 'react-aria', 'tanstack']
  assert.deepEqual(Object.keys(claudeMcp.mcpServers).sort(), expectedServers)
  assert.deepEqual(Object.keys(agyMcp.mcpServers).sort(), expectedServers)
  assert.deepEqual(Object.keys(codexToml.mcp_servers).sort(), expectedServers)
  assert.deepEqual(Object.keys(grokToml.mcp_servers).sort(), expectedServers)

  const expectedStdio = {
    'heroui-react': { command: 'npx', args: ['-y', '@heroui/react-mcp@1.2.0'] },
    'react-aria': { command: 'npx', args: ['-y', '@react-aria/mcp@1.2.1'] },
    playwright: { command: 'npx', args: ['-y', '@playwright/mcp@0.0.86'] },
  }

  for (const [name, expected] of Object.entries(expectedStdio)) {
    for (const [label, cfg] of [
      ['.mcp.json', claudeMcp.mcpServers[name]],
      ['.agents/mcp_config.json', agyMcp.mcpServers[name]],
      ['.codex/config.toml', codexToml.mcp_servers[name]],
      ['.grok/config.toml', grokToml.mcp_servers[name]],
    ]) {
      assert.equal(cfg.command, expected.command, `${label} ${name}.command`)
      assert.deepEqual(cfg.args, expected.args, `${label} ${name}.args`)
    }
    assert.equal(grokToml.mcp_servers[name].enabled, true)
  }

  // TanStack 远程 MCP 在四客户端的接入口径
  assert.equal(claudeMcp.mcpServers.tanstack.type, 'http')
  assert.equal(claudeMcp.mcpServers.tanstack.url, TANSTACK_MCP_URL)
  assert.equal(claudeMcp.mcpServers.tanstack.headers.Authorization, 'Bearer ${TANSTACK_API_KEY:-}')

  assert.equal(codexToml.mcp_servers.tanstack.url, TANSTACK_MCP_URL)
  assert.equal(codexToml.mcp_servers.tanstack.bearer_token_env_var, 'TANSTACK_API_KEY')

  assert.equal(grokToml.mcp_servers.tanstack.url, TANSTACK_MCP_URL)
  assert.equal(grokToml.mcp_servers.tanstack.bearer_token_env_var, 'TANSTACK_API_KEY')
  assert.equal(grokToml.mcp_servers.tanstack.enabled, true)

  // Antigravity mcp_config.json 不展开 ${ENV_VAR}，tanstack 经本地 stdio 桥接转发到固定 URL
  assert.equal(agyMcp.mcpServers.tanstack.command, 'sh')
  assert.equal(agyMcp.mcpServers.tanstack.args[0], '-c')
  assert.match(agyMcp.mcpServers.tanstack.args[1], /git rev-parse --show-toplevel/)
  assert.match(agyMcp.mcpServers.tanstack.args[1], /scripts\/tanstack-mcp-proxy\.mjs/)
  assert.equal(TANSTACK_MCP_URL, 'https://tanstack.com/api/mcp')

  // 禁止 @latest（检查解析后的配置值，避免误伤“不用 @latest”注释）
  for (const [label, parsed] of [
    ['.mcp.json', claudeMcp],
    ['.codex/config.toml', codexToml],
    ['.grok/config.toml', grokToml],
    ['.agents/mcp_config.json', agyMcp],
  ]) {
    assert.doesNotMatch(JSON.stringify(parsed), /@latest\b/, `${label} 不得使用 @latest`)
  }
  const agyRaw = readFileSync(path.join(ROOT, '.agents/mcp_config.json'), 'utf8')
  assert.doesNotMatch(agyRaw, /\$\{[^}]+\}/, '.agents/mcp_config.json 不得写 ${ENV_VAR}（Antigravity 不展开）')
})

test('规则文件与技能目录完整、无失效软链、适配四客户端', () => {
  const expectedSkills = [
    'ai-sdk',
    'ask-matt',
    'attach-db',
    'better-accessibility',
    'better-colors',
    'better-interface',
    'better-layout',
    'better-motion',
    'better-typography',
    'better-ui',
    'better-writing',
    'break',
    'build-design',
    'building-pydantic-ai-agents',
    'code-review',
    'codebase-design',
    'convert-file',
    'diagnosing-bugs',
    'domain-modeling',
    'duckdb-docs',
    'explain-interface',
    'grill-me',
    'grill-with-docs',
    'grilling',
    'handoff',
    'heroui-react',
    'heroui-theming',
    'implement',
    'implement-spec',
    'improve-codebase-architecture',
    'interface-review',
    'polars',
    'pr',
    'prototype',
    'query',
    'react-aria',
    'read-file',
    'research',
    'retro',
    'setup-matt-pocock-skills',
    'state-machine',
    'streamdown',
    'tdd',
    'teach',
    'to-questionnaire',
    'to-spec',
    'to-tickets',
    'triage',
    'variant',
    'wait-what',
    'wayfinder',
    'wizard',
    'writing-for-agents',
  ]

  const agentsSkillsDir = path.join(ROOT, '.agents/skills')
  const claudeSkillsDir = path.join(ROOT, '.claude/skills')

  const actualAgentsSkills = readdirSync(agentsSkillsDir).sort()
  const actualClaudeSkills = readdirSync(claudeSkillsDir).sort()
  assert.deepEqual(actualAgentsSkills, expectedSkills)
  assert.deepEqual(actualClaudeSkills, expectedSkills)

  const seenNames = new Set()
  for (const skill of expectedSkills) {
    const skillMd = path.join(agentsSkillsDir, skill, 'SKILL.md')
    assert.ok(existsSync(skillMd), `缺少 ${skillMd}`)
    const content = readFileSync(skillMd, 'utf8')
    const fm = content.match(/^---\r?\n([\s\S]*?)\r?\n---/)
    assert.ok(fm, `${skill} SKILL.md 缺少 frontmatter`)
    const nameMatch = fm[1].match(/^name:\s*['"]?([^\s'"]+)['"]?\s*$/m)
    assert.ok(nameMatch, `${skill} SKILL.md 缺少 name`)
    assert.equal(nameMatch[1], skill, `${skill} SKILL.md name 应与目录名一致`)
    assert.ok(!seenNames.has(nameMatch[1]), `技能名重复：${nameMatch[1]}`)
    seenNames.add(nameMatch[1])
    assert.match(fm[1], /^description:\s*\S+/m, `${skill} SKILL.md 缺少 description`)

    const linkPath = path.join(claudeSkillsDir, skill)
    assert.ok(lstatSync(linkPath).isSymbolicLink(), `.claude/skills/${skill} 应为软链`)
    assert.equal(readlinkSync(linkPath), `../../.agents/skills/${skill}`)
    assert.ok(statSync(linkPath).isDirectory(), `.claude/skills/${skill} 软链目标无效`)
  }

  const skillsLock = JSON.parse(readFileSync(path.join(ROOT, 'skills-lock.json'), 'utf8'))
  const expectedLocked = expectedSkills.filter((s) => !['heroui-react', 'heroui-theming'].includes(s))
  assert.deepEqual(Object.keys(skillsLock.skills).sort(), expectedLocked)

  for (const rel of [
    'docs/licenses/README.md',
    'docs/licenses/duckdb-skills.LICENSE',
    'docs/licenses/jakubkrehel-skills.LICENSE',
    'docs/licenses/mattpocock-skills.LICENSE',
  ]) {
    assert.ok(existsSync(path.join(ROOT, rel)), `缺少第三方许可文件 ${rel}`)
  }

  for (const rel of ['AGENTS.md', 'CLAUDE.md', 'frontend/AGENTS.md', 'backend/AGENTS.md']) {
    const text = readFileSync(path.join(ROOT, rel), 'utf8')
    assert.ok(text.length > 0 && text.length < 10_000, `${rel} 应非空且低于 Grok 10,000 字符单文件上限`)
  }

  for (const rel of ['CLAUDE.md', 'frontend/CLAUDE.md', 'backend/CLAUDE.md']) {
    const text = readFileSync(path.join(ROOT, rel), 'utf8')
    assert.match(text, /@AGENTS\.md/, `${rel} 应引用 @AGENTS.md`)
  }

  const frontendAgents = readFileSync(path.join(ROOT, 'frontend/AGENTS.md'), 'utf8')
  assert.match(frontendAgents, /<!-- intent-skills:start -->[\s\S]*<!-- intent-skills:end -->/)
  const frontendPkg = JSON.parse(readFileSync(path.join(ROOT, 'frontend/package.json'), 'utf8'))
  assert.equal(frontendPkg.intent.skills.length, 6)
})

test('scripts/with-agent-env.sh 安全解析 .env.local 并支持四客户端与 g 别名', () => {
  execFileSync('bash', ['-n', path.join(ROOT, 'scripts/with-agent-env.sh')])

  const tmp = mkdtempSync(path.join(tmpdir(), 'with-agent-env-test-'))
  try {
    const scriptsDir = path.join(tmp, 'scripts')
    const binDir = path.join(tmp, 'bin')
    mkdirSync(scriptsDir, { recursive: true })
    mkdirSync(binDir, { recursive: true })

    const scriptCopy = path.join(scriptsDir, 'with-agent-env.sh')
    copyFileSync(path.join(ROOT, 'scripts/with-agent-env.sh'), scriptCopy)
    chmodSync(scriptCopy, 0o755)

    // 为四个客户端构造假可执行文件，打印自身名字、参数和关键环境变量
    for (const cli of ['claude', 'codex', 'grok', 'agy']) {
      const binPath = path.join(binDir, cli)
      writeFileSync(
        binPath,
        `#!/usr/bin/env node
console.log(JSON.stringify({
  cli: ${JSON.stringify(cli)},
  argv: process.argv.slice(2),
  tanstack: process.env.TANSTACK_API_KEY ?? null,
  devKey: process.env.DEV_AI_API_KEY ?? null,
  devBase: process.env.DEV_AI_BASE_URL ?? null,
  devModel: process.env.DEV_AI_MODEL ?? null,
  multiline: process.env.MULTILINE_NOTE ?? null,
}));
`,
      )
      chmodSync(binPath, 0o755)
    }

    const baseEnv = {
      ...process.env,
      PATH: `${binDir}:${process.env.PATH ?? ''}`,
    }
    delete baseEnv.TANSTACK_API_KEY
    delete baseEnv.DEV_AI_API_KEY
    delete baseEnv.DEV_AI_BASE_URL
    delete baseEnv.DEV_AI_MODEL
    delete baseEnv.MULTILINE_NOTE

    // 1. --help 与无参数 / 未知命令行为
    const helpOut = execFileSync(scriptCopy, ['--help'], { env: baseEnv, encoding: 'utf8' })
    for (const name of ['claude', 'codex', 'grok', 'agy']) {
      assert.match(helpOut, new RegExp(`\\b${name}\\b`))
    }

    assert.throws(() => execFileSync(scriptCopy, [], { env: baseEnv, stdio: 'pipe' }), (err) => err.status === 2)
    assert.throws(
      () => execFileSync(scriptCopy, ['--'], { env: baseEnv, stdio: 'pipe' }),
      (err) => err.status === 2,
    )
    assert.throws(
      () => execFileSync(scriptCopy, ['nonexistent-agent-cli-xyz'], { env: baseEnv, stdio: 'pipe' }),
      (err) => err.status === 127,
    )

    // 2. 无 .env.local 时照常启动，不注入 TANSTACK_API_KEY
    const noEnvRes = JSON.parse(execFileSync(scriptCopy, ['agy', '--version'], { env: baseEnv, encoding: 'utf8' }))
    assert.deepEqual(noEnvRes, {
      cli: 'agy',
      argv: ['--version'],
      tanstack: null,
      devKey: null,
      devBase: null,
      devModel: null,
      multiline: null,
    })

    // 3. 含 CRLF、多行引号诱饵、行尾注释、等号值的 .env.local
    const envContent = [
      'DEV_AI_BASE_URL=http://example.invalid/v1',
      'DEV_AI_API_KEY=secret-must-not-leak',
      'DEV_AI_MODEL=test-model',
      'MULTILINE_NOTE="line one',
      'TANSTACK_API_KEY=decoy-inside-multiline',
      'line three"',
      'TANSTACK_API_KEY=real=token==value # trailing comment',
      '',
    ].join('\r\n')
    writeFileSync(path.join(tmp, '.env.local'), envContent, 'utf8')

    for (const [invoked, expectedCli] of [
      ['claude', 'claude'],
      ['codex', 'codex'],
      ['grok', 'grok'],
      ['g', 'grok'],
      ['agy', 'agy'],
    ]) {
      const out = execFileSync(scriptCopy, [invoked, '--flag', 'arg with spaces'], {
        env: baseEnv,
        encoding: 'utf8',
      })
      const parsed = JSON.parse(out)
      assert.equal(parsed.cli, expectedCli)
      assert.deepEqual(parsed.argv, ['--flag', 'arg with spaces'])
      assert.equal(parsed.tanstack, 'real=token==value')
      assert.equal(parsed.devKey, null)
      assert.equal(parsed.devBase, null)
      assert.equal(parsed.devModel, null)
      assert.equal(parsed.multiline, null)
    }

    // 4. -- 分隔符透传
    const sepOut = JSON.parse(
      execFileSync(scriptCopy, ['--', 'g', '-p', 'hello world'], { env: baseEnv, encoding: 'utf8' }),
    )
    assert.equal(sepOut.cli, 'grok')
    assert.deepEqual(sepOut.argv, ['-p', 'hello world'])
    assert.equal(sepOut.tanstack, 'real=token==value')

    // 5. 空值 TANSTACK_API_KEY= 不导出空字符串
    writeFileSync(path.join(tmp, '.env.local'), 'TANSTACK_API_KEY=\n', 'utf8')
    const emptyOut = JSON.parse(execFileSync(scriptCopy, ['codex'], { env: baseEnv, encoding: 'utf8' }))
    assert.equal(emptyOut.tanstack, null)
  } finally {
    rmSync(tmp, { recursive: true, force: true })
  }
})

test('scripts/tanstack-mcp-proxy.mjs 支持 JSON/SSE/会话头/401 错误映射且不泄露密钥', async () => {
  assert.deepEqual(
    parseSseEvents(': comment\nevent: message\ndata: {"a":1}\n\ndata: {"b":\ndata: 2}\n\n'),
    ['{"a":1}', '{"b":\n2}'],
  )

  const receivedRequests = []
  const server = http.createServer((req, res) => {
    let body = ''
    req.on('data', (chunk) => {
      body += chunk
    })
    req.on('end', () => {
      const msg = JSON.parse(body)
      receivedRequests.push({
        method: msg.method,
        auth: req.headers.authorization ?? null,
        sessionId: req.headers['mcp-session-id'] ?? null,
        protocolVersion: req.headers['mcp-protocol-version'] ?? null,
        accept: req.headers.accept ?? null,
      })

      if (!req.headers.authorization) {
        res.writeHead(401, { 'content-type': 'application/json' })
        res.end(
          JSON.stringify({
            jsonrpc: '2.0',
            error: { code: -32001, message: 'Authentication required' },
            id: null,
          }),
        )
        return
      }

      if (msg.method === 'initialize') {
        res.writeHead(200, {
          'content-type': 'application/json',
          'mcp-session-id': 'sess-42',
        })
        res.end(
          JSON.stringify({
            jsonrpc: '2.0',
            id: msg.id,
            result: {
              protocolVersion: '2025-03-26',
              capabilities: { tools: {} },
              serverInfo: { name: 'mock-tanstack', version: '1.0.0' },
            },
          }),
        )
        return
      }

      if (msg.method === 'notifications/initialized') {
        res.writeHead(202)
        res.end()
        return
      }

      if (msg.method === 'tools/list') {
        res.writeHead(200, { 'content-type': 'text/event-stream' })
        res.end(`event: message\ndata: ${JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { tools: [{ name: 'tanstack_doc' }] } })}\n\n`)
        return
      }

      res.writeHead(500, { 'content-type': 'text/plain' })
      res.end('boom')
    })
  })

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()
  const mockUrl = `http://127.0.0.1:${port}/mcp`

  try {
    // A. 带密钥：initialize (JSON) -> notifications/initialized (202) -> tools/list (SSE)
    const stdoutA = []
    const stderrA = []
    const secret = 'ts-secret-do-not-print'
    const bridgeA = createTanStackMcpBridge({
      url: mockUrl,
      apiKey: secret,
      writeLine: (line) => stdoutA.push(line),
      logError: (msg) => stderrA.push(msg),
    })

    await bridgeA.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize', params: {} }))
    await bridgeA.handleLine(JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }))
    await bridgeA.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'tools/list' }))
    await bridgeA.handleLine('not-valid-json')

    assert.equal(stdoutA.length, 3)
    assert.equal(JSON.parse(stdoutA[0]).result.serverInfo.name, 'mock-tanstack')
    assert.equal(JSON.parse(stdoutA[1]).result.tools[0].name, 'tanstack_doc')
    assert.equal(JSON.parse(stdoutA[2]).error.code, -32700)

    assert.equal(receivedRequests[0].auth, `Bearer ${secret}`)
    assert.match(receivedRequests[0].accept, /text\/event-stream/)
    assert.equal(receivedRequests[1].sessionId, 'sess-42')
    assert.equal(receivedRequests[1].protocolVersion, '2025-03-26')
    assert.equal(receivedRequests[2].sessionId, 'sess-42')
    assert.equal(receivedRequests[2].protocolVersion, '2025-03-26')

    assert.ok(!stdoutA.join('\n').includes(secret))
    assert.ok(!stderrA.join('\n').includes(secret))

    // B. 无密钥：不发送 Authorization 头，401 的 id:null 自动回填请求 id
    const stdoutB = []
    const bridgeB = createTanStackMcpBridge({
      url: mockUrl,
      apiKey: '',
      writeLine: (line) => stdoutB.push(line),
      logError: () => {},
    })

    await bridgeB.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 99, method: 'initialize', params: {} }))
    assert.equal(receivedRequests.at(-1).auth, null)
    assert.equal(stdoutB.length, 1)
    const errResp = JSON.parse(stdoutB[0])
    assert.equal(errResp.id, 99)
    assert.equal(errResp.error.code, -32001)
  } finally {
    await new Promise((resolve) => server.close(resolve))
  }
})

test('scripts/tanstack-mcp-proxy.mjs 回归：非法多行密钥触发 header 异常时不向 stdout/stderr 泄露密钥', async () => {
  const stdout = []
  const stderr = []
  const multilineSecret = 'fake-secret-line-1\nfake-secret-line-2'
  const bridge = createTanStackMcpBridge({
    url: 'http://127.0.0.1:1/mcp',
    apiKey: multilineSecret,
    writeLine: (line) => stdout.push(line),
    logError: (msg) => stderr.push(msg),
  })

  await bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 10, method: 'initialize', params: {} }))
  await bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }))

  assert.equal(stdout.length, 1)
  const reqErr = JSON.parse(stdout[0])
  assert.equal(isValidJsonRpcMessage(reqErr), true)
  assert.equal(reqErr.id, 10)
  assert.equal(reqErr.error.code, -32000)

  assert.equal(stderr.length, 1)
  const allOutput = `${stdout.join('\n')}\n${stderr.join('\n')}`
  assert.ok(!allOutput.includes('fake-secret-line-1'), 'stdout/stderr 不得包含多行密钥第 1 段')
  assert.ok(!allOutput.includes('fake-secret-line-2'), 'stdout/stderr 不得包含多行密钥第 2 段')
  assert.ok(!allOutput.includes('Bearer '), 'stdout/stderr 不得包含 Authorization header 内容')
})

test('scripts/tanstack-mcp-proxy.mjs 回归：SSE 按帧流式立即转发，不等待 HTTP 连接关闭', async () => {
  // 校验 \r\n、\n、\r 与跨分片 \r|\n 边界
  const parsedSplit = []
  const parser = createSseParser((ev) => parsedSplit.push(ev))
  parser.push('data: {"n":1}\r')
  parser.push('\n\r\ndata: {"n":2}\r\rdata: {"n":3}\n\n')
  parser.finish()
  assert.deepEqual(parsedSplit, ['{"n":1}', '{"n":2}', '{"n":3}'])

  let releaseStream
  let serverStreamClosed = false
  const server = http.createServer((req, res) => {
    req.resume()
    res.writeHead(200, {
      'content-type': 'text/event-stream',
      'cache-control': 'no-cache',
      connection: 'keep-alive',
    })
    res.flushHeaders()
    res.write(`event: message\ndata: ${JSON.stringify({ jsonrpc: '2.0', id: 101, result: { streamed: true } })}\n\n`)
    releaseStream = () => {
      serverStreamClosed = true
      res.end()
    }
  })

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()

  try {
    let onFirstLine
    const firstLineReceived = new Promise((resolve) => {
      onFirstLine = resolve
    })
    const stdout = []
    const bridge = createTanStackMcpBridge({
      url: `http://127.0.0.1:${port}/mcp`,
      apiKey: 'stream-key',
      timeoutMs: 5_000,
      writeLine: (line) => {
        stdout.push(line)
        onFirstLine?.(line)
      },
      logError: () => {},
    })

    const inflight = bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 101, method: 'tools/list' }))

    let timeoutId
    const firstLine = await Promise.race([
      firstLineReceived,
      new Promise((_, reject) => {
        timeoutId = setTimeout(() => reject(new Error('SSE event was not forwarded before EOF')), 2_000)
      }),
    ]).finally(() => clearTimeout(timeoutId))

    assert.equal(serverStreamClosed, false, '客户端收到完整 SSE 事件时上游连接仍保持打开')
    assert.deepEqual(JSON.parse(firstLine), { jsonrpc: '2.0', id: 101, result: { streamed: true } })

    releaseStream()
    await inflight
    assert.equal(stdout.length, 1)
  } finally {
    releaseStream?.()
    await new Promise((resolve) => server.close(resolve))
  }
})

test('scripts/tanstack-mcp-proxy.mjs 回归：响应头后流中断/超时返回 JSON-RPC 错误且不重复响应', async () => {
  const openSockets = new Set()
  const server = http.createServer((req, res) => {
    let body = ''
    req.on('data', (c) => {
      body += c
    })
    req.on('end', () => {
      const msg = JSON.parse(body)
      if (msg.method === 'abort_mid_stream') {
        res.writeHead(200, { 'content-type': 'text/event-stream' })
        res.flushHeaders()
        res.write('data: {"partial":')
        setTimeout(() => req.socket.destroy(), 20)
        return
      }
      if (msg.method === 'stall_after_headers') {
        res.writeHead(200, { 'content-type': 'text/event-stream' })
        res.flushHeaders()
        // 故意保持挂起直至客户端超时
        return
      }
      if (msg.method === 'respond_then_drop') {
        res.writeHead(200, { 'content-type': 'text/event-stream' })
        res.flushHeaders()
        res.write(`data: ${JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { done: true } })}\n\n`)
        setTimeout(() => req.socket.destroy(), 30)
        return
      }
    })
  })
  server.on('connection', (socket) => {
    openSockets.add(socket)
    socket.on('close', () => openSockets.delete(socket))
  })

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()
  const mockUrl = `http://127.0.0.1:${port}/mcp`

  try {
    // 1. 响应头后流中断（尚未收到最终响应）-> 返回原 requestId 错误
    const stdout1 = []
    const bridge1 = createTanStackMcpBridge({
      url: mockUrl,
      apiKey: 'k',
      timeoutMs: 2_000,
      writeLine: (line) => stdout1.push(line),
      logError: () => {},
    })
    await bridge1.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 201, method: 'abort_mid_stream' }))
    assert.equal(stdout1.length, 1)
    const err1 = JSON.parse(stdout1[0])
    assert.equal(isValidJsonRpcMessage(err1), true)
    assert.equal(err1.id, 201)
    assert.equal(err1.error.code, -32000)

    // 2. 响应头后读取超时 -> 返回原 requestId 超时错误
    const stdout2 = []
    const bridge2 = createTanStackMcpBridge({
      url: mockUrl,
      apiKey: 'k',
      timeoutMs: 120,
      writeLine: (line) => stdout2.push(line),
      logError: () => {},
    })
    await bridge2.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 202, method: 'stall_after_headers' }))
    assert.equal(stdout2.length, 1)
    const err2 = JSON.parse(stdout2[0])
    assert.equal(isValidJsonRpcMessage(err2), true)
    assert.equal(err2.id, 202)
    assert.equal(err2.error.code, -32000)
    assert.match(err2.error.message, /timed out/i)

    // 3. 已返回最终响应后再断连 -> 不重复发错误
    const stdout3 = []
    const stderr3 = []
    const bridge3 = createTanStackMcpBridge({
      url: mockUrl,
      apiKey: 'k',
      timeoutMs: 2_000,
      writeLine: (line) => stdout3.push(line),
      logError: (msg) => stderr3.push(msg),
    })
    await bridge3.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 203, method: 'respond_then_drop' }))
    assert.equal(stdout3.length, 1)
    assert.deepEqual(JSON.parse(stdout3[0]), { jsonrpc: '2.0', id: 203, result: { done: true } })
    assert.ok(stderr3.length >= 1)
  } finally {
    for (const s of openSockets) s.destroy()
    await new Promise((resolve) => server.close(resolve))
  }
})

test('scripts/tanstack-mcp-proxy.mjs 回归：校验 JSON-RPC 信封并将 502/401 非 RPC JSON 包装为标准错误', async () => {
  const server = http.createServer((req, res) => {
    let body = ''
    req.on('data', (c) => {
      body += c
    })
    req.on('end', () => {
      const msg = JSON.parse(body)
      if (msg.method === 'gateway_502') {
        res.writeHead(502, { 'content-type': 'application/json' })
        res.end(JSON.stringify({ error: 'bad gateway' }))
        return
      }
      if (msg.method === 'plain_401') {
        res.writeHead(401, { 'content-type': 'application/json' })
        res.end(JSON.stringify({ message: 'Unauthorized' }))
        return
      }
      if (msg.method === 'rpc_401') {
        res.writeHead(401, { 'content-type': 'application/json' })
        res.end(JSON.stringify({ jsonrpc: '2.0', error: { code: -32001, message: 'Authentication required' }, id: null }))
        return
      }
      if (msg.method === 'sse_invalid_rpc') {
        res.writeHead(200, { 'content-type': 'text/event-stream' })
        res.end('data: {"error":"not json-rpc"}\n\n')
        return
      }
    })
  })

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()

  try {
    const stdout = []
    const stderr = []
    const bridge = createTanStackMcpBridge({
      url: `http://127.0.0.1:${port}/mcp`,
      apiKey: '',
      writeLine: (line) => stdout.push(line),
      logError: (msg) => stderr.push(msg),
    })

    await bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 301, method: 'gateway_502' }))
    await bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', method: 'gateway_502' }))
    await bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 302, method: 'plain_401' }))
    await bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 303, method: 'rpc_401' }))
    await bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 304, method: 'sse_invalid_rpc' }))

    assert.equal(stdout.length, 4)

    const r502 = JSON.parse(stdout[0])
    assert.equal(isValidJsonRpcMessage(r502), true)
    assert.deepEqual(r502, { jsonrpc: '2.0', id: 301, error: { code: -32000, message: 'TanStack MCP HTTP 502' } })

    const r401Plain = JSON.parse(stdout[1])
    assert.equal(isValidJsonRpcMessage(r401Plain), true)
    assert.deepEqual(r401Plain, { jsonrpc: '2.0', id: 302, error: { code: -32000, message: 'TanStack MCP HTTP 401' } })

    const r401Rpc = JSON.parse(stdout[2])
    assert.equal(isValidJsonRpcMessage(r401Rpc), true)
    assert.deepEqual(r401Rpc, { jsonrpc: '2.0', id: 303, error: { code: -32001, message: 'Authentication required' } })

    const rSseInvalid = JSON.parse(stdout[3])
    assert.equal(isValidJsonRpcMessage(rSseInvalid), true)
    assert.equal(rSseInvalid.id, 304)
    assert.equal(rSseInvalid.error.code, -32000)

    assert.ok(stderr.some((s) => s.includes('502')))
    assert.ok(stderr.some((s) => s.includes('invalid JSON-RPC')))
  } finally {
    await new Promise((resolve) => server.close(resolve))
  }
})

test('scripts/tanstack-mcp-proxy.mjs 回归：stdin 立即 EOF 时大响应完整输出无截断且子进程正常退出', async () => {
  const largeBlob = 'A'.repeat(4 * 1024 * 1024)
  const server = http.createServer((req, res) => {
    let body = ''
    req.on('data', (c) => {
      body += c
    })
    req.on('end', () => {
      const msg = JSON.parse(body)
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { blob: largeBlob } }))
    })
  })

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()
  const mockUrl = `http://127.0.0.1:${port}/mcp`
  const proxyModuleUrl = pathToFileURL(path.join(ROOT, 'scripts/tanstack-mcp-proxy.mjs')).href

  try {
    const child = spawn(
      process.execPath,
      [
        '--input-type=module',
        '-e',
        `import { runStdioBridge } from ${JSON.stringify(proxyModuleUrl)}; runStdioBridge({ url: ${JSON.stringify(mockUrl)}, apiKey: 'pipe-test-key' });`,
      ],
      { stdio: ['pipe', 'pipe', 'pipe'] },
    )

    const chunks = []
    let stderr = ''
    child.stderr.on('data', (chunk) => {
      stderr += chunk.toString()
    })

    child.stdin.end(`${JSON.stringify({ jsonrpc: '2.0', id: 401, method: 'tools/call', params: {} })}\n`)

    // 故意短暂延迟读取 stdout，制造真实 OS 管道背压后再排空，确保不会被提前截断
    await new Promise((resolve) => setTimeout(resolve, 50))
    child.stdout.on('data', (chunk) => chunks.push(chunk))

    let exitTimeoutId
    const exitResult = await Promise.race([
      new Promise((resolve) => child.on('close', (code, signal) => resolve({ code, signal }))),
      new Promise((_, reject) => {
        exitTimeoutId = setTimeout(() => {
          child.kill('SIGKILL')
          reject(new Error('Child process hung after stdin EOF'))
        }, 10_000)
      }),
    ]).finally(() => clearTimeout(exitTimeoutId))

    assert.equal(exitResult.code, 0, `stderr=${stderr}`)
    assert.equal(exitResult.signal, null)

    const output = Buffer.concat(chunks).toString('utf8')
    const lines = output.trim().split('\n')
    assert.equal(lines.length, 1)
    const parsed = JSON.parse(lines[0])
    assert.equal(parsed.id, 401)
    assert.equal(parsed.result.blob.length, largeBlob.length)
    assert.equal(parsed.result.blob, largeBlob)
  } finally {
    await new Promise((resolve) => server.close(resolve))
  }
})

test('scripts/tanstack-mcp-proxy.mjs 第 2 轮回归：响应 id 不匹配时不误转发且原请求收到标准错误', async () => {
  const server = http.createServer((req, res) => {
    let body = ''
    req.on('data', (c) => {
      body += c
    })
    req.on('end', () => {
      const msg = JSON.parse(body)
      if (msg.method === 'wrong_number_id') {
        res.writeHead(200, { 'content-type': 'application/json' })
        res.end(JSON.stringify({ jsonrpc: '2.0', id: 999, result: { leaked: true } }))
        return
      }
      if (msg.method === 'wrong_type_id') {
        res.writeHead(200, { 'content-type': 'application/json' })
        // 请求 id 为数字 502，上游返回字符串 "502"，严格不等
        res.end(JSON.stringify({ jsonrpc: '2.0', id: '502', result: { wrongType: true } }))
        return
      }
      if (msg.method === 'sse_wrong_id') {
        res.writeHead(200, { 'content-type': 'text/event-stream' })
        res.end(`data: ${JSON.stringify({ jsonrpc: '2.0', id: 888, result: { wrongSse: true } })}\n\n`)
        return
      }
    })
  })

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()

  try {
    const stdout = []
    const stderr = []
    const bridge = createTanStackMcpBridge({
      url: `http://127.0.0.1:${port}/mcp`,
      apiKey: 'k',
      writeLine: (line) => stdout.push(line),
      logError: (msg) => stderr.push(msg),
    })

    await bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 501, method: 'wrong_number_id' }))
    await bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 502, method: 'wrong_type_id' }))
    await bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 503, method: 'sse_wrong_id' }))

    assert.equal(stdout.length, 3, '错误 id 的响应不得误转发，每个原请求只应收到 1 条标准错误')

    for (const [idx, expectedId] of [
      [0, 501],
      [1, 502],
      [2, 503],
    ]) {
      const resp = JSON.parse(stdout[idx])
      assert.equal(isValidJsonRpcMessage(resp), true)
      assert.strictEqual(resp.id, expectedId)
      assert.equal(resp.error.code, -32000)
      assert.equal(Object.hasOwn(resp, 'result'), false)
    }

    assert.ok(stderr.filter((s) => s.includes('mismatched id')).length >= 3)
  } finally {
    await new Promise((resolve) => server.close(resolve))
  }
})

test('scripts/tanstack-mcp-proxy.mjs 第 2 轮回归：严格互斥校验请求/通知与响应及 params 类型', async () => {
  // 混入 method + result / method + error 的畸形消息必须拒绝
  assert.equal(isValidJsonRpcMessage({ jsonrpc: '2.0', method: 'foo', id: 1, result: {} }), false)
  assert.equal(
    isValidJsonRpcMessage({ jsonrpc: '2.0', method: 'foo', id: 1, error: { code: -32000, message: 'x' } }),
    false,
  )
  assert.equal(isValidJsonRpcMessage({ jsonrpc: '2.0', method: 'notifications/test', result: { ok: true } }), false)

  // 非法 params（字符串、数字、null、布尔）必须拒绝；对象与数组放行
  assert.equal(isValidJsonRpcMessage({ jsonrpc: '2.0', method: 'foo', params: 'invalid' }), false)
  assert.equal(isValidJsonRpcMessage({ jsonrpc: '2.0', method: 'foo', params: 42 }), false)
  assert.equal(isValidJsonRpcMessage({ jsonrpc: '2.0', method: 'foo', params: null }), false)
  assert.equal(isValidJsonRpcMessage({ jsonrpc: '2.0', method: 'foo', params: true }), false)
  assert.equal(isValidJsonRpcMessage({ jsonrpc: '2.0', method: 'foo', params: { ok: true } }), true)
  assert.equal(isValidJsonRpcMessage({ jsonrpc: '2.0', method: 'foo', params: [1, 2] }), true)

  // 请求非法 id 与响应非法 id/缺失 id 必须拒绝
  assert.equal(isValidJsonRpcMessage({ jsonrpc: '2.0', method: 'foo', id: null }), false)
  assert.equal(isValidJsonRpcMessage({ jsonrpc: '2.0', method: 'foo', id: true }), false)
  assert.equal(isValidJsonRpcMessage({ jsonrpc: '2.0', id: null, result: {} }), false)
  assert.equal(isValidJsonRpcMessage({ jsonrpc: '2.0', error: { code: -32001, message: 'no id' } }), false)

  // 端到端校验：上游返回 method+result 畸形消息时，代理拒绝透传并返回标准错误
  const server = http.createServer((req, res) => {
    req.resume()
    res.writeHead(200, { 'content-type': 'application/json' })
    res.end(JSON.stringify({ jsonrpc: '2.0', method: 'notifications/fake', id: 601, result: { ok: true } }))
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()

  try {
    const stdout = []
    const bridge = createTanStackMcpBridge({
      url: `http://127.0.0.1:${port}/mcp`,
      apiKey: 'k',
      writeLine: (line) => stdout.push(line),
      logError: () => {},
    })
    await bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 601, method: 'tools/list' }))
    assert.equal(stdout.length, 1)
    const resp = JSON.parse(stdout[0])
    assert.equal(isValidJsonRpcMessage(resp), true)
    assert.equal(resp.id, 601)
    assert.equal(resp.error.code, -32000)
  } finally {
    await new Promise((resolve) => server.close(resolve))
  }
})

test('scripts/tanstack-mcp-proxy.mjs 第 2 轮回归：丢弃 SSE 末尾未以空行结束的未完成事件', async () => {
  assert.deepEqual(parseSseEvents('data: {"jsonrpc":"2.0","id":1,"result":{}}\n'), [])
  assert.deepEqual(parseSseEvents('data: {"jsonrpc":"2.0","id":1,"result":{}}'), [])

  const server = http.createServer((req, res) => {
    req.resume()
    res.writeHead(200, { 'content-type': 'text/event-stream' })
    // 故意只有单个 \n，缺少 SSE 规范要求的空行事件分隔符后直接关闭连接
    res.end(`data: ${JSON.stringify({ jsonrpc: '2.0', id: 701, result: { truncated: true } })}\n`)
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()

  try {
    const stdout = []
    const bridge = createTanStackMcpBridge({
      url: `http://127.0.0.1:${port}/mcp`,
      apiKey: 'k',
      writeLine: (line) => stdout.push(line),
      logError: () => {},
    })
    await bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 701, method: 'tools/list' }))
    assert.equal(stdout.length, 1)
    const resp = JSON.parse(stdout[0])
    assert.equal(isValidJsonRpcMessage(resp), true)
    assert.equal(resp.id, 701)
    assert.equal(resp.error.code, -32000)
    assert.equal(Object.hasOwn(resp, 'result'), false)
  } finally {
    await new Promise((resolve) => server.close(resolve))
  }
})

test('scripts/tanstack-mcp-proxy.mjs 第 2 轮回归：stdout 触发 EPIPE 时不抛出 uncaughtException', async () => {
  // 1. 单元测试：复现 Node 真实顺序——write 回调先收到 EPIPE，下一 tick 流再派发 error 事件
  const fakeStream = new Writable({
    write(_chunk, _encoding, cb) {
      const err = Object.assign(new Error('write EPIPE'), { code: 'EPIPE' })
      cb(err)
      queueMicrotask(() => fakeStream.emit('error', err))
    },
  })
  const writer = createStdoutLineWriter(fakeStream)
  await assert.rejects(() => writer.writeLine('{"jsonrpc":"2.0","id":1,"result":{}}'), { code: 'EPIPE' })
  // 等待 microtask 里的 error 事件触发并确认不会变成 uncaughtException
  await new Promise((resolve) => setTimeout(resolve, 20))
  assert.equal(writer.isFailed(), true)
  // 后续写入直接拒绝且不再触发未捕获异常
  await assert.rejects(() => writer.writeLine('second'), { code: 'EPIPE' })

  // 2. 真实子进程管道测试：下游在响应写出前关闭 stdout 读端触发内核 EPIPE
  const server = http.createServer((req, res) => {
    let body = ''
    req.on('data', (c) => {
      body += c
    })
    req.on('end', () => {
      const msg = JSON.parse(body)
      setTimeout(() => {
        res.writeHead(200, { 'content-type': 'application/json' })
        res.end(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { blob: 'Z'.repeat(512 * 1024) } }))
      }, 60)
    })
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()
  const mockUrl = `http://127.0.0.1:${port}/mcp`
  const proxyModuleUrl = pathToFileURL(path.join(ROOT, 'scripts/tanstack-mcp-proxy.mjs')).href

  try {
    const child = spawn(
      process.execPath,
      [
        '--input-type=module',
        '-e',
        `import { runStdioBridge } from ${JSON.stringify(proxyModuleUrl)};
         process.on('uncaughtException', (e) => { process.stderr.write('UNCAUGHT:' + e.message); process.exit(99); });
         runStdioBridge({ url: ${JSON.stringify(mockUrl)}, apiKey: 'k' });`,
      ],
      { stdio: ['pipe', 'pipe', 'pipe'] },
    )

    let stderr = ''
    child.stderr.on('data', (c) => {
      stderr += c.toString()
    })
    child.stdin.end(`${JSON.stringify({ jsonrpc: '2.0', id: 801, method: 'tools/call', params: {} })}\n`)
    // 立即关闭下游读端以在响应写回时触发真实 EPIPE
    child.stdout.destroy()

    let timeoutId
    const exitResult = await Promise.race([
      new Promise((resolve) => child.on('close', (code, signal) => resolve({ code, signal }))),
      new Promise((_, reject) => {
        timeoutId = setTimeout(() => {
          child.kill('SIGKILL')
          reject(new Error('Child hung after EPIPE'))
        }, 5_000)
      }),
    ]).finally(() => clearTimeout(timeoutId))

    assert.notEqual(exitResult.code, 99, `不应触发 uncaughtException，stderr=${stderr}`)
    assert.ok(!stderr.includes('UNCAUGHT:'), `stderr 不应包含未捕获异常：${stderr}`)
  } finally {
    await new Promise((resolve) => server.close(resolve))
  }
})

test('scripts/tanstack-mcp-proxy.mjs 第 2 轮回归：202 响应保持正文打开时主动取消并迅速退出', async () => {
  const openSockets = new Set()
  const server = http.createServer((req, res) => {
    req.resume()
    res.writeHead(202)
    res.flushHeaders()
    // 故意保持 202 响应体连接打开不调用 res.end()
  })
  server.on('connection', (socket) => {
    openSockets.add(socket)
    socket.on('close', () => openSockets.delete(socket))
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()
  const mockUrl = `http://127.0.0.1:${port}/mcp`
  const proxyModuleUrl = pathToFileURL(path.join(ROOT, 'scripts/tanstack-mcp-proxy.mjs')).href

  try {
    const child = spawn(
      process.execPath,
      [
        '--input-type=module',
        '-e',
        `import { runStdioBridge } from ${JSON.stringify(proxyModuleUrl)}; runStdioBridge({ url: ${JSON.stringify(mockUrl)}, apiKey: 'k' });`,
      ],
      { stdio: ['pipe', 'pipe', 'pipe'] },
    )

    let stdout = ''
    let stderr = ''
    child.stdout.on('data', (c) => {
      stdout += c.toString()
    })
    child.stderr.on('data', (c) => {
      stderr += c.toString()
    })

    const startedAt = Date.now()
    child.stdin.end(`${JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' })}\n`)

    let timeoutId
    const exitResult = await Promise.race([
      new Promise((resolve) => child.on('close', (code, signal) => resolve({ code, signal }))),
      new Promise((_, reject) => {
        timeoutId = setTimeout(() => {
          child.kill('SIGKILL')
          reject(new Error('Child hung on open 202 response body'))
        }, 3_000)
      }),
    ]).finally(() => clearTimeout(timeoutId))

    const elapsedMs = Date.now() - startedAt
    assert.equal(exitResult.code, 0, `stderr=${stderr}`)
    assert.equal(exitResult.signal, null)
    assert.equal(stdout, '')
    assert.ok(elapsedMs < 2_500, `应在取消 202 响应体后迅速退出，实际耗时 ${elapsedMs}ms`)
  } finally {
    for (const s of openSockets) s.destroy()
    await new Promise((resolve) => server.close(resolve))
  }
})

test('scripts/tanstack-mcp-proxy.mjs 第 3 轮回归：仅 HTTP 401 回填 null id，200 JSON/SSE 中 id:null 错误不得截胡终态', async () => {
  const server = http.createServer((req, res) => {
    let body = ''
    req.on('data', (c) => {
      body += c
    })
    req.on('end', () => {
      const msg = JSON.parse(body)
      if (msg.method === 'json_200_null_error') {
        res.writeHead(200, { 'content-type': 'application/json' })
        res.end(JSON.stringify({ jsonrpc: '2.0', error: { code: -32099, message: 'stray null error' }, id: null }))
        return
      }
      if (msg.method === 'sse_200_null_then_real') {
        res.writeHead(200, { 'content-type': 'text/event-stream' })
        res.write(
          `data: ${JSON.stringify({ jsonrpc: '2.0', error: { code: -32099, message: 'stray sse null error' }, id: null })}\n\n`,
        )
        res.end(`data: ${JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { ok: true } })}\n\n`)
        return
      }
      if (msg.method === 'http_401_null_error') {
        res.writeHead(401, { 'content-type': 'application/json' })
        res.end(JSON.stringify({ jsonrpc: '2.0', error: { code: -32001, message: 'Authentication required' }, id: null }))
        return
      }
    })
  })

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()

  try {
    const stdout = []
    const stderr = []
    const bridge = createTanStackMcpBridge({
      url: `http://127.0.0.1:${port}/mcp`,
      apiKey: '',
      writeLine: (line) => stdout.push(line),
      logError: (msg) => stderr.push(msg),
    })

    // 1. HTTP 200 JSON 返回 id: null 错误 -> 不得按原错误回填透传，走代理兜底标准错误
    await bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 901, method: 'json_200_null_error' }))
    assert.equal(stdout.length, 1)
    const r1 = JSON.parse(stdout[0])
    assert.equal(isValidJsonRpcMessage(r1), true)
    assert.strictEqual(r1.id, 901)
    assert.equal(r1.error.code, -32000)
    assert.notEqual(r1.error.code, -32099)

    // 2. HTTP 200 SSE 先发 id: null 错误再发匹配 requestId 响应 -> 只收到 1 条真正的终态响应
    const beforeSse = stdout.length
    await bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 902, method: 'sse_200_null_then_real' }))
    assert.equal(stdout.length - beforeSse, 1)
    assert.deepEqual(JSON.parse(stdout[beforeSse]), { jsonrpc: '2.0', id: 902, result: { ok: true } })

    // 3. HTTP 401 认证错误（id: null）-> 仍正确映射回原 requestId
    const before401 = stdout.length
    await bridge.handleLine(JSON.stringify({ jsonrpc: '2.0', id: 903, method: 'http_401_null_error' }))
    assert.equal(stdout.length - before401, 1)
    assert.deepEqual(JSON.parse(stdout[before401]), {
      jsonrpc: '2.0',
      id: 903,
      error: { code: -32001, message: 'Authentication required' },
    })

    assert.ok(stderr.filter((s) => s.includes('mismatched id')).length >= 2)
  } finally {
    await new Promise((resolve) => server.close(resolve))
  }
})
