import { randomBytes } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { inflateRawSync } from 'node:zlib'

import { expect, test as base, type Browser, type BrowserContext, type Download, type Page } from '@playwright/test'

import {
  isProcessGroupAlive,
  startFullstackEnv,
  type FullstackEnv,
  type Slice3aGoldenSeedResult,
} from './support/fullstack-harness'

interface WorkerFixtures {
  fullstack: FullstackEnv
}

const test = base.extend<object, WorkerFixtures>({
  fullstack: [
    // eslint-disable-next-line no-empty-pattern
    async ({}, provide) => {
      const env = await startFullstackEnv({
        dbPrefix: 'zghmvp_e2e_slice3a',
        startWorker: true,
      })
      try {
        await provide(env)
      } finally {
        await env.stop()
      }
    },
    { scope: 'worker', timeout: 150_000 },
  ],
})

const RUN_TAG = randomBytes(3).toString('hex')
const TENANT_ALPHA_CODE = `e2e_alpha_${RUN_TAG}`
const TENANT_BETA_CODE = `e2e_beta_${RUN_TAG}`

const SUBJECT_PASSWORDS = {
  s3a_e2e_admin: `AdminS3A!2026#${RUN_TAG}`,
  zhang_ming: `ZhangMing!2026#${RUN_TAG}`,
  li_hua: `LiHua!2026#${RUN_TAG}`,
  wang_fang: `WangFang!2026#${RUN_TAG}`,
  zhao_lei: `ZhaoLei!2026#${RUN_TAG}`,
  chen_jing: `ChenJing!2026#${RUN_TAG}`,
  org_only_viewer: `OrgViewer!2026#${RUN_TAG}`,
} as const

interface ZipEntry {
  name: string
  data: Buffer
}

function readZipEntries(zipBuffer: Buffer): Map<string, Buffer> {
  const entries = new Map<string, Buffer>()
  let eocdOffset = -1
  for (let i = zipBuffer.length - 22; i >= Math.max(0, zipBuffer.length - 65_557); i -= 1) {
    if (zipBuffer.readUInt32LE(i) === 0x06054b50) {
      eocdOffset = i
      break
    }
  }
  if (eocdOffset < 0) {
    throw new Error('无效的 .xlsx ZIP 结构：未找到 EOCD')
  }

  const totalEntries = zipBuffer.readUInt16LE(eocdOffset + 10)
  const cdOffset = zipBuffer.readUInt32LE(eocdOffset + 16)
  let ptr = cdOffset

  for (let idx = 0; idx < totalEntries; idx += 1) {
    if (zipBuffer.readUInt32LE(ptr) !== 0x02014b50) {
      throw new Error('无效的 .xlsx 中央目录条目签名')
    }
    const compressionMethod = zipBuffer.readUInt16LE(ptr + 10)
    const compressedSize = zipBuffer.readUInt32LE(ptr + 20)
    const nameLen = zipBuffer.readUInt16LE(ptr + 28)
    const extraLen = zipBuffer.readUInt16LE(ptr + 30)
    const commentLen = zipBuffer.readUInt16LE(ptr + 32)
    const localHeaderOffset = zipBuffer.readUInt32LE(ptr + 42)
    const name = zipBuffer.subarray(ptr + 46, ptr + 46 + nameLen).toString('utf8')

    if (zipBuffer.readUInt32LE(localHeaderOffset) !== 0x04034b50) {
      throw new Error(`无效的 .xlsx 本地文件头：${name}`)
    }
    const localNameLen = zipBuffer.readUInt16LE(localHeaderOffset + 26)
    const localExtraLen = zipBuffer.readUInt16LE(localHeaderOffset + 28)
    const dataStart = localHeaderOffset + 30 + localNameLen + localExtraLen
    const rawSlice = zipBuffer.subarray(dataStart, dataStart + compressedSize)

    const entry: ZipEntry = {
      name,
      data: compressionMethod === 8 ? inflateRawSync(rawSlice) : Buffer.from(rawSlice),
    }
    entries.set(entry.name, entry.data)
    ptr += 46 + nameLen + extraLen + commentLen
  }
  return entries
}

function decodeXmlEntities(raw: string): string {
  return raw
    .replaceAll('&lt;', '<')
    .replaceAll('&gt;', '>')
    .replaceAll('&quot;', '"')
    .replaceAll('&apos;', "'")
    .replaceAll('&amp;', '&')
}

function colLettersToIndex(letters: string): number {
  let col = 0
  for (let i = 0; i < letters.length; i += 1) {
    col = col * 26 + (letters.charCodeAt(i) - 64)
  }
  return col - 1
}

