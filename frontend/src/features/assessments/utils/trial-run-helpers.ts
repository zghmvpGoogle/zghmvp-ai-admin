import {
  InputColumnType,
  type FormulaDefinition,
  type InputBindingSpec,
  type TrialRunExpectation,
  type TrialRunFormulaRequest,
  type TrialRunFormulaRequestSampleRowsItem,
} from '@/api/generated/model'
import { EMPTY_DISPLAY, formatNumber } from '@/lib/format'

export interface TrialEditableRow {
  id: string
  inputs: Record<string, string>
  expectedTotalScore: string
  expectedMetrics: Record<string, string>
}

export interface TrialSampleTemplate {
  rows: TrialEditableRow[]
  tsvText: string
  jsonText: string
}

export type TrialParseResult =
  | {
      ok: true
      rows: TrialEditableRow[]
      detectedFormat: 'json' | 'tsv' | 'csv'
    }
  | {
      ok: false
      errors: string[]
    }

export type TrialSerializeResult =
  | {
      ok: true
      request: TrialRunFormulaRequest
    }
  | {
      ok: false
      errors: string[]
    }

let rowCounter = 0

export function createTrialRowId(prefix = 'trial-row'): string {
  rowCounter += 1
  return `${prefix}-${String(rowCounter)}`
}

export function getFormulaKeyColumn(formula: FormulaDefinition): string {
  return formula.validation?.key_column?.trim() || 'employee_no'
}

export function createEmptyTrialRow(formula: FormulaDefinition): TrialEditableRow {
  const inputs: Record<string, string> = {}
  for (const spec of formula.inputs) {
    inputs[spec.column_name] = ''
  }
  const expectedMetrics: Record<string, string> = {}
  for (const metric of formula.metrics) {
    expectedMetrics[metric.code] = ''
  }
  return {
    id: createTrialRowId(),
    inputs,
    expectedTotalScore: '',
    expectedMetrics,
  }
}

function defaultSampleInputValue(spec: InputBindingSpec, rowIndex: number): string {
  const lowerName = spec.column_name.toLowerCase()
  if (lowerName === 'employee_no' || lowerName.includes('emp_no') || lowerName.includes('employee')) {
    return `E${String(rowIndex + 1).padStart(3, '0')}`
  }
  if (lowerName === 'department_code' || lowerName.includes('dept')) {
    return rowIndex === 0 ? 'SALES_EAST' : 'SALES_SOUTH'
  }
  if (spec.data_type === InputColumnType.string) {
    return rowIndex === 0 ? 'SAMPLE_A' : 'SAMPLE_B'
  }
  if (spec.data_type === InputColumnType.int) {
    return rowIndex === 0 ? '100' : '80'
  }
  if (lowerName.includes('target')) {
    return '100000'
  }
  if (lowerName.includes('actual') || lowerName.includes('sales')) {
    return rowIndex === 0 ? '110000' : '85000'
  }
  return rowIndex === 0 ? '100' : '80'
}

