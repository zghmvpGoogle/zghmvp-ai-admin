import {
  INCOMPLETE_EXPIRY_INPUT_ERROR,
  formatIsoToShanghaiDateTimeLocal,
  validateTenantExpiryInput,
} from '@/features/tenants/utils/expiry-datetime'

describe('expiry-datetime 北京时间转换与校验', () => {
  test('UTC ISO 字符串转换为北京时间 datetime-local 格式', () => {
    expect(formatIsoToShanghaiDateTimeLocal('2027-12-04T12:00:00Z')).toBe('2027-12-04T20:00')
    expect(formatIsoToShanghaiDateTimeLocal('2027-12-04T20:00:00+08:00')).toBe('2027-12-04T20:00')
    expect(formatIsoToShanghaiDateTimeLocal(null)).toBe('')
    expect(formatIsoToShanghaiDateTimeLocal(undefined)).toBe('')
    expect(formatIsoToShanghaiDateTimeLocal('invalid-date')).toBe('')
  })

  test('空输入合法并输出 null（不到期），但 badInput=true 时绝不当作 null', () => {
    const fixedNow = Date.parse('2026-12-05T00:00:00Z')
    expect(validateTenantExpiryInput('', fixedNow)).toEqual({
      ok: true,
      iso: null,
    })
    expect(validateTenantExpiryInput('   ', fixedNow)).toEqual({
      ok: true,
      iso: null,
    })
    expect(validateTenantExpiryInput('', fixedNow, { badInput: true })).toEqual({
      ok: false,
      error: INCOMPLETE_EXPIRY_INPUT_ERROR,
    })
  })

  test('严格校验未来时间并输出带 +08:00 时区的 ISO-8601 字符串', () => {
    const fixedNow = Date.parse('2026-12-05T04:00:00Z') // 北京时间 2026-12-05 12:00:00

    expect(validateTenantExpiryInput('2026-12-05T12:00', fixedNow)).toEqual({
      ok: false,
      error: '到期时间必须晚于当前时间',
    })

    expect(validateTenantExpiryInput('2026-12-05T11:59', fixedNow)).toEqual({
      ok: false,
      error: '到期时间必须晚于当前时间',
    })

    expect(validateTenantExpiryInput('2026-12-05T12:01', fixedNow)).toEqual({
      ok: true,
      iso: '2026-12-05T12:01:00+08:00',
    })
  })

  test('拒绝格式非法或跨月溢出的日期', () => {
    const fixedNow = Date.parse('2026-12-05T04:00:00Z')

    expect(validateTenantExpiryInput('2027-02-30T10:00', fixedNow)).toEqual({
      ok: false,
      error: '请输入合法的日期时间',
    })
    expect(validateTenantExpiryInput('not-a-date', fixedNow)).toEqual({
      ok: false,
      error: '请输入合法的日期时间',
    })
  })
})
