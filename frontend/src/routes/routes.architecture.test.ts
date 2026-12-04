const routeFiles = Object.keys(import.meta.glob('./**/*.{ts,tsx}')).filter((path) => !path.endsWith('.test.ts'))

test('routes/ 顶层只有 __root.tsx 和 _public、_platform、_tenant 三个分组', () => {
  const outside = routeFiles.filter((path) => !/^\.\/(__root\.tsx|_(public|platform|tenant)\/.+)$/.test(path))
  expect(outside).toEqual([])
})
