import assert from 'node:assert/strict'
import { execFileSync, spawnSync } from 'node:child_process'
import { appendFileSync, existsSync, mkdtempSync, rmSync } from 'node:fs'
import { createServer } from 'node:net'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

// scripts/dev-pg.sh 的连接串归属回归测试：需要本机 PostgreSQL 18（找不到时跳过并说明原因）。
const SCRIPT = path.join(path.dirname(fileURLToPath(import.meta.url)), 'dev-pg.sh')
const PG_BIN_CANDIDATES = [
  process.env.PG_BIN,
  '/opt/homebrew/opt/postgresql@18/bin',
  '/usr/local/opt/postgresql@18/bin',
  '/usr/lib/postgresql/18/bin',
].filter(Boolean)

function findPg18Bin() {
  for (const dir of PG_BIN_CANDIDATES) {
    const postgres = path.join(dir, 'postgres')
    if (!existsSync(postgres)) continue
    const version = execFileSync(postgres, ['--version'], { encoding: 'utf8' })
    if (/ 18\./.test(version)) return dir
  }
  return null
}

function freePort() {
  return new Promise((resolve, reject) => {
    const server = createServer()
    server.once('error', reject)
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address()
      server.close(() => resolve(port))
    })
  })
}

function runScript(pgBin, args) {
  const result = spawnSync('bash', [SCRIPT, ...args], {
    encoding: 'utf8',
    env: { ...process.env, PG_BIN: pgBin },
  })
  return { status: result.status, stdout: result.stdout, stderr: result.stderr }
}

function pgCtl(pgBin, args) {
  execFileSync(path.join(pgBin, 'pg_ctl'), args, { env: { ...process.env, LC_ALL: 'C' }, stdio: 'ignore' })
}

const pgBin = findPg18Bin()

test(
  'dev-pg.sh 只输出经 TCP 核对 data_directory 属于受管目录的连接串',
  { skip: pgBin === null ? '本机未安装 PostgreSQL 18，跳过' : false },
  async () => {
    // Unix 套接字路径有 103 字节上限，测试目录放在短路径 /tmp 下
    const root = mkdtempSync('/tmp/dpg-')
    const managed = path.join(root, 'managed')
    const foreign = path.join(root, 'foreign')
    const port = await freePort()
    try {
      const started = runScript(pgBin, ['start', String(port), managed])
      assert.equal(started.status, 0, started.stderr)
      // 连接串用已核验归属的确切 IP，不用可能解析到别处的 localhost
      assert.match(started.stdout, new RegExp(`TEST_POSTGRES_ADMIN_URL=postgresql\\+psycopg://postgres@127\\.0\\.0\\.1:${port}/postgres`))

      // 1. 受管实例改为只监听 Unix 套接字：postmaster.pid 仍记录端口，但 TCP 端点不属于它
      pgCtl(pgBin, ['-D', managed, '-m', 'fast', '-w', 'stop'])
      appendFileSync(path.join(managed, 'postgresql.auto.conf'), `listen_addresses = ''\nunix_socket_directories = '${root}'\n`)
      pgCtl(pgBin, ['-D', managed, '-l', path.join(root, 'managed.log'), '-w', 'start'])
      for (const action of ['status', 'start']) {
        const res = runScript(pgBin, [action, String(port), managed])
        assert.equal(res.status, 1, `${action} 应失败：${res.stdout}`)
        assert.doesNotMatch(res.stdout, /TEST_POSTGRES_ADMIN_URL/)
        assert.match(res.stderr, /127\.0\.0\.1 与 ::1 的端口 \d+ 上都没有 .* 的实例/)
      }

      // 2. 另一个 PG 18 实例占用同一 TCP 端口：能连上但 data_directory 不符，同样拒绝输出
      execFileSync(path.join(pgBin, 'initdb'), ['-D', foreign, '-U', 'postgres', '--auth=trust', '--locale=C'], {
        env: { ...process.env, LC_ALL: 'C' },
        stdio: 'ignore',
      })
      appendFileSync(
        path.join(foreign, 'postgresql.conf'),
        `port = ${port}\nlisten_addresses = 'localhost'\nunix_socket_directories = ''\n`,
      )
      pgCtl(pgBin, ['-D', foreign, '-l', path.join(root, 'foreign.log'), '-w', 'start'])
      for (const action of ['status', 'start']) {
        const res = runScript(pgBin, [action, String(port), managed])
        assert.equal(res.status, 1, `${action} 应失败：${res.stdout}`)
        assert.doesNotMatch(res.stdout, /TEST_POSTGRES_ADMIN_URL/)
        assert.match(res.stderr, /数据目录是 .*foreign，不是 .*managed，不输出连接串/)
      }
    } finally {
      for (const dir of [foreign, managed]) {
        if (existsSync(path.join(dir, 'postmaster.pid'))) {
          spawnSync(path.join(pgBin, 'pg_ctl'), ['-D', dir, '-m', 'immediate', '-w', 'stop'], { stdio: 'ignore' })
        }
      }
      rmSync(root, { recursive: true, force: true })
    }
  },
)

test(
  'dev-pg.sh 在双栈地址之一被外来实例占用且无法核验归属时拒绝输出连接串',
  { skip: pgBin === null ? '本机未安装 PostgreSQL 18，跳过' : false },
  async () => {
    const root = mkdtempSync('/tmp/dpg-')
    const managed = path.join(root, 'managed')
    const foreign = path.join(root, 'foreign')
    const port = await freePort()
    try {
      // 受管实例只监听 127.0.0.1
      const started = runScript(pgBin, ['start', String(port), managed])
      assert.equal(started.status, 0, started.stderr)
      pgCtl(pgBin, ['-D', managed, '-m', 'fast', '-w', 'stop'])
      appendFileSync(path.join(managed, 'postgresql.auto.conf'), `listen_addresses = '127.0.0.1'\n`)
      pgCtl(pgBin, ['-D', managed, '-l', path.join(root, 'managed.log'), '-w', 'start'])

      // 外来实例只监听 ::1 同一端口；其 postgres 角色能连接，但不是超级用户、无权读取 data_directory
      execFileSync(path.join(pgBin, 'initdb'), ['-D', foreign, '-U', 'owner', '--auth=trust', '--locale=C'], {
        env: { ...process.env, LC_ALL: 'C' },
        stdio: 'ignore',
      })
      appendFileSync(
        path.join(foreign, 'postgresql.conf'),
        `port = ${port}\nlisten_addresses = '::1'\nunix_socket_directories = ''\n`,
      )
      pgCtl(pgBin, ['-D', foreign, '-l', path.join(root, 'foreign.log'), '-w', 'start'])
      execFileSync(
        path.join(pgBin, 'psql'),
        [`hostaddr=::1 port=${port} user=owner dbname=postgres`, '-Xqc', 'CREATE ROLE postgres LOGIN'],
        { stdio: 'ignore' },
      )

      for (const action of ['status', 'start']) {
        const res = runScript(pgBin, [action, String(port), managed])
        assert.equal(res.status, 1, `${action} 应失败：${res.stdout}`)
        assert.doesNotMatch(res.stdout, /TEST_POSTGRES_ADMIN_URL/)
        assert.match(res.stderr, /::1:\d+ 上有监听但无法核验其归属/)
      }
    } finally {
      for (const dir of [foreign, managed]) {
        if (existsSync(path.join(dir, 'postmaster.pid'))) {
          spawnSync(path.join(pgBin, 'pg_ctl'), ['-D', dir, '-m', 'immediate', '-w', 'stop'], { stdio: 'ignore' })
        }
      }
      rmSync(root, { recursive: true, force: true })
    }
  },
)
