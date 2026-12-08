import { FieldPolicyLevel } from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { EMPTY_DISPLAY } from '@/lib/format'

export interface EmployeePhoneValueProps {
  phone: string | null
  phoneLevel: FieldPolicyLevel
}

/**
 * 严格按每行自身的 phone_level 渲染手机号（plain 原样明文 / mask 脱敏值 + 4px“已脱敏”Chip / hide “—”）。
 * 严禁将同一页不同行的可见级别抹平为同一种显示。
 */
export function EmployeePhoneValue({ phone, phoneLevel }: EmployeePhoneValueProps) {
  if (phoneLevel === FieldPolicyLevel.hide) {
    return (
      <span className="text-muted" data-phone-level="hide">
        {EMPTY_DISPLAY}
      </span>
    )
  }

  if (phoneLevel === FieldPolicyLevel.mask) {
    if (!phone) {
      return (
        <span className="text-muted" data-phone-level="mask">
          {EMPTY_DISPLAY}
        </span>
      )
    }
    return (
      <span className="inline-flex flex-wrap items-center gap-1.5" data-phone-level="mask">
        <span className="font-mono text-foreground tabular-nums">{phone}</span>
        <ProChip tone="warning">已脱敏</ProChip>
      </span>
    )
  }

  return (
    <span className="font-mono text-foreground tabular-nums" data-phone-level="plain">
      {phone || EMPTY_DISPLAY}
    </span>
  )
}