function parseXlsxWorksheetRows(filePath: string): string[][] {
  const entries = readZipEntries(readFileSync(filePath))
  const sharedStringsXml = entries.get('xl/sharedStrings.xml')?.toString('utf8') ?? ''
  const sharedStrings: string[] = []
  if (sharedStringsXml) {
    for (const siMatch of sharedStringsXml.matchAll(/<si\b[^>]*>([\s\S]*?)<\/si>/g)) {
      const siBody = siMatch[1]
      const parts: string[] = []
      for (const tMatch of siBody.matchAll(/<t\b[^>]*>([\s\S]*?)<\/t>/g)) {
        parts.push(decodeXmlEntities(tMatch[1]))
      }
      sharedStrings.push(parts.join(''))
    }
  }

  const sheetXml = entries.get('xl/worksheets/sheet1.xml')?.toString('utf8')
  if (!sheetXml) {
    throw new Error('.xlsx 缺少 xl/worksheets/sheet1.xml')
  }

  const rows: string[][] = []
  for (const rowMatch of sheetXml.matchAll(/<row\b[^>]*>([\s\S]*?)<\/row>/g)) {
    const rowBody = rowMatch[1]
    const rowCells: string[] = []
    for (const cellMatch of rowBody.matchAll(/<c\b([^>]*)>([\s\S]*?)<\/c>/g)) {
      const attrs = cellMatch[1]
      const cellBody = cellMatch[2]
      const refMatch = /\br="([A-Z]+)\d+"/.exec(attrs)
      const colIdx = refMatch?.[1] ? colLettersToIndex(refMatch[1]) : rowCells.length
      const typeMatch = /\bt="([^"]+)"/.exec(attrs)
      const cellType = typeMatch?.[1] ?? ''

      let value: string
      if (cellType === 'inlineStr') {
        const parts: string[] = []
        for (const tMatch of cellBody.matchAll(/<t\b[^>]*>([\s\S]*?)<\/t>/g)) {
          parts.push(decodeXmlEntities(tMatch[1]))
        }
        value = parts.join('')
      } else if (cellType === 's') {
        const vMatch = /<v>(\d+)<\/v>/.exec(cellBody)
        const strIdx = vMatch?.[1] ? Number.parseInt(vMatch[1], 10) : -1
        value = strIdx >= 0 ? (sharedStrings[strIdx] ?? '') : ''
      } else {
        const vMatch = /<v>([\s\S]*?)<\/v>/.exec(cellBody)
        value = vMatch?.[1] ? decodeXmlEntities(vMatch[1]) : ''
      }

      while (rowCells.length <= colIdx) {
        rowCells.push('')
      }
      rowCells[colIdx] = value
    }
    rows.push(rowCells)
  }
  return rows
}

async function parseExportDownload(download: Download): Promise<{
  watermark: string
  headers: string[]
  recordsByEmployeeNo: Map<string, { phone: string; row: string[] }>
  totalDataRows: number
}> {
  const path = await download.path()
  if (!path) {
    throw new Error('Playwright 未返回下载文件路径')
  }
  const sheetRows = parseXlsxWorksheetRows(path)
  const watermark = sheetRows[0]?.[0] ?? ''
  const headers = sheetRows[1] ?? []
  const dataRows = sheetRows.slice(2)
  const recordsByEmployeeNo = new Map<string, { phone: string; row: string[] }>()
  for (const row of dataRows) {
    const empNo = row[0] ?? ''
    if (empNo) {
      recordsByEmployeeNo.set(empNo, { phone: row[4] ?? '', row })
    }
  }
  return { watermark, headers, recordsByEmployeeNo, totalDataRows: dataRows.length }
}

function trackPageErrors(page: Page): string[] {
  const errors: string[] = []
  page.on('pageerror', (err) => {
    errors.push(err.message)
  })
  return errors
}

async function openFreshContext(browser: Browser, baseURL: string): Promise<BrowserContext> {
  return browser.newContext({
    baseURL,
    locale: 'zh-CN',
    timezoneId: 'Asia/Shanghai',
    acceptDownloads: true,
  })
}

async function loginAndCompleteFirstPasswordChange(
  page: Page,
  input: { username: string; initialPassword: string; newPassword: string },
): Promise<void> {
  await page.goto('/login')
  await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible()
  await page.getByPlaceholder('请输入用户名或邮箱').fill(input.username)
  await page.getByPlaceholder('请输入密码').fill(input.initialPassword)
  await page.getByRole('button', { name: '登录' }).click()

  await expect(page).toHaveURL(/\/change-password$/)
  await page.getByPlaceholder('请输入当前密码').fill(input.initialPassword)
  await page.getByPlaceholder('请输入新密码').fill(input.newPassword)
  await page.getByPlaceholder('请再次输入新密码').fill(input.newPassword)
  await page.getByRole('button', { name: '确认修改密码' }).click()
}

async function loginWithChangedPassword(page: Page, username: string, password: string): Promise<void> {
  await page.goto('/login')
  await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible()
  await page.getByPlaceholder('请输入用户名或邮箱').fill(username)
  await page.getByPlaceholder('请输入密码').fill(password)
  await page.getByRole('button', { name: '登录' }).click()
}

