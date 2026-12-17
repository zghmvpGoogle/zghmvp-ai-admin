import type { JsonValue, Plan, Scalar } from '@/api/generated/model'

export interface ChartBrushSelection {
  readonly field: string
  readonly values: Scalar[]
}

export interface ChartDrillCrumb {
  readonly field: string
  readonly value: Scalar
}

export interface ChartSelectionPredicate {
  readonly field: string
  readonly values: Scalar[]
}

export interface ChartBranchSelection {
  readonly predicates: ChartSelectionPredicate[]
}

export interface ChartSelectionSafetyFlags {
  suppressed?: boolean
  protectedDisplay?: boolean
  schemaOnly?: boolean
  personal?: boolean
}

/**
 * 隐私与小样本保护门禁：只要任一保护标记生效，强制禁用框选多选、下钻和选区建分支。
 */
export function canEnableChartSelection(flags: ChartSelectionSafetyFlags): boolean {
  return !(flags.suppressed || flags.protectedDisplay || flags.schemaOnly || flags.personal)
}

/**
 * 从 chart_config.drill_hierarchy 解析合法的有序多层级下钻维度链（至少 2 个不同且存在于结果列中的维度列）。
 */
export function readDrillHierarchy(
  chartConfig: Record<string, JsonValue> | { drill_hierarchy?: readonly string[] } | undefined,
  columns: Readonly<Record<string, string>>,
): string[] {
  const raw = chartConfig && 'drill_hierarchy' in chartConfig ? chartConfig.drill_hierarchy : undefined
  if (!Array.isArray(raw)) {
    return []
  }
  const available = new Set(Object.keys(columns))
  const seen = new Set<string>()
  const result: string[] = []
  for (const item of raw) {
    if (typeof item !== 'string') continue
    const clean = item.trim()
    if (!clean || seen.has(clean) || !available.has(clean)) continue
    seen.add(clean)
    result.push(clean)
  }
  return result.length >= 2 ? result : []
}

/**
 * 合并完整父层下钻路径与当前矩形框选为结构化谓词链：
 * - 仅下钻未框选：返回全部父层路径谓词；
 * - 仅框选未下钻：返回框选多选谓词；
 * - 下钻后再框选：依次保留全部父层路径 + 当前层级框选，彻底避免跨父级同名子级混入。
 */
export function buildEffectiveChartSelection(
  drillPath: readonly ChartDrillCrumb[],
  brushSelection: ChartBrushSelection | null,
): ChartBranchSelection {
  const predicates: ChartSelectionPredicate[] = []
  const seenFields = new Set<string>()
  for (const crumb of drillPath) {
    const field = crumb.field.trim()
    if (!field || seenFields.has(field)) continue
    seenFields.add(field)
    predicates.push({ field, values: [crumb.value] })
  }
  if (brushSelection && brushSelection.field.trim() && brushSelection.values.length > 0) {
    const brushField = brushSelection.field.trim()
    const existingIdx = predicates.findIndex((p) => p.field === brushField)
    if (existingIdx >= 0) {
      predicates[existingIdx] = { field: brushField, values: [...brushSelection.values] }
    } else {
      predicates.push({ field: brushField, values: [...brushSelection.values] })
    }
  }
  return { predicates }
}

/**
 * 将完整下钻父路径与可选框选/点击值转换为仪表盘多维联动过滤字典（保留所有父层级键值，绝不丢失上级路径）。
 */
