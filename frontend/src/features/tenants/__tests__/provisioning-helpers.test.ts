import { ProvisioningStepKey, ProvisioningStepStatus, TenantDisplayStatus } from '@/api/generated/model'
import {
  applyCreateTenantServerValidationErrors,
  countCompletedProvisioningSteps,
  formatProvisioningDuration,
  getTenantLifecycleActionVisibility,
  isProvisioningInProgress,
} from '@/features/tenants'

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
})
