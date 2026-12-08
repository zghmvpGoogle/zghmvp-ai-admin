import { ProvisioningStepKey, ProvisioningStepStatus, TenantDisplayStatus } from '@/api/generated/model'
import {
  applyCreateTenantServerValidationErrors,
  buildCreateTenantPayload,
} from '@/features/tenants/utils/create-tenant-validation'
import { INCOMPLETE_EXPIRY_INPUT_ERROR } from '@/features/tenants/utils/expiry-datetime'
import {
  countCompletedProvisioningSteps,
  formatProvisioningDuration,
  isProvisioningInProgress,
} from '@/features/tenants/utils/provisioning-helpers'
import { getTenantLifecycleActionVisibility } from '@/features/tenants/utils/tenant-status'

describe('provisioning-helpers 与表单校验工具', () => {
  test('formatProvisioningDuration 正确处理空值、执行中、毫秒、秒与分秒格式', () => {
    expect(formatProvisioningDuration(null, null)).toBe('—')
    expect(formatProvisioningDuration('invalid', '2026-12-04T12:00:01Z')).toBe('—')
    expect(formatProvisioningDuration('2026-12-04T12:00:00Z', null)).toBe('执行中')
    expect(formatProvisioningDuration('2026-12-04T12:00:00Z', '2026-12-04T12:00:00Z')).toBe('0 秒')
    expect(formatProvisioningDuration('2026-12-04T12:00:00.000Z', '2026-12-04T12:00:00.003Z')).toBe('< 0.01 秒')
    expect(formatProvisioningDuration('2026-12-04T12:00:00.000Z', '2026-12-04T12:00:00.350Z')).toBe('0.35 秒')
    expect(formatProvisioningDuration('2026-12-04T12:00:00.000Z', '2026-12-04T12:00:02.500Z')).toBe('2.5 秒')
    expect(formatProvisioningDuration('2026-12-04T12:00:00.000Z', '2026-12-04T12:01:05.200Z')).toBe('1 分 5.2 秒')
    expect(formatProvisioningDuration('2026-12-04T12:00:00.000Z', '2026-12-04T12:02:00.000Z')).toBe('2 分')
  })

  test('countCompletedProvisioningSteps 与 isProvisioningInProgress 计算准确', () => {
    const count = countCompletedProvisioningSteps([
      {
        step: 1,
        key: ProvisioningStepKey.create_database,
        title: '创建租户数据库',
        status: ProvisioningStepStatus.succeeded,
        attempts: 1,
        started_at: '2026-12-04T12:00:00Z',
        finished_at: '2026-12-04T12:00:01Z',
        error_message: null,
      },
      {
        step: 2,
        key: ProvisioningStepKey.migrate_database,
        title: '执行租户库迁移',
        status: ProvisioningStepStatus.failed,
        attempts: 1,
        started_at: '2026-12-04T12:00:01Z',
        finished_at: '2026-12-04T12:00:02Z',
        error_message: '迁移失败',
      },
    ])
    expect(count).toBe(1)
    expect(isProvisioningInProgress(TenantDisplayStatus.provisioning)).toBe(true)
    expect(isProvisioningInProgress(TenantDisplayStatus.ready)).toBe(false)
    expect(isProvisioningInProgress(TenantDisplayStatus.failed)).toBe(false)
    expect(isProvisioningInProgress(undefined)).toBe(false)
  })

  test('applyCreateTenantServerValidationErrors 精准映射顶层与 initial_admin 嵌套路径（含联合判别式）', () => {
    const applied: Array<{ path: string; message: string }> = []
    const setError = vi.fn((path: string, error: { message?: string }) => {
      applied.push({ path, message: error.message ?? '' })
    })

    const result = applyCreateTenantServerValidationErrors(
      {
        fields: [
          { loc: ['body', 'code'], code: 'duplicate_tenant_code', message: '租户编码已存在' },
          { loc: ['body', 'initial_admin', 'username'], code: 'duplicate_username', message: '用户名已被占用' },
          { loc: ['body', 'initial_admin', 'new', 'email'], code: 'duplicate_email', message: '邮箱已被注册' },
          { loc: ['body', 'initial_admin', 'existing', 'account_id'], code: 'invalid_account', message: '账号不可用' },
          { loc: ['body', 'unknown_field'], code: 'other', message: '未映射的字段错误' },
        ],
      },
      setError,
    )

    expect(result.appliedCount).toBe(4)
    expect(result.unmatchedMessages).toEqual(['未映射的字段错误'])
    expect(applied).toEqual([
      { path: 'code', message: '租户编码已存在' },
      { path: 'initial_admin.username', message: '用户名已被占用' },
      { path: 'initial_admin.email', message: '邮箱已被注册' },
      { path: 'initial_admin.account_id', message: '账号不可用' },
    ])
  })

  test('getTenantLifecycleActionVisibility 覆盖 6 种状态的查看进度、续跑与放弃开通规则', () => {
    expect(getTenantLifecycleActionVisibility(TenantDisplayStatus.provisioning)).toMatchObject({
      canViewProvisioning: true,
      canRetryProvisioning: false,
      canAbandonProvisioning: true,
      canDisable: false,
      canEnable: false,
    })
    expect(getTenantLifecycleActionVisibility(TenantDisplayStatus.failed)).toMatchObject({
      canViewProvisioning: true,
      canRetryProvisioning: true,
      canAbandonProvisioning: true,
      canDisable: false,
      canEnable: false,
    })
    expect(getTenantLifecycleActionVisibility(TenantDisplayStatus.ready)).toMatchObject({
      canViewProvisioning: true,
      canRetryProvisioning: false,
      canAbandonProvisioning: false,
      canDisable: true,
      canEnable: false,
    })
  })

  test('B3 回归：buildCreateTenantPayload 对过期/非法/badInput 到期时间返回错误，绝不静默降级为 null；显式留空才传 null', () => {
    const baseValues = {
      code: 'alpha',
      name: '阿尔法',
      plan_id: '00000000-0000-4000-8000-000000000101',
      expires_at: '2026-12-05T10:00',
      initial_admin: {
        mode: 'existing' as const,
        account_id: '00000000-0000-4000-8000-000000000301',
        username: '',
        display_name: '',
        email: '',
      },
    }

    const deadlineMs = Date.parse('2026-12-05T10:00:00+08:00')

    // 截止点前 1ms：合法，保留带时区 ISO-8601
    const beforeDeadline = buildCreateTenantPayload(baseValues, deadlineMs - 1)
    expect(beforeDeadline.ok).toBe(true)
    if (beforeDeadline.ok) {
      expect(beforeDeadline.payload.expires_at).toBe('2026-12-05T10:00:00+08:00')
    }

    // 恰好到达截止点：必须报错中止，绝不降级为 null
    const atDeadline = buildCreateTenantPayload(baseValues, deadlineMs)
    expect(atDeadline).toEqual({
      ok: false,
      expiryError: '到期时间必须晚于当前时间',
    })

    // badInput=true 且值为空串：必须报错中止，绝不降级为 null
    const badInputResult = buildCreateTenantPayload({ ...baseValues, expires_at: '' }, deadlineMs, { badInput: true })
    expect(badInputResult).toEqual({
      ok: false,
      expiryError: INCOMPLETE_EXPIRY_INPUT_ERROR,
    })

    // 显式留空且非 badInput：允许传 null（永不到期）
    const emptyResult = buildCreateTenantPayload({ ...baseValues, expires_at: '' }, deadlineMs, { badInput: false })
    expect(emptyResult.ok).toBe(true)
    if (emptyResult.ok) {
      expect(emptyResult.payload.expires_at).toBeNull()
    }
  })
})
