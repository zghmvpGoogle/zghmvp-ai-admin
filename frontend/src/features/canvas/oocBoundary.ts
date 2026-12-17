import type { Plan } from '@/api/generated/model'
import { nodeDisplayName, type Step } from './model'
import type { Catalogue, Spec } from './schema'

export type OocFallbackReason = 'operator' | 'regex' | 'join_mode'

export interface OocFallbackNode {
  id: string
  label: string
  reason: OocFallbackReason
}

const RE2_SAFE_ESCAPES = new Set([
  't',
  'n',
  'r',
  '\\',
  '.',
  '^',
  '$',
  '*',
  '+',
  '?',
  '(',
  ')',
  '[',
  ']',
  '{',
  '}',
  '|',
  '-',
  '/',
])

/**
 * 与后端 out_of_core.py:is_re2_pattern_equivalent_to_rust_regex 严格对齐：
 * DuckDB RE2 的 \s/\w/\d/\b 与 (?i) 仅按 ASCII 处理，而 Polars Rust regex 按 Unicode 处理
 * （如 \s 匹配全角空格、\w 匹配中文），因此含此类语法的正则明确判为仅内存模式。
 */
export function isRe2PatternEquivalentToRustRegex(pattern: unknown): boolean {
  if (typeof pattern !== 'string' || pattern.length === 0) return true
  const n = pattern.length
  let i = 0
  let inClass = false
  let classStart = false
  while (i < n) {
    const ch = pattern[i]
    if (ch === '\\') {
      if (i + 1 >= n) return false
      const nxt = pattern.charAt(i + 1)
      if (!RE2_SAFE_ESCAPES.has(nxt)) return false
      i += 2
      if (inClass) classStart = false
      continue
    }
    if (inClass) {
      if (ch === ']' && !classStart) {
        inClass = false
        i += 1
        continue
      }
      if (ch === '^' && classStart) {
        i += 1
        continue
      }
      if (ch === '[') return false
      if (i + 1 < n) {
        const pair = pattern.slice(i, i + 2)
        if (pair === '&&' || pair === '--' || pair === '~~') return false
      }
      classStart = false
      i += 1
      continue
    }
    if (ch === '[') {
      inClass = true
      classStart = true
      i += 1
      continue
    }
    if (ch === '(' && i + 1 < n && pattern[i + 1] === '?') {
      if (i + 2 >= n || pattern[i + 2] !== ':') return false
      i += 3
      continue
    }
    i += 1
  }
  return !inClass
}

/**
 * 与后端 out_of_core.py:is_re2_extract_equivalent_to_rust_regex 严格对齐。
 */
export function isRe2ExtractEquivalentToRustRegex(pattern: unknown, groupIndex: unknown): boolean {
  if (!isRe2PatternEquivalentToRustRegex(pattern)) return false
  const idx = typeof groupIndex === 'number' ? groupIndex : 0
  if (idx <= 0 || typeof pattern !== 'string') return true
  const n = pattern.length
  let i = 0
  let inClass = false
  let classStart = false
  while (i < n) {
    const ch = pattern[i]
    if (ch === '\\') {
      i += 2
      if (inClass) classStart = false
      continue
    }
    if (inClass) {
      if (ch === ']' && !classStart) inClass = false
      else if (!(ch === '^' && classStart)) classStart = false
      i += 1
      continue
    }
    if (ch === '[') {
      inClass = true
      classStart = true
      i += 1
      continue
    }
    if (ch === '(' && i + 2 < n && pattern[i + 1] === '?' && pattern[i + 2] === ':') {
      i += 3
      continue
    }
    if (ch === '?' || ch === '*' || ch === '|') return false
    if (ch === '{' && i + 1 < n && pattern[i + 1] === '0') return false
    i += 1
  }
  return true
}

/**
 * 与后端 out_of_core.py:rust_regex_replacement_to_re2 严格对齐：
 * 仅允许字面量、$$ 以及 $0-$9 / ${0}-${9} 捕获组替换在受控外存 DuckDB RE2 路径执行；
 * 命名捕获组（${name} / $name）或双位数捕获组（$10+）将自动回落内存 Polars 执行。
 */
export function isRe2ReplacementSupported(replacement: unknown): boolean {
  if (typeof replacement !== 'string' || replacement.length === 0) return true
  const n = replacement.length
  let i = 0
  while (i < n) {
    const ch = replacement[i]
    if (ch === '$') {
      if (i + 1 >= n) return true
      const nxt = replacement.charAt(i + 1)
      if (nxt === '$') {
        i += 2
        continue
      }
      if (nxt === '{') {
        const end = replacement.indexOf('}', i + 2)
        if (end === -1) return false
        const token = replacement.slice(i + 2, end)
        if (token.length === 1 && token >= '0' && token <= '9') {
          i = end + 1
          continue
        }
        return false
      }
      if (nxt >= '0' && nxt <= '9') {
        if (i + 2 < n && /[A-Za-z0-9_]/.test(replacement.charAt(i + 2))) {
          return false
        }
        i += 2
        continue
      }
      if (/[A-Za-z_]/.test(nxt)) {
        return false
      }
      i += 1
      continue
    }
    i += 1
  }
  return true
}

export function oocFallbackReason(step: Step, specs: Catalogue): OocFallbackReason | null {
  const spec = specs[step.type]
  if (!spec) return null
  if (spec.out_of_core_supported === false) return 'operator'
  if (spec.out_of_core_supported !== true) return null

  const cfg = step.config as Record<string, unknown> | undefined
  if (!cfg) return null
  if (step.type === 'clean') {
    if (cfg.action === 'regex_replace') {
      if (!isRe2PatternEquivalentToRustRegex(cfg.pattern) || !isRe2ReplacementSupported(cfg.replacement)) {
        return 'regex'
      }
    } else if (cfg.action === 'regex_extract') {
      if (!isRe2ExtractEquivalentToRustRegex(cfg.pattern, cfg.group_index)) {
        return 'regex'
      }
    }
  }
  if (step.type === 'join') {
    if (cfg.match_mode === 'fuzzy' || cfg.match_mode === 'asof') {
      return 'join_mode'
    }
  }
  if (step.type === 'standardize' && Array.isArray(cfg.rules)) {
    for (const rule of cfg.rules) {
      if (rule && typeof rule === 'object' && (rule as Record<string, unknown>).kind === 'regex_replace') {
        const item = rule as Record<string, unknown>
        if (!isRe2PatternEquivalentToRustRegex(item.pattern) || !isRe2ReplacementSupported(item.replacement)) {
          return 'regex'
        }
      }
    }
  }
  return null
}

export function listOocFallbackNodes(plan: Plan, specs: Catalogue): OocFallbackNode[] {
  const result: OocFallbackNode[] = []
  for (const node of plan.nodes) {
    const reason = oocFallbackReason(node, specs)
    if (reason !== null) {
      result.push({
        id: node.id,
        label: nodeDisplayName(plan, node.id, specs),
        reason,
      })
    }
  }
  return result
}

export function oocCapabilityHint(spec: Spec): string | null {
  if (spec.out_of_core_supported === true) return '支持大数据集外存溢盘执行'
  if (spec.out_of_core_supported === false) return '仅支持内存模式执行（大数据集将自动回落内存）'
  return null
}