export function buildTrialSampleTemplate(formula: FormulaDefinition): TrialSampleTemplate {
  const rows: TrialEditableRow[] = [0, 1].map((rowIndex) => {
    const inputs: Record<string, string> = {}
    for (const spec of formula.inputs) {
      inputs[spec.column_name] = defaultSampleInputValue(spec, rowIndex)
    }
    const expectedMetrics: Record<string, string> = {}
    for (const metric of formula.metrics) {
      expectedMetrics[metric.code] = rowIndex === 0 ? '100' : '80'
    }
    return {
      id: createTrialRowId('sample'),
      inputs,
      expectedTotalScore: rowIndex === 0 ? '100' : '80',
      expectedMetrics,
    }
  })

  const inputCols = formula.inputs.map((spec) => spec.column_name)
  const metricExpectedCols = formula.metrics.map((metric) => `expected_${metric.code}`)
  const headers = [...inputCols, 'expected_total_score', ...metricExpectedCols]

  const tsvLines = [
    headers.join('\t'),
    ...rows.map((row) =>
      [
        ...inputCols.map((col) => row.inputs[col] ?? ''),
        row.expectedTotalScore,
        ...formula.metrics.map((metric) => row.expectedMetrics[metric.code] ?? ''),
      ].join('\t'),
    ),
  ]

  const sampleRowsPayload: TrialRunFormulaRequestSampleRowsItem[] = rows.map((row) => {
    const obj: TrialRunFormulaRequestSampleRowsItem = {}
    for (const spec of formula.inputs) {
      const raw = row.inputs[spec.column_name] ?? ''
      if (spec.data_type === InputColumnType.float) {
        obj[spec.column_name] = Number(raw)
      } else if (spec.data_type === InputColumnType.int) {
        obj[spec.column_name] = Number.parseInt(raw, 10)
      } else {
        obj[spec.column_name] = raw
      }
    }
    return obj
  })

  const keyCol = getFormulaKeyColumn(formula)
  const expectationsPayload: TrialRunExpectation[] = rows.map((row) => ({
    employee_no: row.inputs[keyCol] ?? '',
    expected_total_score: Number(row.expectedTotalScore),
    expected_metrics: formula.metrics.map((metric) => ({
      metric_code: metric.code,
      expected_final_score: Number(row.expectedMetrics[metric.code]),
    })),
  }))

  return {
    rows,
    tsvText: tsvLines.join('\n'),
    jsonText: JSON.stringify(
      {
        sample_rows: sampleRowsPayload,
        expectations: expectationsPayload,
      },
      null,
      2,
    ),
  }
}

function parseCsvLine(line: string, delimiter: ',' | '\t'): string[] {
  if (delimiter === '\t') {
    return line.split('\t').map((cell) => cell.trim())
  }
  const cells: string[] = []
  let current = ''
  let inQuotes = false
  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i]
    if (ch === '"') {
      if (inQuotes && line[i + 1] === '"') {
        current += '"'
        i += 1
      } else {
        inQuotes = !inQuotes
      }
    } else if (ch === delimiter && !inQuotes) {
      cells.push(current.trim())
      current = ''
    } else {
      current += ch ?? ''
    }
  }
  cells.push(current.trim())
  return cells
}

function normalizeHeaderKey(raw: string): string {
  return raw.replace(/^\uFEFF/, '').trim()
}

function toStringValue(value: unknown): string {
  if (value === null || value === undefined) {
    return ''
  }
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
    return String(value)
  }
  return ''
}

