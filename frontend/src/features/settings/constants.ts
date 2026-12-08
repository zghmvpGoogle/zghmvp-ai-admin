import { ConfigEffect, ConfigUnit, StricterDirection } from '@/api/generated/model'
import type { ProChipColor } from '@/components/common/ProChip'

export const SETTINGS_PERMISSIONS = {
  platformRead: 'platform:setting:read',
  platformUpdate: 'platform:setting:update',
  tenantRead: 'setting:config:read',
  tenantUpdate: 'setting:config:update',
} as const

export const CONFIG_UNIT_LABELS: Readonly<Record<ConfigUnit, string>> = {
  [ConfigUnit.seconds]: '秒',
  [ConfigUnit.minutes]: '分钟',
  [ConfigUnit.hours]: '小时',
  [ConfigUnit.days]: '天',
  [ConfigUnit.rows]: '行',
  [ConfigUnit.times]: '次',
  [ConfigUnit.chars]: '字符',
  [ConfigUnit.entries]: '条',
  [ConfigUnit.mb]: 'MB',
  [ConfigUnit.percent]: '%',
}

export const CONFIG_EFFECT_META: Readonly<
  Record<ConfigEffect, { label: string; tone: ProChipColor; showBadge: boolean }>
> = {
  [ConfigEffect.immediate]: {
    label: '立即生效',
    tone: 'default',
    showBadge: false,
  },
  [ConfigEffect.next_pool]: {
    label: '新建租户连接池时生效',
    tone: 'warning',
    showBadge: true,
  },
  [ConfigEffect.worker_restart]: {
    label: '任务进程重启后生效',
    tone: 'warning',
    showBadge: true,
  },
}

export const STRICTER_DIRECTION_LABELS: Readonly<Record<StricterDirection, string>> = {
  [StricterDirection.lower]: '仅可调小',
  [StricterDirection.higher]: '仅可调大 / 开启',
  [StricterDirection.none]: '可自由覆盖',
  [StricterDirection.subset]: '仅可取子集',
}

export const SETTINGS_FIELD_ERROR_CODE_MESSAGES: Readonly<Record<string, string>> = {
  config_unknown: '该配置项未登记，无法修改',
  config_not_overridable: '该配置项仅支持平台级配置，不允许租户覆盖',
  config_type_mismatch: '配置值类型不符合要求',
  config_out_of_range: '配置值超出允许范围',
  config_pattern_mismatch: '配置值格式不符合要求',
  config_not_stricter: '仅可调严：不能比平台当前值更宽松',
  config_cross_rule: '关联参数之间不满足跨项约束',
  config_duplicate_key: '同一批保存中存在重复配置项',
}