export function buildDrillLinkageFilters(
  drillPath: readonly ChartDrillCrumb[],
  activeSelection: { field: string; values: readonly Scalar[] } | null,
  linkageKeys: readonly string[],
): Record<string, Scalar | Scalar[]> {
  const allowed = new Set(linkageKeys)
  const out: Record<string, Scalar | Scalar[]> = {}
  for (const crumb of drillPath) {
    if (allowed.size === 0 || allowed.has(crumb.field)) {
      out[crumb.field] = crumb.value
    }
  }
  if (activeSelection && activeSelection.values.length > 0) {
    const key =
      allowed.size === 0 || allowed.has(activeSelection.field)
        ? activeSelection.field
        : (linkageKeys[0] ?? activeSelection.field)
    const firstValue = activeSelection.values[0]
    if (key && firstValue !== undefined) {
      out[key] = activeSelection.values.length === 1 ? firstValue : [...activeSelection.values]
    }
  }
  return out
}

/** 格式化选区谓词链的人类可读摘要，例如「region = 华东 · store ∈ [朝阳店, 中心店]」。 */
export function formatSelectionPredicatesSummary(predicates: readonly ChartSelectionPredicate[]): string {
  return predicates
    .map((p) => {
      if (p.values.length === 1) {
        return `${p.field} = ${String(p.values[0])}`
      }
      const preview = p.values.slice(0, 3).map(String).join('、')
      return `${p.field} ∈ [${preview}${p.values.length > 3 ? ` 等 ${String(p.values.length)} 项` : ''}]`
    })
    .join(' · ')
}

/**
 * 识别画布节点中已明确保证可加性的聚合度量列（仅限 aggregate 节点的 sum / count 口径；
 * avg / min / max / distinct_person / ratio / 未知来源一律视为非可加，严禁客户端隐式二次求和）。
 */
export function extractAdditiveAggregateColumns(
  plan: Plan | undefined,
  nodeId: string | undefined,
): ReadonlySet<string> {
  if (!plan || !nodeId) {
    return new Set()
  }
  let target = plan.nodes.find((n) => n.id === nodeId)
  if (!target) {
    return new Set()
  }
  // 图表节点沿上游追溯一步查找其直接来源聚合节点
  if (target.type === 'chart') {
    const incoming = plan.edges.find((e) => e.target === target?.id)
    if (incoming) {
      target = plan.nodes.find((n) => n.id === incoming.source)
    }
  }
  if (!target || target.type !== 'aggregate') {
    return new Set()
  }
  const additive = new Set<string>()
  for (const measure of target.config.measures) {
    if ((measure.op === 'sum' || measure.op === 'count') && measure.alias) {
      additive.add(measure.alias)
    }
  }
  return additive
}

function isNumericDtype(dtype: string | undefined): boolean {
  if (!dtype) return false
  const lower = dtype.toLowerCase()
  return (
    lower.includes('int') ||
    lower.includes('float') ||
    lower.includes('decimal') ||
    lower.includes('num') ||
    lower.includes('double')
  )
}

function toFiniteNumber(value: unknown): number | null {
  if (typeof value === 'number' && Number.isFinite(value)) return value
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value)
    return Number.isFinite(parsed) ? parsed : null
  }
  return null
}

export type DrillAggregationMode = 'exact_rows' | 'proven_additive_sum' | 'preserved_rows'

export interface ComputedDrillView {
  enabled: boolean
  activeField: string | null
  depth: number
  maxDepth: number
  canDrillDown: boolean
  filteredRows: Array<Record<string, Scalar | null>>
  /** 与 filteredRows 一一对应的当前层级下钻真实维值（即使 preserved_rows 展平多子行时也准确映射到当前层级维值）。 */
  rowDrillKeys: Array<Scalar | null>
  /** 若因非可加度量或预览截断保留原始子行，提供组合维度标签供 X 轴不覆盖区分展示。 */
  rowDisplayLabels: string[] | null
  aggregationMode: DrillAggregationMode
  isPreviewTruncated: boolean
  drillNotice: string | null
  breadcrumbs: Array<{ label: string; depth: number; field?: string; value?: Scalar }>
}