function parseJsonPayload(rawText: string, formula: FormulaDefinition): TrialParseResult {
  let parsed: unknown
  try {
    parsed = JSON.parse(rawText)
  } catch {
    return {
      ok: false,
      errors: ['JSON 格式解析失败，请核对括号、逗号与双引号是否完整。'],
    }
  }

  const keyCol = getFormulaKeyColumn(formula)

  // 结构 1：{ sample_rows: [...], expectations: [...] }
  if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
    const obj = parsed as Record<string, unknown>
    if (!Array.isArray(obj.sample_rows) || obj.sample_rows.length === 0) {
      return {
        ok: false,
        errors: ['JSON 对象必须包含非空的 sample_rows 数组。'],
      }
    }

    const expByEmp = new Map<string, { expectedTotalScore: string; expectedMetrics: Record<string, string> }>()
    if (Array.isArray(obj.expectations)) {
      for (const expItem of obj.expectations) {
        if (!expItem || typeof expItem !== 'object') {
          continue
        }
        const expRecord = expItem as Record<string, unknown>
        const empNo = toStringValue(expRecord.employee_no).trim()
        if (!empNo) {
          continue
        }
        const expectedMetrics: Record<string, string> = {}
        if (Array.isArray(expRecord.expected_metrics)) {
          for (const em of expRecord.expected_metrics) {
            if (!em || typeof em !== 'object') {
              continue
            }
            const emRecord = em as Record<string, unknown>
            const code = toStringValue(emRecord.metric_code).trim()
            if (code) {
              expectedMetrics[code] = toStringValue(emRecord.expected_final_score)
            }
          }
        }
        expByEmp.set(empNo, {
          expectedTotalScore: toStringValue(expRecord.expected_total_score),
          expectedMetrics,
        })
      }
    }

    const rows: TrialEditableRow[] = []
    const errors: string[] = []
    const requiredCols = formula.inputs.filter((spec) => spec.required !== false).map((spec) => spec.column_name)

    obj.sample_rows.forEach((rawRow, idx) => {
      if (!rawRow || typeof rawRow !== 'object' || Array.isArray(rawRow)) {
        errors.push(`第 ${String(idx + 1)} 条 sample_rows 必须是对象。`)
        return
      }
      const record = rawRow as Record<string, unknown>
      const missing = requiredCols.filter((col) => !(col in record))
      if (missing.length > 0) {
        errors.push(`第 ${String(idx + 1)} 条样本缺少必填输入列：${missing.join('、')}`)
      }
      const inputs: Record<string, string> = {}
      for (const spec of formula.inputs) {
        inputs[spec.column_name] = toStringValue(record[spec.column_name])
      }
      const empNo = (inputs[keyCol] ?? '').trim()
      const matchedExp = empNo ? expByEmp.get(empNo) : undefined
      const expectedMetrics: Record<string, string> = {}
      for (const metric of formula.metrics) {
        expectedMetrics[metric.code] = matchedExp?.expectedMetrics[metric.code] ?? ''
      }
      rows.push({
        id: createTrialRowId('json'),
        inputs,
        expectedTotalScore: matchedExp?.expectedTotalScore ?? '',
        expectedMetrics,
      })
    })

    if (errors.length > 0) {
      return { ok: false, errors }
    }
    return { ok: true, rows, detectedFormat: 'json' }
  }

  // 结构 2：扁平对象数组（每行同时包含输入列与 expected_total_score / expected_<metric>）
  if (Array.isArray(parsed) && parsed.length > 0) {
    const rows: TrialEditableRow[] = []
    const errors: string[] = []
    const requiredCols = formula.inputs.filter((spec) => spec.required !== false).map((spec) => spec.column_name)

    parsed.forEach((rawRow, idx) => {
      if (!rawRow || typeof rawRow !== 'object' || Array.isArray(rawRow)) {
        errors.push(`第 ${String(idx + 1)} 条样本记录必须是对象。`)
        return
      }
      const record = rawRow as Record<string, unknown>
      const missing = requiredCols.filter((col) => !(col in record))
      if (missing.length > 0) {
        errors.push(`第 ${String(idx + 1)} 条样本缺少必填输入列：${missing.join('、')}`)
      }
      const inputs: Record<string, string> = {}
      for (const spec of formula.inputs) {
        inputs[spec.column_name] = toStringValue(record[spec.column_name])
      }
      const expectedMetrics: Record<string, string> = {}
      for (const metric of formula.metrics) {
        expectedMetrics[metric.code] = toStringValue(
          record[`expected_${metric.code}`] ?? record[`${metric.code}_expected`],
        )
      }
      rows.push({
        id: createTrialRowId('json'),
        inputs,
        expectedTotalScore: toStringValue(record.expected_total_score),
        expectedMetrics,
      })
    })

    if (errors.length > 0) {
      return { ok: false, errors }
    }
    return { ok: true, rows, detectedFormat: 'json' }
  }

  return {
    ok: false,
    errors: ['JSON 内容须为包含 sample_rows 与 expectations 的对象，或非空样本记录数组。'],
  }
}

