import { execFileSync, spawnSync } from 'node:child_process'
import fs from 'node:fs'
import http from 'node:http'
import https from 'node:https'
import path from 'node:path'

export const REPO_ROOT = path.resolve(import.meta.dirname, '..', '..', '..')
export const DEPLOY_DIR = path.join(REPO_ROOT, 'deploy')
export const ENV_FILE = path.join(DEPLOY_DIR, '.env.production')
export const MAINTENANCE_SWITCH = path.join(DEPLOY_DIR, 'runtime', 'maintenance.on')

export const HTTP_PORT = Number(process.env.CI_HTTP_PORT?.trim() || '18080')
export const HTTPS_PORT = Number(process.env.CI_HTTPS_PORT?.trim() || '18443')
export const BASE_URL = `https://localhost:${String(HTTPS_PORT)}`
export const HTTP_BASE_URL = `http://localhost:${String(HTTP_PORT)}`

export interface HttpResponseData {
  status: number
  headers: http.IncomingHttpHeaders
  body: Buffer
  text: string
}

export function composeArgs(extraArgs: string[]): string[] {
  return [
    'compose',
    '--env-file',
    ENV_FILE,
    '-f',
    path.join(DEPLOY_DIR, 'compose.yaml'),
    '-f',
    path.join(DEPLOY_DIR, 'compose.ci.yaml'),
    ...extraArgs,
  ]
}

export function runCompose(
  extraArgs: string[],
  options?: { allowFail?: boolean; timeoutMs?: number; env?: NodeJS.ProcessEnv },
): { status: number; stdout: string; stderr: string } {
  const res = spawnSync('docker', composeArgs(extraArgs), {
    cwd: REPO_ROOT,
    encoding: 'utf-8',
    timeout: options?.timeoutMs ?? 180_000,
    env: { ...process.env, ...options?.env },
  })
  const status = res.status ?? 1
  if (!options?.allowFail && status !== 0) {
    throw new Error(
      `docker compose ${extraArgs.join(' ')} 失败（exit=${String(status)}）:\nSTDOUT:\n${res.stdout}\nSTDERR:\n${res.stderr}`,
    )
  }
  return { status, stdout: res.stdout, stderr: res.stderr }
}

export function runOpsCli(
  cliArgs: string[],
  options?: { allowFail?: boolean; timeoutMs?: number },
): { status: number; stdout: string; stderr: string } {
  return runCompose(['--profile', 'ops', 'run', '--rm', 'ops', ...cliArgs], options)
}

export function requestRaw(
  rawUrl: string,
  options?: {
    method?: string
    headers?: Record<string, string>
    body?: string | Buffer
    timeoutMs?: number
  },
): Promise<HttpResponseData> {
  return new Promise((resolve, reject) => {
    const u = new URL(rawUrl)
    const isHttps = u.protocol === 'https:'
    const mod = isHttps ? https : http
    const req = mod.request(
      {
        hostname: u.hostname,
        port: u.port ? Number(u.port) : isHttps ? 443 : 80,
        path: `${u.pathname}${u.search}`,
        method: options?.method ?? 'GET',
        headers: options?.headers ?? {},
        rejectUnauthorized: false,
        timeout: options?.timeoutMs ?? 15_000,
      },
      (res) => {
        const chunks: Buffer[] = []
        res.on('data', (chunk: Buffer) => chunks.push(chunk))
        res.on('end', () => {
          const buf = Buffer.concat(chunks)
          resolve({
            status: res.statusCode ?? 0,
            headers: res.headers,
            body: buf,
            text: buf.toString('utf-8'),
          })
        })
      },
    )
    req.on('error', reject)
    req.on('timeout', () => {
      req.destroy(new Error(`请求超时：${rawUrl}`))
    })
    if (options?.body) {
      req.write(options.body)
    }
    req.end()
  })
}

export async function waitUntil(
  fn: () => boolean | Promise<boolean>,
  { timeoutMs = 120_000, intervalMs = 1000, label = '条件就绪' } = {},
): Promise<void> {
  const deadline = Date.now() + timeoutMs
  let lastErr: unknown = null
  while (Date.now() < deadline) {
    try {
      if (await fn()) return
    } catch (err) {
      lastErr = err
    }
    await new Promise((r) => setTimeout(r, intervalMs))
  }
  const detail = lastErr instanceof Error ? lastErr.message : typeof lastErr === 'string' ? lastErr : ''
  throw new Error(`等待「${label}」超时（${String(timeoutMs)}ms）：${detail}`)
}

export interface GlitchTipSetup {
  projectId: string
  publicKey: string
  internalDsn: string
  frontendDsn: string
}