/**
 * 按当前下钻路径过滤并安全呈现当前层级视图：
 * - 受保护结果（suppressed/protected/schemaOnly/personal）直接禁用不可绕过；
 * - 绝不对均值、比率、百分率或未明确声明 sum/count 的列隐式求和，也绝不用 toFixed 静默截断精度；
 * - 若输入结果本身为截断预览（truncated 或 totalRowCount > rows.length），严禁聚合冒充全量统计，保留原始行并明确提示。
 */
export function computeDrillView({
  rows,
  columns,
  drillHierarchy,
  drillPath,
  isProtected = false,
  truncated = false,
  totalRowCount,
  additiveColumns,
  measureFields,
}: {
  rows: ReadonlyArray<Record<string, Scalar | null>>
  columns: Readonly<Record<string, string>>
  drillHierarchy: readonly string[]
  drillPath: readonly ChartDrillCrumb[]
  isProtected?: boolean
  truncated?: boolean
  totalRowCount?: number
  additiveColumns?: ReadonlySet<string>
  measureFields?: readonly string[]
}): ComputedDrillView {
  if (isProtected || drillHierarchy.length < 2) {
    return {
      enabled: false,
      activeField: null,
      depth: 0,
      maxDepth: 0,
      canDrillDown: false,
      filteredRows: isProtected ? [] : [...rows],
      rowDrillKeys: [],
      rowDisplayLabels: null,
      aggregationMode: 'exact_rows',
      isPreviewTruncated: false,
      drillNotice: null,
      breadcrumbs: [],
    }
  }

  const isPreviewTruncated = truncated || (typeof totalRowCount === 'number' && totalRowCount > rows.length)
  const safeDepth = Math.min(drillPath.length, drillHierarchy.length - 1)
  const effectivePath = drillPath.slice(0, safeDepth)
  const activeField = drillHierarchy[safeDepth] ?? drillHierarchy[0] ?? null

  const matchedRows = rows.filter((row) =>
    effectivePath.every((crumb) => {
      const cell = row[crumb.field]
      if (cell === null || cell === undefined) return false
      return String(cell) === String(crumb.value)
    }),
  )

  const breadcrumbs: ComputedDrillView['breadcrumbs'] = [{ label: `全部（${drillHierarchy[0] ?? ''}）`, depth: 0 }]
  effectivePath.forEach((crumb, idx) => {
    breadcrumbs.push({
      label: `${crumb.field}: ${String(crumb.value)}`,
      depth: idx + 1,
      field: crumb.field,
      value: crumb.value,
    })
  })

  if (!activeField || matchedRows.length === 0) {
    return {
      enabled: true,
      activeField,
      depth: safeDepth,
      maxDepth: drillHierarchy.length - 1,
      canDrillDown: safeDepth < drillHierarchy.length - 1,
      filteredRows: matchedRows,
      rowDrillKeys: [],
      rowDisplayLabels: null,
      aggregationMode: 'exact_rows',
      isPreviewTruncated,
      drillNotice: isPreviewTruncated
        ? `当前结果基于截断预览样本（${String(rows.length)} / ${String(totalRowCount ?? rows.length)} 行），如需全量统计请基于选区创建画布分支重算。`
        : null,
      breadcrumbs,
    }
  }

  // 检测在当前层级 activeField 下是否同一维值对应多条子行
  const keyCounts = new Map<string, number>()
  let hasDuplicateActiveKey = false
  for (const row of matchedRows) {
    const dimVal = row[activeField] ?? null
    const key = dimVal === null ? '__NULL__' : String(dimVal)
    const nextCount = (keyCounts.get(key) ?? 0) + 1
    keyCounts.set(key, nextCount)
    if (nextCount > 1) {
      hasDuplicateActiveKey = true
    }
  }

  const candidateMeasures =
    measureFields && measureFields.length > 0
      ? measureFields.filter((col) => Object.prototype.hasOwnProperty.call(columns, col))
      : Object.keys(columns).filter(
          (col) =>
            !drillHierarchy.includes(col) &&
            (isNumericDtype(columns[col]) || matchedRows.some((r) => typeof r[col] === 'number')),
        )

  // 情形 1：当前层级每组本身只有 1 行（无重复父键），原样保留精确原值，绝不改口径或截断精度
  if (!hasDuplicateActiveKey) {
    return {
      enabled: true,
      activeField,
      depth: safeDepth,
      maxDepth: drillHierarchy.length - 1,
      canDrillDown: safeDepth < drillHierarchy.length - 1,
      filteredRows: matchedRows,
      rowDrillKeys: matchedRows.map((row) => row[activeField] ?? null),
      rowDisplayLabels: null,
      aggregationMode: 'exact_rows',
      isPreviewTruncated,
      drillNotice: isPreviewTruncated
        ? `当前视图基于截断预览数据（已返回 ${String(rows.length)} / 共 ${String(totalRowCount ?? rows.length)} 行），仅反映预览子集而非全量统计。`
        : null,
      breadcrumbs,
    }
  }

  // 情形 2：存在多个子行对应同一 activeField，仅当非截断且全部目标度量均被证明属于可加口径（sum/count）时才执行精确求和（严禁 toFixed 舍入）
  const allMeasuresProvenAdditive =
    !isPreviewTruncated &&
    candidateMeasures.length > 0 &&
    additiveColumns !== undefined &&
    additiveColumns.size > 0 &&
    candidateMeasures.every((col) => additiveColumns.has(col))

  if (allMeasuresProvenAdditive) {
    const grouped = new Map<
      string,
      { dimVal: Scalar | null; sums: Record<string, number>; counts: Record<string, number> }
    >()
    for (const row of matchedRows) {
      const dimVal = row[activeField] ?? null
      const key = dimVal === null ? '__NULL__' : String(dimVal)
      let bucket = grouped.get(key)
      if (!bucket) {
        bucket = { dimVal, sums: {}, counts: {} }
        grouped.set(key, bucket)
      }
      for (const col of candidateMeasures) {
        const num = toFiniteNumber(row[col])
        if (num !== null) {
          bucket.sums[col] = (bucket.sums[col] ?? 0) + num
          bucket.counts[col] = (bucket.counts[col] ?? 0) + 1
        }
      }
    }
    const aggregatedRows = Array.from(grouped.values()).map((bucket) => {
      const out: Record<string, Scalar | null> = { [activeField]: bucket.dimVal }
      for (const crumb of effectivePath) {
        out[crumb.field] = crumb.value
      }
      for (const col of candidateMeasures) {
        out[col] = (bucket.counts[col] ?? 0) > 0 ? (bucket.sums[col] ?? 0) : null
      }
      return out
    })
    return {
      enabled: true,
      activeField,
      depth: safeDepth,
      maxDepth: drillHierarchy.length - 1,
      canDrillDown: safeDepth < drillHierarchy.length - 1,
      filteredRows: aggregatedRows,
      rowDrillKeys: aggregatedRows.map((row) => row[activeField] ?? null),
      rowDisplayLabels: null,
      aggregationMode: 'proven_additive_sum',
      isPreviewTruncated: false,
      drillNotice: `已按已证明可加口径（sum/count）对「${activeField}」汇总展示。`,
      breadcrumbs,
    }
  }

  // 情形 3：包含均值/比率/未知非可加度量或截断预览，严禁隐式求和！完整保留原始行，用组合层级标签区分展示，点击仍按 activeField 准确下钻
  const displayCols = drillHierarchy.slice(safeDepth)
  const rowDisplayLabels = matchedRows.map((row) =>
    displayCols
      .map((col) => {
        const val = row[col]
        return val === null || val === undefined || val === '' ? '—' : String(val)
      })
      .join(' / '),
  )
  const drillNotice = isPreviewTruncated
    ? `当前结果仅为截断预览（已返回 ${String(rows.length)} / 共 ${String(totalRowCount ?? rows.length)} 行），禁止对预览样本汇总冒充全量统计；已保留原始行展示，可基于选区创建画布分支后全量重算。`
    : '当前结果包含非可加口径（如均值、比率或未声明 sum/count 汇总口径）的指标列，已保留原始分组行展示（绝不隐式求和改口径）；可继续点击下钻或创建画布分支重算。'

  return {
    enabled: true,
    activeField,
    depth: safeDepth,
    maxDepth: drillHierarchy.length - 1,
    canDrillDown: safeDepth < drillHierarchy.length - 1,
    filteredRows: matchedRows,
    rowDrillKeys: matchedRows.map((row) => row[activeField] ?? null),
    rowDisplayLabels,
    aggregationMode: 'preserved_rows',
    isPreviewTruncated,
    drillNotice,
    breadcrumbs,
  }
}