export function parsePastedTrialData(rawText: string, formula: FormulaDefinition): TrialParseResult {
  const trimmed = rawText.trim()
  if (!trimmed) {
    return {
      ok: false,
      errors: ['请先粘贴 JSON、CSV 或从表格复制的制表符（TSV）样本数据。'],
    }
  }

  if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
    return parseJsonPayload(trimmed, formula)
  }

  const lines = trimmed
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0)

  if (lines.length < 2) {
    return {
      ok: false,
      errors: ['表格粘贴数据至少需要包含 1 行表头和 1 行样本数据。'],
    }
  }

  const headerLine = lines[0] ?? ''
  const delimiter: '\t' | ',' = headerLine.includes('\t') ? '\t' : ','
  const headers = parseCsvLine(headerLine, delimiter).map(normalizeHeaderKey)

  const inputAliasMap = new Map<string, string>()
  for (const spec of formula.inputs) {
    inputAliasMap.set(spec.column_name.toLowerCase(), spec.column_name)
    inputAliasMap.set(spec.label.trim().toLowerCase(), spec.column_name)
  }

  const metricAliasMap = new Map<string, string>()
  for (const metric of formula.metrics) {
    metricAliasMap.set(`expected_${metric.code}`.toLowerCase(), metric.code)
    metricAliasMap.set(`${metric.code}_expected`.toLowerCase(), metric.code)
    metricAliasMap.set(`期望_${metric.code}`.toLowerCase(), metric.code)
    metricAliasMap.set(`期望_${metric.name}`.toLowerCase(), metric.code)
    metricAliasMap.set(`期望分_${metric.name}`.toLowerCase(), metric.code)
    metricAliasMap.set(`${metric.name}期望分`.toLowerCase(), metric.code)
  }

  const totalScoreAliases = new Set(['expected_total_score', '期望总分', '标准总分', '预期总分'])

  type ColumnMapping =
    | { kind: 'input'; columnName: string }
    | { kind: 'expected_total' }
    | { kind: 'expected_metric'; metricCode: string }
    | { kind: 'unknown' }

  const mappedColumns: ColumnMapping[] = headers.map((header) => {
    const lowered = header.toLowerCase()
    const inputCol = inputAliasMap.get(lowered)
    if (inputCol) {
      return { kind: 'input', columnName: inputCol }
    }
    if (totalScoreAliases.has(lowered)) {
      return { kind: 'expected_total' }
    }
    const metricCode = metricAliasMap.get(lowered)
    if (metricCode) {
      return { kind: 'expected_metric', metricCode }
    }
    return { kind: 'unknown' }
  })

  const presentInputCols = new Set(
    mappedColumns
      .filter((col): col is { kind: 'input'; columnName: string } => col.kind === 'input')
      .map((c) => c.columnName),
  )
  const requiredCols = formula.inputs.filter((spec) => spec.required !== false).map((spec) => spec.column_name)
  const missingRequired = requiredCols.filter((col) => !presentInputCols.has(col))
  if (missingRequired.length > 0) {
    return {
      ok: false,
      errors: [`表头缺少公式必填输入列：${missingRequired.join('、')}。请核对表头名称后重新粘贴。`],
    }
  }

  const rows: TrialEditableRow[] = []
  for (let i = 1; i < lines.length; i += 1) {
    const cells = parseCsvLine(lines[i] ?? '', delimiter)
    const inputs: Record<string, string> = {}
    for (const spec of formula.inputs) {
      inputs[spec.column_name] = ''
    }
    const expectedMetrics: Record<string, string> = {}
    for (const metric of formula.metrics) {
      expectedMetrics[metric.code] = ''
    }
    let expectedTotalScore = ''

    mappedColumns.forEach((mapping, colIdx) => {
      const cellValue = (cells[colIdx] ?? '').trim()
      if (mapping.kind === 'input') {
        inputs[mapping.columnName] = cellValue
      } else if (mapping.kind === 'expected_total') {
        expectedTotalScore = cellValue
      } else if (mapping.kind === 'expected_metric') {
        expectedMetrics[mapping.metricCode] = cellValue
      }
    })

    rows.push({
      id: createTrialRowId(delimiter === '\t' ? 'tsv' : 'csv'),
      inputs,
      expectedTotalScore,
      expectedMetrics,
    })
  }

  if (rows.length > 200) {
    return {
      ok: false,
      errors: ['单次标准答案试算最多支持 200 条样本员工记录，请精简样本数量后重试。'],
    }
  }

  return {
    ok: true,
    rows,
    detectedFormat: delimiter === '\t' ? 'tsv' : 'csv',
  }
}