test.describe.serial('组织权限切片 S3A 全栈端到端验收（真实 uvicorn + worker + PostgreSQL 18）', () => {
  let seed!: Slice3aGoldenSeedResult

  test.beforeAll(async ({ fullstack }) => {
    expect(fullstack.workerPid).not.toBeNull()
    expect(isProcessGroupAlive(fullstack.workerPid)).toBe(true)
    seed = await fullstack.seedSlice3aGoldenSample({
      alphaCode: TENANT_ALPHA_CODE,
      betaCode: TENANT_BETA_CODE,
    })
  })

  test('场景 1：黄金样表五名主体首次登录改密，列表 / 详情 / 导出 .xlsx 手机号与操作按钮逐格匹配 ADR 0014 §2.3，李华缺导出按钮且直调接口返 PERMISSION_DENIED', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(60_000)
    // 1) 张明：单租户自动进入 alpha，同页见 R1（明文 + 编辑）与 R2（脱敏 + 已脱敏 Chip + 无编辑），不见 R3；导出仅含 R1 明文、不含 R2
    {
      const ctx = await openFreshContext(browser, fullstack.baseURL)
      try {
        const page = await ctx.newPage()
        const pageErrors = trackPageErrors(page)

        await loginAndCompleteFirstPasswordChange(page, {
          username: 'zhang_ming',
          initialPassword: seed.initialPasswords.zhang_ming,
          newPassword: SUBJECT_PASSWORDS.zhang_ming,
        })
        await expect(page).toHaveURL(/\/system\/users(?:\?.*)?$/)

        const grid = page.getByRole('grid', { name: '员工列表' })
        await expect(grid).toBeVisible()

        const r1Row = grid.getByRole('row', { name: 'R1' })
        const r2Row = grid.getByRole('row', { name: 'R2' })
        await expect(r1Row).toContainText('13800138001')
        await expect(r1Row.getByRole('button', { name: '编辑' })).toBeVisible()
        await expect(r2Row).toContainText('138****8002')
        await expect(r2Row).toContainText('已脱敏')
        await expect(r2Row.getByRole('button', { name: '编辑' })).toHaveCount(0)
        await expect(grid.getByRole('row', { name: 'R3' })).toHaveCount(0)

        // 详情抽屉逐条比对手机号
        await r1Row.getByRole('button', { name: '详情' }).click()
        const detailDrawer = page.getByRole('dialog')
        await expect(detailDrawer).toContainText('13800138001')
        await detailDrawer.getByRole('button', { name: '关闭' }).click()

        await r2Row.getByRole('button', { name: '详情' }).click()
        await expect(page.getByRole('dialog')).toContainText('138****8002')
        await expect(page.getByRole('dialog')).toContainText('已脱敏')
        await page.getByRole('dialog').getByRole('button', { name: '关闭' }).click()

        // 正式导出并解析真实 .xlsx
        await page.getByRole('button', { name: '导出' }).click()
        const exportModal = page.getByRole('dialog')
        const downloadPromise = page.waitForEvent('download')
        await exportModal.getByRole('button', { name: '确认导出' }).click()
        const parsed = await parseExportDownload(await downloadPromise)
        expect(parsed.watermark).toContain('zhang_ming')
        expect(parsed.headers).toContain('手机号')
        expect(parsed.recordsByEmployeeNo.get('R1')?.phone).toBe('13800138001')
        expect(parsed.recordsByEmployeeNo.has('R2')).toBe(false)
        expect(parsed.recordsByEmployeeNo.has('R3')).toBe(false)
        await exportModal.getByRole('button', { name: '完成' }).click()

        expect(pageErrors).toEqual([])
      } finally {
        await ctx.close()
      }
    }

    // 2) 李华：同域拒绝优先——见 R1（脱敏 138****8001 + 允许编辑）、不见 R2/R3；页面不渲染导出按钮，直调导出接口得 403 PERMISSION_DENIED
    {
      const ctx = await openFreshContext(browser, fullstack.baseURL)
      try {
        const page = await ctx.newPage()
        const pageErrors = trackPageErrors(page)
        let liHuaAuthHeader = ''
        page.on('request', (req) => {
          if (req.url().includes('/api/v1/tenant/users/employees')) {
            const auth = req.headers().authorization
            if (auth) {
              liHuaAuthHeader = auth
            }
          }
        })

        await loginAndCompleteFirstPasswordChange(page, {
          username: 'li_hua',
          initialPassword: seed.initialPasswords.li_hua,
          newPassword: SUBJECT_PASSWORDS.li_hua,
        })
        await expect(page).toHaveURL(/\/system\/users(?:\?.*)?$/)

        const grid = page.getByRole('grid', { name: '员工列表' })
        const r1Row = grid.getByRole('row', { name: 'R1' })
        await expect(r1Row).toContainText('138****8001')
        await expect(r1Row).toContainText('已脱敏')
        await expect(r1Row.getByRole('button', { name: '编辑' })).toBeVisible()
        await expect(grid.getByRole('row', { name: 'R2' })).toHaveCount(0)
        await expect(grid.getByRole('row', { name: 'R3' })).toHaveCount(0)
        await expect(page.getByRole('button', { name: '导出' })).toHaveCount(0)

        await r1Row.getByRole('button', { name: '详情' }).click()
        await expect(page.getByRole('dialog')).toContainText('138****8001')
        await page.getByRole('dialog').getByRole('button', { name: '关闭' }).click()

        expect(liHuaAuthHeader).toMatch(/^Bearer /)
        const directExportResp = await page.request.post(`${fullstack.backendURL}/api/v1/tenant/users/exports`, {
          headers: { Authorization: liHuaAuthHeader },
          data: { scope: 'all_filtered' },
        })
        expect(directExportResp.status()).toBe(403)
        const directBody = (await directExportResp.json()) as { code: string }
        expect(directBody.code).toBe('PERMISSION_DENIED')

        expect(pageErrors).toEqual([])
      } finally {
        await ctx.close()
      }
    }

    // 3) 王芳：east 区域总监（本部门及下级）——见 R1 与 R2 均为明文且可编辑，导出 .xlsx 含 R1/R2 明文、不含 R3
    {
      const ctx = await openFreshContext(browser, fullstack.baseURL)
      try {
        const page = await ctx.newPage()
        const pageErrors = trackPageErrors(page)

        await loginAndCompleteFirstPasswordChange(page, {
          username: 'wang_fang',
          initialPassword: seed.initialPasswords.wang_fang,
          newPassword: SUBJECT_PASSWORDS.wang_fang,
        })
        await expect(page).toHaveURL(/\/system\/users(?:\?.*)?$/)

        const grid = page.getByRole('grid', { name: '员工列表' })
        await expect(grid.getByRole('row', { name: 'R1' })).toContainText('13800138001')
        await expect(grid.getByRole('row', { name: 'R2' })).toContainText('13800138002')
        await expect(grid.getByRole('row', { name: 'R3' })).toHaveCount(0)

        await grid.getByRole('row', { name: 'R2' }).getByRole('button', { name: '详情' }).click()
        await expect(page.getByRole('dialog')).toContainText('13800138002')
        await page.getByRole('dialog').getByRole('button', { name: '关闭' }).click()

        await page.getByRole('button', { name: '导出' }).click()
        const downloadPromise = page.waitForEvent('download')
        await page.getByRole('dialog').getByRole('button', { name: '确认导出' }).click()
        const parsed = await parseExportDownload(await downloadPromise)
        expect(parsed.recordsByEmployeeNo.get('R1')?.phone).toBe('13800138001')
        expect(parsed.recordsByEmployeeNo.get('R2')?.phone).toBe('13800138002')
        expect(parsed.recordsByEmployeeNo.has('R3')).toBe(false)
        await page.getByRole('dialog').getByRole('button', { name: '完成' }).click()

        expect(pageErrors).toEqual([])
      } finally {
        await ctx.close()
      }
    }

    // 4) 赵磊：仅持 sales_2 的 staff——仅见 R2 脱敏 138****8002，无编辑与导出按钮
    {
      const ctx = await openFreshContext(browser, fullstack.baseURL)
      try {
        const page = await ctx.newPage()
        const pageErrors = trackPageErrors(page)

        await loginAndCompleteFirstPasswordChange(page, {
          username: 'zhao_lei',
          initialPassword: seed.initialPasswords.zhao_lei,
          newPassword: SUBJECT_PASSWORDS.zhao_lei,
        })
        await expect(page).toHaveURL(/\/system\/users(?:\?.*)?$/)

        const grid = page.getByRole('grid', { name: '员工列表' })
        const r2Row = grid.getByRole('row', { name: 'R2' })
        await expect(r2Row).toContainText('138****8002')
        await expect(r2Row).toContainText('已脱敏')
        await expect(r2Row.getByRole('button', { name: '编辑' })).toHaveCount(0)
        await expect(grid.getByRole('row', { name: 'R1' })).toHaveCount(0)
        await expect(grid.getByRole('row', { name: 'R3' })).toHaveCount(0)
        await expect(page.getByRole('button', { name: '导出' })).toHaveCount(0)

        await r2Row.getByRole('button', { name: '详情' }).click()
        await expect(page.getByRole('dialog')).toContainText('138****8002')
        await page.getByRole('dialog').getByRole('button', { name: '关闭' }).click()

        expect(pageErrors).toEqual([])
      } finally {
        await ctx.close()
      }
    }

    // 5) 陈静：双租户主体首次改密后落到 /select-tenant，进入 alpha 见 R1 明文并校验详情与导出 .xlsx
    {
      const ctx = await openFreshContext(browser, fullstack.baseURL)
      try {
        const page = await ctx.newPage()
        const pageErrors = trackPageErrors(page)

        await loginAndCompleteFirstPasswordChange(page, {
          username: 'chen_jing',
          initialPassword: seed.initialPasswords.chen_jing,
          newPassword: SUBJECT_PASSWORDS.chen_jing,
        })
        await expect(page).toHaveURL(/\/select-tenant$/)
        await expect(page.getByTestId(`tenant-card-${TENANT_ALPHA_CODE}`)).toBeVisible()
        await expect(page.getByTestId(`tenant-card-${TENANT_BETA_CODE}`)).toBeVisible()

        await page.getByTestId(`tenant-card-${TENANT_ALPHA_CODE}`).click()
        await expect(page).toHaveURL(/\/system\/users(?:\?.*)?$/)

        const grid = page.getByRole('grid', { name: '员工列表' })
        const r1Row = grid.getByRole('row', { name: 'R1' })
        await expect(r1Row).toContainText('13800138001')
        await expect(grid.getByRole('row', { name: 'R4' })).toHaveCount(0)

        await r1Row.getByRole('button', { name: '详情' }).click()
        await expect(page.getByRole('dialog')).toContainText('13800138001')
        await page.getByRole('dialog').getByRole('button', { name: '关闭' }).click()

        await page.getByRole('button', { name: '导出' }).click()
        const downloadPromise = page.waitForEvent('download')
        await page.getByRole('dialog').getByRole('button', { name: '确认导出' }).click()
        const parsed = await parseExportDownload(await downloadPromise)
        expect(parsed.recordsByEmployeeNo.get('R1')?.phone).toBe('13800138001')
        expect(parsed.recordsByEmployeeNo.has('R4')).toBe(false)
        await page.getByRole('dialog').getByRole('button', { name: '完成' }).click()

        expect(pageErrors).toEqual([])
      } finally {
        await ctx.close()
      }
    }
  })

  test('场景 2：陈静跨租户切换（alpha 仅见 R1 明文 -> 顶栏切到 beta 仅见 R4 且手机号为 —）、双标签页 BroadcastChannel 同步切换、切换前旧访问令牌直调返 AUTH_SESSION_STALE', async ({
    browser,
    fullstack,
  }) => {
    const ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const tab1 = await ctx.newPage()
      const tab1Errors = trackPageErrors(tab1)
      let preSwitchAlphaAuthHeader = ''

      tab1.on('request', (req) => {
        if (req.url().includes('/api/v1/tenant/users/employees') && !preSwitchAlphaAuthHeader) {
          const auth = req.headers().authorization
          if (auth) {
            preSwitchAlphaAuthHeader = auth
          }
        }
      })

      await loginWithChangedPassword(tab1, 'chen_jing', SUBJECT_PASSWORDS.chen_jing)
      await expect(tab1).toHaveURL(/\/select-tenant$/)
      await tab1.getByTestId(`tenant-card-${TENANT_ALPHA_CODE}`).click()
      await expect(tab1).toHaveURL(/\/system\/users(?:\?.*)?$/)
      await expect(tab1.getByTestId('tenant-header-name')).toHaveText(seed.alphaName)
      await expect(tab1.getByRole('grid', { name: '员工列表' }).getByRole('row', { name: 'R1' })).toContainText(
        '13800138001',
      )
      await expect(tab1.getByRole('grid', { name: '员工列表' }).getByRole('row', { name: 'R4' })).toHaveCount(0)

      // 同 BrowserContext 打开第 2 个标签页，初始同样处于 alpha 工作区
      const tab2 = await ctx.newPage()
      const tab2Errors = trackPageErrors(tab2)
      await tab2.goto('/system/users')
      await expect(tab2.getByTestId('tenant-header-name')).toHaveText(seed.alphaName)
      await expect(tab2.getByRole('grid', { name: '员工列表' }).getByRole('row', { name: 'R1' })).toContainText(
        '13800138001',
      )

      // 在 Tab 1 通过顶栏切换器切到租户乙（beta）
      await tab1.getByTestId('workspace-switcher-trigger').click()
      const switcherPopover = tab1.getByRole('dialog', { name: '切换工作区列表' })
      await switcherPopover.getByRole('button', { name: new RegExp(seed.betaName) }).click()

      // Tab 1 切到 beta：仅见 R4 且手机号隐藏为“—”，不见 R1，无导出/编辑按钮
      await expect(tab1.getByTestId('tenant-header-name')).toHaveText(seed.betaName)
      const tab1BetaGrid = tab1.getByRole('grid', { name: '员工列表' })
      const r4RowTab1 = tab1BetaGrid.getByRole('row', { name: 'R4' })
      await expect(r4RowTab1).toBeVisible()
      await expect(r4RowTab1).toContainText('—')
      await expect(r4RowTab1).not.toContainText('13900139004')
      await expect(r4RowTab1.getByRole('button', { name: '编辑' })).toHaveCount(0)
      await expect(tab1BetaGrid.getByRole('row', { name: 'R1' })).toHaveCount(0)
      await expect(tab1.getByRole('button', { name: '导出' })).toHaveCount(0)

      // Tab 2 经 BroadcastChannel 自动同步切到租户乙（beta），旧 alpha 数据彻底清空
      await expect(tab2.getByTestId('tenant-header-name')).toHaveText(seed.betaName)
      const tab2BetaGrid = tab2.getByRole('grid', { name: '员工列表' })
      await expect(tab2BetaGrid.getByRole('row', { name: 'R4' })).toBeVisible()
      await expect(tab2BetaGrid.getByRole('row', { name: 'R1' })).toHaveCount(0)

      // 切换前捕获的旧访问令牌直接请求后端必须返回 401 AUTH_SESSION_STALE
      expect(preSwitchAlphaAuthHeader).toMatch(/^Bearer /)
      const staleResp = await tab1.request.get(`${fullstack.backendURL}/api/v1/tenant/users/employees`, {
        headers: { Authorization: preSwitchAlphaAuthHeader },
      })
      expect(staleResp.status()).toBe(401)
      const staleBody = (await staleResp.json()) as { code: string }
      expect(staleBody.code).toBe('AUTH_SESSION_STALE')

      expect(tab1Errors).toEqual([])
      expect(tab2Errors).toEqual([])
    } finally {
      await ctx.close()
    }
  })

  test('场景 3：迟到响应丢弃——在租户甲拦截并延迟员工列表响应，切到租户乙后放行，租户甲数据绝不覆盖或污染租户乙页面', async ({
    browser,
    fullstack,
  }) => {
    const ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await ctx.newPage()
      const pageErrors = trackPageErrors(page)

      await loginWithChangedPassword(page, 'chen_jing', SUBJECT_PASSWORDS.chen_jing)
      await expect(page).toHaveURL(/\/select-tenant$/)
      await page.getByTestId(`tenant-card-${TENANT_ALPHA_CODE}`).click()
      await expect(page.getByRole('grid', { name: '员工列表' }).getByRole('row', { name: 'R1' })).toBeVisible()

      // 仅对下一次在租户甲发起的员工列表刷新请求挂载延迟拦截门闩
      let interceptedOnce = false
      let markIntercepted!: () => void
      const interceptedPromise = new Promise<void>((resolve) => {
        markIntercepted = resolve
      })
      let releaseDelayedAlphaResponse!: () => void
      const releaseGate = new Promise<void>((resolve) => {
        releaseDelayedAlphaResponse = resolve
      })

      await page.route('**/api/v1/tenant/users/employees*', async (route) => {
        if (!interceptedOnce) {
          interceptedOnce = true
          markIntercepted()
          await releaseGate
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({
              items: [
                {
                  employee_id: '00000000-0000-4000-8000-000000000991',
                  employee_no: 'LATE_ALPHA_R1',
                  display_name: '迟到甲租户记录',
                  username: 'late_alpha_r1',
                  email: 'late_alpha_r1@example.com',
                  phone: '13800138001',
                  phone_level: 'plain',
                  primary_department: {
                    department_id: '00000000-0000-4000-8000-000000000992',
                    name: '销售一部',
                  },
                  part_time_departments: [],
                  position: null,
                  roles: [],
                  member_status: 'active',
                  last_login_at: null,
                  allowed_actions: ['edit'],
                },
              ],
              total: 1,
              page: 1,
              page_size: 20,
            }),
          })
          return
        }
        await route.continue()
      })

      // 在租户甲点击“刷新”触发被拦截的在途请求
      await page.getByRole('button', { name: '刷新' }).click()
      await interceptedPromise

      // 在该请求尚未返回期间立即通过顶栏切换器切到租户乙
      await page.getByTestId('workspace-switcher-trigger').click()
      await page
        .getByRole('dialog', { name: '切换工作区列表' })
        .getByRole('button', { name: new RegExp(seed.betaName) })
        .click()

      await expect(page.getByTestId('tenant-header-name')).toHaveText(seed.betaName)
      const betaGrid = page.getByRole('grid', { name: '员工列表' })
      await expect(betaGrid.getByRole('row', { name: 'R4' })).toBeVisible()

      // 放行迟到的租户甲响应，核验迟到数据被前端丢弃，绝不出现在当前租户乙视图中
      releaseDelayedAlphaResponse()
      await page.waitForTimeout(300)
      await expect(betaGrid.getByRole('row', { name: 'LATE_ALPHA_R1' })).toHaveCount(0)
      await expect(page.getByText('迟到甲租户记录')).toHaveCount(0)
      await expect(betaGrid.getByRole('row', { name: 'R4' })).toBeVisible()

      expect(pageErrors).toEqual([])
    } finally {
      await ctx.close()
    }
  })

  test('场景 4：权限收窄拒下旧文件——张明导出后租户管理员撤销其 sales_1 的 dept_manager 分配（收窄导出域），张明再次下载旧文件提示“权限已变化，请重新生成”', async ({
    browser,
    fullstack,
  }) => {
    const zmCtx = await openFreshContext(browser, fullstack.baseURL)
    const adminCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      // 1. 租户管理员首次登录改密 -> 进入 alpha -> 打开张明详情抽屉，先授予“销售二部 - 部门经理”，使后续撤销 sales_1 时形成导出域收窄
      const adminPage = await adminCtx.newPage()
      const adminErrors = trackPageErrors(adminPage)
      await loginAndCompleteFirstPasswordChange(adminPage, {
        username: seed.adminUsername,
        initialPassword: seed.initialPasswords[seed.adminUsername],
        newPassword: SUBJECT_PASSWORDS.s3a_e2e_admin,
      })
      await expect(adminPage).toHaveURL(/\/select-tenant$/)
      await adminPage.getByTestId(`tenant-card-${TENANT_ALPHA_CODE}`).click()
      await expect(adminPage).toHaveURL(/\/system\/departments(?:\?.*)?$/)

      await adminPage
        .getByRole('navigation', { name: '租户工作区导航' })
        .getByRole('link', { name: '用户管理' })
        .click()
      await expect(adminPage).toHaveURL(/\/system\/users(?:\?.*)?$/)

      const adminUsersGrid = adminPage.getByRole('grid', { name: '员工列表' })
      await adminUsersGrid.getByRole('row', { name: 'SUBJ_ZM' }).getByRole('button', { name: '详情' }).click()
      const zmDetailDrawer = adminPage.getByRole('dialog')
      await expect(zmDetailDrawer).toContainText('部门域：销售一部')

      const deptSelect = zmDetailDrawer.getByRole('combobox', { name: '选择生效部门域' })
      await expect(deptSelect.locator('option', { hasText: '销售二部' })).toBeAttached()
      const sales2Value = await deptSelect.locator('option', { hasText: '销售二部' }).getAttribute('value')
      expect(sales2Value).toBeTruthy()
      await deptSelect.selectOption(sales2Value ?? '')

      const roleSelect = zmDetailDrawer.getByRole('combobox', { name: '选择授予角色' })
      await expect(roleSelect.locator('option', { hasText: '部门经理' })).toBeAttached()
      const deptMgrValue = await roleSelect.locator('option', { hasText: '部门经理' }).getAttribute('value')
      expect(deptMgrValue).toBeTruthy()
      await roleSelect.selectOption(deptMgrValue ?? '')

      const grantRespPromise = adminPage.waitForResponse(
        (res) => res.url().endsWith('/api/v1/tenant/roles/assignments') && res.request().method() === 'POST',
      )
      await zmDetailDrawer.getByRole('button', { name: '添加分配' }).click()
      expect((await grantRespPromise).status()).toBe(201)

      // 2. 张明登录并完成包含 sales_1（R1）与 sales_2（R2）的导出
      const zmPage = await zmCtx.newPage()
      const zmErrors = trackPageErrors(zmPage)

      await loginWithChangedPassword(zmPage, 'zhang_ming', SUBJECT_PASSWORDS.zhang_ming)
      await expect(zmPage).toHaveURL(/\/system\/users(?:\?.*)?$/)

      await zmPage.getByRole('button', { name: '导出' }).click()
      const exportDialog = zmPage.getByRole('dialog')
      const firstDownloadPromise = zmPage.waitForEvent('download')
      await exportDialog.getByRole('button', { name: '确认导出' }).click()
      await firstDownloadPromise
      await expect(exportDialog.getByText('导出成功，已开始下载')).toBeVisible()

      // 3. 管理员撤销张明在“销售一部”的“部门经理”分配（张明对 R1 失去导出权，仅余 sales_2 导出权）
      const revokeRespPromise = adminPage.waitForResponse(
        (res) => res.url().includes('/api/v1/tenant/roles/assignments/') && res.request().method() === 'DELETE',
      )
      await zmDetailDrawer.getByRole('button', { name: /撤销 部门经理（销售一部）/ }).click()
      expect((await revokeRespPromise).status()).toBe(204)

      // 4. 张明点击旧导出任务的“再次下载”，后端逐行对称复核拦截返回 EXPORT_STALE，界面提示“权限已变化，请重新生成”
      await exportDialog.getByRole('button', { name: '再次下载' }).click()
      await expect(exportDialog.getByText('权限已变化，请重新生成')).toBeVisible()

      expect(zmErrors).toEqual([])
      expect(adminErrors).toEqual([])
    } finally {
      await zmCtx.close()
      await adminCtx.close()
    }
  })

  test('场景 6：全路由扫描——遍历全部租户菜单路由（部门管理 / 员工管理 / 角色权限），缺对应权限码时既不显示菜单，直达 URL 也显示“无权限访问”，并覆盖亮暗主题切换', async ({
    browser,
    fullstack,
  }) => {
    // 1) 赵磊（仅持 user:employee:read）：侧栏仅见“员工管理”，直达 /system/departments 与 /system/roles 均显示“无权限访问”
    {
      const ctx = await openFreshContext(browser, fullstack.baseURL)
      try {
        const page = await ctx.newPage()
        const pageErrors = trackPageErrors(page)

        await loginWithChangedPassword(page, 'zhao_lei', SUBJECT_PASSWORDS.zhao_lei)
        await expect(page).toHaveURL(/\/system\/users(?:\?.*)?$/)

        const nav = page.getByRole('navigation', { name: '租户工作区导航' })
        await expect(nav.getByRole('link', { name: '用户管理' })).toBeVisible()
        await expect(nav.getByRole('link', { name: '部门管理' })).toHaveCount(0)
        await expect(nav.getByRole('link', { name: '角色权限' })).toHaveCount(0)
        await expect(nav.getByRole('link', { name: '数据字典' })).toHaveCount(0)
        await expect(nav.getByRole('link', { name: '系统参数' })).toHaveCount(0)

        for (const forbiddenPath of [
          '/system/departments',
          '/system/roles',
          '/system/dictionaries',
          '/system/settings',
        ]) {
          await page.goto(forbiddenPath)
          await expect(page.getByRole('region', { name: '无权限访问' })).toBeVisible()
          await expect(page.getByRole('heading', { name: '无权限访问' })).toBeVisible()
        }

        // 验证亮暗主题切换（brand-light <-> brand-dark）无控制台或渲染异常
        await page.getByRole('button', { name: '切换至暗色模式' }).click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-dark')
        await page.getByRole('button', { name: '切换至亮色模式' }).click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-light')

        expect(pageErrors).toEqual([])
      } finally {
        await ctx.close()
      }
    }

    // 2) org_only_viewer（仅持 org:department:read）：侧栏仅见“部门管理”，直达 /system/users 与 /system/roles 均显示“无权限访问”
    {
      const ctx = await openFreshContext(browser, fullstack.baseURL)
      try {
        const page = await ctx.newPage()
        const pageErrors = trackPageErrors(page)

        await loginAndCompleteFirstPasswordChange(page, {
          username: 'org_only_viewer',
          initialPassword: seed.initialPasswords.org_only_viewer,
          newPassword: SUBJECT_PASSWORDS.org_only_viewer,
        })
        await expect(page).toHaveURL(/\/system\/departments(?:\?.*)?$/)

        const nav = page.getByRole('navigation', { name: '租户工作区导航' })
        await expect(nav.getByRole('link', { name: '部门管理' })).toBeVisible()
        await expect(nav.getByRole('link', { name: '用户管理' })).toHaveCount(0)
        await expect(nav.getByRole('link', { name: '角色权限' })).toHaveCount(0)
        await expect(nav.getByRole('link', { name: '数据字典' })).toHaveCount(0)
        await expect(nav.getByRole('link', { name: '系统参数' })).toHaveCount(0)

        for (const forbiddenPath of ['/system/users', '/system/roles', '/system/dictionaries', '/system/settings']) {
          await page.goto(forbiddenPath)
          await expect(page.getByRole('region', { name: '无权限访问' })).toBeVisible()
          await expect(page.getByRole('heading', { name: '无权限访问' })).toBeVisible()
        }

        expect(pageErrors).toEqual([])
      } finally {
        await ctx.close()
      }
    }
  })

  test('场景 5：真实异步导出（> 2000 行）——经服务层批量补足员工后提交导出（HTTP 202 queued），界面轮询进度直至 worker 生成完成并下载完整 .xlsx', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(120_000)
    const insertedCount = await fullstack.seedSlice3aBulkEmployees({
      tenantCode: TENANT_ALPHA_CODE,
      departmentName: '销售一部',
      count: 2005,
    })
    expect(insertedCount).toBe(2005)

    const ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await ctx.newPage()
      const pageErrors = trackPageErrors(page)

      await loginWithChangedPassword(page, 'wang_fang', SUBJECT_PASSWORDS.wang_fang)
      await expect(page).toHaveURL(/\/system\/users(?:\?.*)?$/)

      await page.getByRole('button', { name: '导出' }).click()
      const exportDialog = page.getByRole('dialog')

      const createExportRespPromise = page.waitForResponse(
        (res) => res.url().endsWith('/api/v1/tenant/users/exports') && res.request().method() === 'POST',
      )
      const downloadPromise = page.waitForEvent('download', { timeout: 60_000 })

      await exportDialog.getByRole('button', { name: '确认导出' }).click()
      const createExportResp = await createExportRespPromise
      expect(createExportResp.status()).toBe(202)

      // 观察到轮询状态并等待真实 Procrastinate worker 消费 outbox 生成 >2000 行文件自动触发下载
      const download = await downloadPromise
      await expect(exportDialog.getByText('导出成功，已开始下载')).toBeVisible()

      const parsed = await parseExportDownload(download)
      expect(parsed.totalDataRows).toBeGreaterThan(2000)
      expect(parsed.recordsByEmployeeNo.get('R1')?.phone).toBe('13800138001')
      expect(parsed.recordsByEmployeeNo.get('R2')?.phone).toBe('13800138002')

      expect(pageErrors).toEqual([])
    } finally {
      await ctx.close()
    }
  })
})
