import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import type { Plan } from '@/api/generated/model'
import { CanvasBanners } from './CanvasBanners'
import { NodeLibrary } from './NodeLibrary'
import {
  isRe2ExtractEquivalentToRustRegex,
  isRe2PatternEquivalentToRustRegex,
  isRe2ReplacementSupported,
  listOocFallbackNodes,
} from './oocBoundary'
import type { Catalogue, Spec } from './schema'

function makeSpec(overrides: Partial<Spec> & Pick<Spec, 'type' | 'label' | 'category'>): Spec {
  return {
    type: overrides.type,
    label: overrides.label,
    category: overrides.category,
    icon: overrides.icon ?? 'columns',
    description: overrides.description ?? `${overrides.label}说明`,
    privacy: overrides.privacy ?? 'row_filter',
    inputs: overrides.inputs ?? [{ name: 'main', label: '输入', required: true }],
    outputs: overrides.outputs ?? [{ name: 'output', label: '输出' }],
    config_version: 1,
    config_schema: overrides.config_schema ?? {},
    transform: overrides.transform ?? 'identity',
    can_add: true,
    form: { properties: {} },
    primary: 'output',
    out_of_core_supported: overrides.out_of_core_supported,
  }
}

const SAMPLE_SPECS: Catalogue = {
  dataset: makeSpec({
    type: 'dataset',
    label: '数据集',
    category: '数据来源',
    icon: 'database',
    privacy: 'source',
    inputs: [],
    out_of_core_supported: true,
  }),
  convert_type: makeSpec({
    type: 'convert_type',
    label: '类型转换',
    category: '变换',
    out_of_core_supported: true,
  }),
  clean: makeSpec({
    type: 'clean',
    label: '文本清洗',
    category: '变换',
    out_of_core_supported: true,
  }),
  standardize: makeSpec({
    type: 'standardize',
    label: '口径标准化',
    category: '变换',
    out_of_core_supported: true,
  }),
  formula: makeSpec({
    type: 'formula',
    label: '自定义公式',
    category: '汇总与计算',
    transform: 'formula',
    out_of_core_supported: true,
  }),
  sql: makeSpec({
    type: 'sql',
    label: 'SQL 查询',
    category: '代码',
    icon: 'query',
    transform: 'sql',
    out_of_core_supported: false,
  }),
  excel: makeSpec({
    type: 'excel',
    label: '临时 Excel',
    category: '数据来源',
    icon: 'database',
    privacy: 'source',
    inputs: [],
    out_of_core_supported: false,
  }),
}

function renderBanners(plan: Plan, onLocateNode = vi.fn()) {
  return render(
    <CanvasBanners
      conflict={false}
      draftError=""
      draftConflictError={false}
      validationError=""
      draftReady={false}
      draftUnavailable={false}
      corruptedMessage=""
      dirty={false}
      busy={false}
      hasModal={false}
      pending={[]}
      author={true}
      plan={plan}
      specs={SAMPLE_SPECS}
      onRetrySync={vi.fn()}
      onReopen={vi.fn()}
      onDiscard={vi.fn()}
      onRestorePendingDraft={vi.fn()}
      onLocateNode={onLocateNode}
      onInspectPendingPython={vi.fn()}
    />,
  )
}

const DS_ID = '00000000-0000-4000-8000-000000000001'