export function serializeTrialRowsToRequest(
  rows: readonly TrialEditableRow[],
  formula: FormulaDefinition,
  expectedRowVersion: number,
): TrialSerializeResult {
  if (rows.length === 0) {
    return {
      ok: false,
      errors: ['请至少录入或粘贴 1 条样本员工数据与标准答案预期得分。'],
    }
  }

  if (rows.length > 200) {
    return {
      ok: false,
      errors: ['单次试算最多支持 200 条样本记录。'],
    }
  }

  const keyCol = getFormulaKeyColumn(formula)
  const errors: string[] = []
  const sampleRows: TrialRunFormulaRequestSampleRowsItem[] = []
  const expectations: TrialRunExpectation[] = []
  const seenEmpNos = new Set<string>()

  rows.forEach((row, idx) => {
    const rowLabel = `第 ${String(idx + 1)} 行`
    const empNo = (row.inputs[keyCol] ?? '').trim()
    if (!empNo) {
      errors.push(`${rowLabel}：员工工号列（${keyCol}）不能为空。`)
    } else if (seenEmpNos.has(empNo)) {
      errors.push(`${rowLabel}：员工工号「${empNo}」重复出现，请保持每条样本工号唯一。`)
    } else {
      seenEmpNos.add(empNo)
    }

    const sampleRow: TrialRunFormulaRequestSampleRowsItem = {}
    for (const spec of formula.inputs) {
      const rawValue = (row.inputs[spec.column_name] ?? '').trim()
      if (!rawValue) {
        if (spec.allow_null === true && spec.column_name !== keyCol) {
          sampleRow[spec.column_name] = null
          continue
        }
        if (spec.required !== false || spec.column_name === keyCol) {
          errors.push(`${rowLabel}：必填输入列「${spec.label}（${spec.column_name}）」不能为空。`)
        }
        continue
      }

      if (spec.data_type === InputColumnType.float) {
        const parsedNum = Number(rawValue)
        if (!Number.isFinite(parsedNum)) {
          errors.push(`${rowLabel}：输入列「${spec.label}」须为有效数值（当前值：${rawValue}）。`)
        } else {
          sampleRow[spec.column_name] = parsedNum
        }
      } else if (spec.data_type === InputColumnType.int) {
        if (!/^-?\d+$/.test(rawValue)) {
          errors.push(`${rowLabel}：输入列「${spec.label}」须为整数（当前值：${rawValue}）。`)
        } else {
          sampleRow[spec.column_name] = Number.parseInt(rawValue, 10)
        }
      } else {
        sampleRow[spec.column_name] = rawValue
      }
    }

    let expectedTotalScore: number | null = null
    const rawTotal = row.expectedTotalScore.trim()
    if (rawTotal !== '') {
      const parsedTotal = Number(rawTotal)
      if (!Number.isFinite(parsedTotal)) {
        errors.push(`${rowLabel}：期望总分须为有效数值（当前值：${rawTotal}）。`)
      } else {
        expectedTotalScore = parsedTotal
      }
    }

    const expectedMetrics: { metric_code: string; expected_final_score: number }[] = []
    for (const metric of formula.metrics) {
      const rawMetricVal = (row.expectedMetrics[metric.code] ?? '').trim()
      if (rawMetricVal === '') {
        continue
      }
      const parsedMetricVal = Number(rawMetricVal)
      if (!Number.isFinite(parsedMetricVal)) {
        errors.push(`${rowLabel}：指标「${metric.name}」的期望得分须为有效数值（当前值：${rawMetricVal}）。`)
      } else {
        expectedMetrics.push({
          metric_code: metric.code,
          expected_final_score: parsedMetricVal,
        })
      }
    }

    if (expectedTotalScore === null && expectedMetrics.length === 0) {
      errors.push(`${rowLabel}（${empNo || '未填工号'}）：请至少填写期望总分或任一指标的期望得分。`)
    }

    sampleRows.push(sampleRow)
    expectations.push({
      employee_no: empNo,
      expected_total_score: expectedTotalScore,
      expected_metrics: expectedMetrics,
    })
  })

  if (errors.length > 0) {
    return { ok: false, errors }
  }

  return {
    ok: true,
    request: {
      expected_row_version: expectedRowVersion,
      sample_rows: sampleRows,
      expectations,
    },
  }
}

export function formatTrialDelta(delta: number | null | undefined): string {
  if (delta === null || delta === undefined || Number.isNaN(delta)) {
    return EMPTY_DISPLAY
  }
  const formatted = formatNumber(delta, { maximumFractionDigits: 4 })
  if (delta > 0) {
    return `+${formatted}`
  }
  return formatted
}