function runGlitchTipShell(pyScript: string, timeoutMs = 60_000): { status: number; stdout: string; stderr: string } {
  const b64 = Buffer.from(pyScript, 'utf-8').toString('base64')
  return runCompose(
    [
      'exec',
      '-T',
      'glitchtip',
      '/bin/sh',
      '-c',
      `export SECRET_KEY="$(tr -d '\\r\\n' < /run/secrets/glitchtip_secret_key)" && export DATABASE_URL="$(tr -d '\\r\\n' < /run/secrets/glitchtip_database_url)" && python manage.py shell -c "import base64; exec(base64.b64decode('${b64}').decode())"`,
    ],
    { timeoutMs },
  )
}

/** 在运行中的 glitchtip 容器内幂等初始化演练组织、项目与公开键，返回真实内网与前端隧道 DSN。 */
export function setupGlitchTipProject(): GlitchTipSetup {
  const pyScript = `
import json
from django.contrib.auth import get_user_model
from apps.organizations_ext.models import Organization, OrganizationUser, OrganizationUserRole
from apps.projects.models import Project, ProjectKey

User = get_user_model()
user, _ = User.objects.get_or_create(email="ops-glitchtip@example.com", defaults={"is_staff": True, "is_superuser": True, "is_active": True})
if not user.has_usable_password():
    user.set_unusable_password()
    user.save()
org, _ = Organization.objects.get_or_create(slug="zghmvp-ops", defaults={"name": "zghmvp-ops"})
OrganizationUser.objects.get_or_create(organization=org, user=user, defaults={"role": OrganizationUserRole.OWNER})
proj, _ = Project.objects.get_or_create(slug="zghmvp-app", organization=org, defaults={"name": "zghmvp-app"})
key = ProjectKey.objects.filter(project=proj).first()
if key is None:
    key = ProjectKey.objects.create(project=proj)
print("GLITCHTIP_JSON:" + json.dumps({"project_id": str(proj.id), "public_key": str(key.public_key)}))
`
  const res = runGlitchTipShell(pyScript, 60_000)
  const marker = res.stdout.split('\n').find((line) => line.startsWith('GLITCHTIP_JSON:'))
  if (!marker) {
    throw new Error(`初始化 GlitchTip 项目失败：\n${res.stdout}\n${res.stderr}`)
  }
  const parsed = JSON.parse(marker.slice('GLITCHTIP_JSON:'.length)) as { project_id: string; public_key: string }
  return {
    projectId: parsed.project_id,
    publicKey: parsed.public_key,
    internalDsn: `http://${parsed.public_key}@glitchtip:8000/${parsed.project_id}`,
    frontendDsn: `https://${parsed.public_key}@localhost/${parsed.project_id}`,
  }
}

/** 查询 GlitchTip 数据库中已落库事件 JSON 列表（供零敏感脱敏断言）。 */
export function queryGlitchTipEvents(): Array<{ event_id: string; data: Record<string, unknown> }> {
  const pyScript = `
import json
from apps.issue_events.models import IssueEvent
rows = [{"event_id": str(ev.id), "title": ev.title, "data": ev.data} for ev in IssueEvent.objects.order_by("-timestamp")[:50]]
print("GT_EVENTS:" + json.dumps(rows, ensure_ascii=False, default=str))
`
  const res = runGlitchTipShell(pyScript, 30_000)
  const marker = res.stdout.split('\n').find((line) => line.startsWith('GT_EVENTS:'))
  if (!marker) {
    return []
  }
  return JSON.parse(marker.slice('GT_EVENTS:'.length)) as Array<{
    event_id: string
    data: Record<string, unknown>
  }>
}

export function extractOneTimePassword(cliStdout: string): string {
  // 匹配 `初始密码（仅显示一次，首次登录必须修改）：xxxx` / `初始密码：xxxx` / `临时密码：xxxx`
  const m = cliStdout.match(/(?:初始密码|临时密码|一次性密码)(?:（[^）]*）)?[：:]\s*([^\s]+)/)
  if (!m?.[1]) {
    throw new Error(`未能从 CLI 输出中解析一次性密码：\n${cliStdout}`)
  }
  return m[1].trim()
}

export function ensureSecretsPrepared(): void {
  if (!fs.existsSync(ENV_FILE) || !fs.existsSync(path.join(DEPLOY_DIR, 'secrets', 'tls.crt'))) {
    execFileSync(path.join(DEPLOY_DIR, 'scripts', 'ci-prepare-secrets.sh'), {
      cwd: REPO_ROOT,
      stdio: 'inherit',
    })
  }
}
