import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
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
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { createTanStackMcpBridge, parseSseEvents, TANSTACK_MCP_URL } from './tanstack-mcp-proxy.mjs'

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
    'building-pydantic-ai-agents',
    'heroui-react',
    'heroui-theming',
    'polars',
    'react-aria',
    'streamdown',
  ]

  const agentsSkillsDir = path.join(ROOT, '.agents/skills')
  const claudeSkillsDir = path.join(ROOT, '.claude/skills')

  const actualAgentsSkills = readdirSync(agentsSkillsDir).sort()
  const actualClaudeSkills = readdirSync(claudeSkillsDir).sort()
  assert.deepEqual(actualAgentsSkills, expectedSkills)
  assert.deepEqual(actualClaudeSkills, expectedSkills)

  for (const skill of expectedSkills) {
    const skillMd = path.join(agentsSkillsDir, skill, 'SKILL.md')
    assert.ok(existsSync(skillMd), `缺少 ${skillMd}`)
    const content = readFileSync(skillMd, 'utf8')
    assert.match(content, /^---\r?\n[\s\S]*?\bname:\s*\S+[\s\S]*?\bdescription:/, `${skill} SKILL.md 缺少 frontmatter`)

    const linkPath = path.join(claudeSkillsDir, skill)
    assert.ok(lstatSync(linkPath).isSymbolicLink(), `.claude/skills/${skill} 应为软链`)
    assert.equal(readlinkSync(linkPath), `../../.agents/skills/${skill}`)
    assert.ok(statSync(linkPath).isDirectory(), `.claude/skills/${skill} 软链目标无效`)
  }

  for (const rel of ['AGENTS.md', 'frontend/AGENTS.md', 'backend/AGENTS.md']) {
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
