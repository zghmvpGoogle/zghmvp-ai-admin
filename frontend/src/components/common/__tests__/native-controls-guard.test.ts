import { readdirSync, readFileSync } from 'node:fs'
import path from 'node:path'

const SRC_ROOT = path.resolve(process.cwd(), 'src')

const FORBIDDEN_INPUT_TYPES = new Set([
  'datetime-local',
  'date',
  'time',
  'month',
  'week',
  'checkbox',
  'radio',
  'number',
  'file',
])

function collectTsxSourceFiles(dir: string): string[] {
  const results: string[] = []
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const fullPath = path.join(dir, entry.name)
    if (entry.isDirectory()) {
      if (entry.name === '__tests__' || entry.name === 'generated') {
        continue
      }
      results.push(...collectTsxSourceFiles(fullPath))
      continue
    }
    if (entry.isFile() && entry.name.endsWith('.tsx') && !entry.name.endsWith('.test.tsx')) {
      results.push(fullPath)
    }
  }
  return results
}

function stripComments(source: string): string {
  return source.replace(/\/\*[\s\S]*?\*\//g, '').replace(/(^|[^:\\])\/\/[^\n]*/g, '$1')
}

function getLineNumber(text: string, index: number): number {
  return text.slice(0, index).split('\n').length
}

describe('机器防线：禁止在业务与通用 TSX 源码中引入原生浏览器表单控件', () => {
  test('frontend/src/**/*.tsx（排除 __tests__）中零原生 <select>/<option>/<textarea> 及禁止类型的 <input>/<Input>', () => {
    const files = collectTsxSourceFiles(SRC_ROOT)
    expect(files.length).toBeGreaterThan(0)

    const violations: string[] = []

    for (const filePath of files) {
      const raw = readFileSync(filePath, 'utf-8')
      const cleaned = stripComments(raw)
      const relPath = path.relative(SRC_ROOT, filePath)

      // 多行输入用 HeroUI TextArea，文件选择用 react-aria FileTrigger / DropZone
      for (const match of cleaned.matchAll(/<(select|option|textarea)(?=[\s>/])/g)) {
        const line = getLineNumber(cleaned, match.index)
        violations.push(`${relPath}:${String(line)} 发现原生 <${match[1] ?? 'select'}>`)
      }

      for (const match of cleaned.matchAll(/<(input|Input)\b[^>]*>/g)) {
        const tag = match[0]
        const typeMatch = /\btype\s*=\s*(?:"([^"]+)"|'([^']+)'|\{\s*(?:"([^"]+)"|'([^']+)')\s*\})/.exec(tag)
        const resolvedType = typeMatch?.[1] ?? typeMatch?.[2] ?? typeMatch?.[3] ?? typeMatch?.[4] ?? ''
        if (FORBIDDEN_INPUT_TYPES.has(resolvedType)) {
          const line = getLineNumber(cleaned, match.index)
          violations.push(`${relPath}:${String(line)} 发现禁用控件 <${match[1] ?? 'input'} type="${resolvedType}">`)
        }
      }
    }

    expect(violations).toEqual([])
  })
})
