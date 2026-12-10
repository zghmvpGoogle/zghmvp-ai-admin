// node --test 运行（pnpm test:e2e-support）
import assert from 'node:assert/strict'
import { createServer, type Server } from 'node:http'
import { after, test } from 'node:test'

import { extractModuleImports, warmViteModuleGraph } from './vite-warmup.ts'

const servers: Server[] = []

after(() => {
  for (const server of servers) {
    server.close()
  }
})

/** 模拟 Vite 改写后的模块图：入口静态导入布局，布局动态导入路由分包，分包再静态导入页面组件。 */
async function serveModuleGraph(modules: Record<string, string>): Promise<{ baseURL: string; requested: string[] }> {
  const requested: string[] = []
  const server = createServer((req, res) => {
    const url = req.url ?? '/'
    requested.push(url)
    if (url === '/') {
      res.setHeader('content-type', 'text/html')
      res.end('<html><body><script type="module" src="/src/main.tsx"></script></body></html>')
      return
    }
    const body = Object.hasOwn(modules, url) ? modules[url] : null
    if (body === null) {
      res.statusCode = 500
      res.end('Internal server error: transform failed')
      return
    }
    res.setHeader('content-type', 'text/javascript')
    res.end(body)
  })
  servers.push(server)
  await new Promise<void>((resolveListen) => server.listen(0, '127.0.0.1', resolveListen))
  const address = server.address()
  assert.ok(address !== null && typeof address !== 'string')
  return { baseURL: `http://127.0.0.1:${String(address.port)}`, requested }
}

void test('抓取经动态导入才可达的路由分包及其依赖', async () => {
  const { baseURL, requested } = await serveModuleGraph({
    '/src/main.tsx': 'import { a } from "/src/layout.tsx";\nimport "/src/styles.css";',
    '/src/layout.tsx': 'export const a = 1;\nconst lazy = () => import("/src/routes/users.tsx?tsr-split=component");',
    '/src/styles.css': '/* css */',
    '/src/routes/users.tsx?tsr-split=component': 'import { UsersPage } from "/src/features/users/UsersPage.tsx";',
    '/src/features/users/UsersPage.tsx': 'import { useQuery } from "/node_modules/.vite/deps/react-query.js?v=1";',
    '/node_modules/.vite/deps/react-query.js?v=1': 'export const useQuery = 1;',
  })
  const result = await warmViteModuleGraph(baseURL, { concurrency: 2 })
  assert.equal(result.modules, 6)
  assert.ok(requested.includes('/src/routes/users.tsx?tsr-split=component'))
  assert.ok(requested.includes('/src/features/users/UsersPage.tsx'))
  assert.ok(requested.includes('/node_modules/.vite/deps/react-query.js?v=1'))
})

void test('模块转换失败时抛错，不把半热的环境交给用例', async () => {
  const { baseURL } = await serveModuleGraph({
    '/src/main.tsx': 'const lazy = () => import("/src/routes/broken.tsx?tsr-split=component");',
  })
  await assert.rejects(warmViteModuleGraph(baseURL), /broken\.tsx\?tsr-split=component 返回 HTTP 500/)
})

void test('只提取以 / 开头的改写后导入，忽略裸模块名与字符串里的相对路径', () => {
  assert.deepEqual(
    extractModuleImports(
      'import x from "/src/a.ts"; export { y } from "/src/b.ts"; import("/src/c.ts"); import "./rel.js"; from "react"',
    ),
    ['/src/a.ts', '/src/b.ts', '/src/c.ts'],
  )
})