/**
 * 从 ECharts brushSelected 或 brushEnd 事件中解析选中的去重维值列表。
 * 兼容 dataIndex（bar/line/scatter）与 coordRange（类别轴区间）两种结构。
 */
export function extractBrushedValuesFromEvent(
  params: unknown,
  orderedRawValues: ReadonlyArray<Scalar | null | undefined>,
): Scalar[] {
  if (!params || typeof params !== 'object') {
    return []
  }
  const rec = params as Record<string, unknown>
  const indices = new Set<number>()

  if (Array.isArray(rec.batch)) {
    for (const batchItem of rec.batch) {
      if (!batchItem || typeof batchItem !== 'object') continue
      const selectedList = (batchItem as Record<string, unknown>).selected
      if (!Array.isArray(selectedList)) continue
      for (const sel of selectedList) {
        if (!sel || typeof sel !== 'object') continue
        const dataIndex = (sel as Record<string, unknown>).dataIndex
        if (Array.isArray(dataIndex)) {
          for (const idx of dataIndex) {
            if (typeof idx === 'number' && Number.isInteger(idx) && idx >= 0 && idx < orderedRawValues.length) {
              indices.add(idx)
            }
          }
        }
      }
    }
  }

  if (indices.size === 0 && Array.isArray(rec.areas)) {
    for (const area of rec.areas) {
      if (!area || typeof area !== 'object') continue
      const coordRange = (area as Record<string, unknown>).coordRange
      if (!Array.isArray(coordRange) || coordRange.length < 2) continue
      const xRange = Array.isArray(coordRange[0]) ? coordRange[0] : coordRange
      if (typeof xRange[0] === 'number' && typeof xRange[1] === 'number') {
        const start = Math.max(0, Math.ceil(Math.min(xRange[0], xRange[1])))
        const end = Math.min(orderedRawValues.length - 1, Math.floor(Math.max(xRange[0], xRange[1])))
        for (let idx = start; idx <= end; idx += 1) {
          indices.add(idx)
        }
      }
    }
  }

  const seen = new Set<string>()
  const values: Scalar[] = []
  for (const idx of Array.from(indices).sort((a, b) => a - b)) {
    const raw = orderedRawValues[idx]
    if (raw === null || raw === undefined || raw === '') continue
    const key = `${typeof raw}:${String(raw)}`
    if (!seen.has(key)) {
      seen.add(key)
      values.push(raw)
    }
  }
  return values
}

/** 构造 ECharts 矩形框选工具配置（仅在非受保护模式下注入）。 */
export function buildChartBrushConfig(enableBrush: boolean): Record<string, unknown> {
  if (!enableBrush) {
    return {}
  }
  return {
    toolbox: {
      right: 8,
      top: 0,
      itemSize: 13,
      feature: {
        brush: {
          type: ['rect', 'clear'],
          title: {
            rect: '矩形框选多选',
            clear: '清除框选',
          },
        },
      },
    },
    brush: {
      toolbox: ['rect', 'clear'],
      xAxisIndex: 0,
      throttleType: 'debounce',
      throttleDelay: 120,
    },
  }
}