describe('BL-012 受控外存与内存回落边界提示', () => {
  it('纯外存算子画布（含新增 convert_type/clean/standardize/formula）不展示内存回落提示', () => {
    const plan: Plan = {
      schema_version: 2,
      nodes: [
        { id: 'n1', type: 'dataset', config_version: 1, label: '销售明细', config: { dataset_id: DS_ID } },
        { id: 'n2', type: 'convert_type', config_version: 1, label: '金额转数值', config: { column: 'price' } },
        {
          id: 'n3',
          type: 'clean',
          config_version: 1,
          label: '提取区号',
          config: {
            column: 'sku',
            action: 'regex_replace',
            pattern: '^([A-Z]{2})-([0-9]+)$',
            replacement: '$1-${2}$$',
          },
        },
        {
          id: 'n4',
          type: 'standardize',
          config_version: 1,
          label: '渠道标准化',
          config: {
            column: 'channel',
            rules: [{ kind: 'regex_replace', pattern: '^(?:天猫|京东)-([0-9]+)$', replacement: '$1' }],
          },
        },
        {
          id: 'n5',
          type: 'formula',
          config_version: 1,
          label: '毛利率',
          config: { alias: 'margin', expression: 'price / qty' },
        },
      ],
      edges: [],
    }
    renderBanners(plan)
    expect(screen.queryByTestId('ooc-fallback-notice')).not.toBeInTheDocument()
  })

  it('包含仅内存算子（如 SQL / 临时 Excel）或非 RE2 Unicode/扩展正则时展示非阻断提示并可定位节点', async () => {
    const user = userEvent.setup()
    const onLocateNode = vi.fn()
    const plan: Plan = {
      schema_version: 2,
      nodes: [
        { id: 'n1', type: 'dataset', config_version: 1, label: '销售明细', config: { dataset_id: DS_ID } },
        {
          id: 'n2',
          type: 'sql',
          config_version: 1,
          label: 'SQL 自定义汇总',
          config: { sql: 'SELECT count(*) FROM dataset' },
        },
        {
          id: 'n3',
          type: 'clean',
          config_version: 1,
          label: '命名分组替换',
          config: { column: 'sku', action: 'regex_replace', pattern: '([A-Z]+)', replacement: '${code}' },
        },
        {
          id: 'n4',
          type: 'standardize',
          config_version: 1,
          label: '中文简写正则',
          config: {
            column: 'channel',
            rules: [{ kind: 'regex_replace', pattern: '\\w+', replacement: 'X' }],
          },
        },
      ],
      edges: [],
    }
    renderBanners(plan, onLocateNode)

    const notice = screen.getByTestId('ooc-fallback-notice')
    expect(notice).toHaveAttribute('role', 'status')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(notice).toHaveTextContent('大数据集运行时将自动回落内存模式')

    const sqlBtn = screen.getByRole('button', { name: '定位仅内存执行节点：SQL 自定义汇总' })
    const regexBtn = screen.getByRole('button', { name: '定位仅内存执行节点：命名分组替换（Unicode/扩展正则）' })
    const unicodeBtn = screen.getByRole('button', { name: '定位仅内存执行节点：中文简写正则（Unicode/扩展正则）' })
    await user.click(sqlBtn)
    await user.click(regexBtn)
    await user.click(unicodeBtn)
    expect(onLocateNode).toHaveBeenNthCalledWith(1, 'n2')
    expect(onLocateNode).toHaveBeenNthCalledWith(2, 'n3')
    expect(onLocateNode).toHaveBeenNthCalledWith(3, 'n4')
  })

  it('超过 3 个回落节点时折叠展示总数避免挤压画布高度', () => {
    const plan: Plan = {
      schema_version: 2,
      nodes: [
        { id: 'n1', type: 'sql', config_version: 1, label: 'SQL 1', config: { sql: 'SELECT count(*) FROM dataset' } },
        { id: 'n2', type: 'sql', config_version: 1, label: 'SQL 2', config: { sql: 'SELECT count(*) FROM dataset' } },
        { id: 'n3', type: 'excel', config_version: 1, label: '临时表', config: { columns: { brand: 'dimension' } } },
        { id: 'n4', type: 'sql', config_version: 1, label: 'SQL 4', config: { sql: 'SELECT count(*) FROM dataset' } },
      ],
      edges: [],
    }
    expect(listOocFallbackNodes(plan, SAMPLE_SPECS)).toHaveLength(4)
    renderBanners(plan)
    expect(screen.getByTestId('ooc-fallback-notice')).toHaveTextContent('等 4 个节点')
  })

  it('isRe2PatternEquivalentToRustRegex / Extract / Replacement 与后端 RE2 等价子集规则完全一致', () => {
    expect(isRe2PatternEquivalentToRustRegex('^([A-Z]{2})-([0-9]+)$')).toBe(true)
    expect(isRe2PatternEquivalentToRustRegex('(?:天猫|京东)-[0-9]+')).toBe(true)
    expect(isRe2PatternEquivalentToRustRegex('\\s+')).toBe(false)
    expect(isRe2PatternEquivalentToRustRegex('\\w+')).toBe(false)
    expect(isRe2PatternEquivalentToRustRegex('\\d+')).toBe(false)
    expect(isRe2PatternEquivalentToRustRegex('\\bfoo\\b')).toBe(false)
    expect(isRe2PatternEquivalentToRustRegex('(?i)abc')).toBe(false)
    expect(isRe2PatternEquivalentToRustRegex('[[:space:]]+')).toBe(false)

    expect(isRe2ExtractEquivalentToRustRegex('^([A-Z]{2})-([0-9]+)$', 2)).toBe(true)
    expect(isRe2ExtractEquivalentToRustRegex('^([A-Z]+)(?:-([0-9]+))?$', 2)).toBe(false)
    expect(isRe2ExtractEquivalentToRustRegex('^([A-Z]+)(?:-([0-9]+))?$', 0)).toBe(true)

    expect(isRe2ReplacementSupported('')).toBe(true)
    expect(isRe2ReplacementSupported('$1-${2}-$$')).toBe(true)
    expect(isRe2ReplacementSupported('$10')).toBe(false)
    expect(isRe2ReplacementSupported('${name}')).toBe(false)
    expect(isRe2ReplacementSupported('$foo')).toBe(false)
    expect(isRe2ReplacementSupported('${1')).toBe(false)
  })

  it('NodeLibrary 在工具提示与无障碍描述中区分外存溢盘支持与仅内存算子', () => {
    render(<NodeLibrary specs={SAMPLE_SPECS} disabled={false} add={vi.fn()} />)
    expect(document.getElementById('desc-formula')).toHaveTextContent('支持大数据集外存溢盘执行')
    expect(document.getElementById('desc-sql')).toHaveTextContent('仅支持内存模式执行')
    const sqlWrapper = document.querySelector('[data-ooc-supported="false"]')
    const formulaWrapper = document.querySelector('[data-ooc-supported="true"]')
    expect(sqlWrapper).not.toBeNull()
    expect(formulaWrapper).not.toBeNull()
  })
})
