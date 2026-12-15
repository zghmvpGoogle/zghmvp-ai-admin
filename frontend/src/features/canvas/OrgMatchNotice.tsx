import { ShieldAlert } from 'lucide-react'
import { orgMatchOutputColumns } from './schema'

export function OrgMatchNotice({ config }: { config: unknown }) {
  const raw = config && typeof config === 'object' ? (config as Record<string, unknown>) : {}
  const mode = raw.mode === 'department' ? 'department' : 'employee_no'
  const includePrimaryDept = mode === 'employee_no' && raw.include_primary_department === true
  const columns = orgMatchOutputColumns(raw)

  return (
    <section
      aria-label="经办与部门匹配说明"
      className="grid gap-2 rounded-md border border-separator/80 bg-surface-secondary/50 p-2.5 text-xs leading-relaxed text-muted"
    >
      <p className="text-foreground">
        按需左关联组织资料（Q56）：默认保留左表全部业务原行，未匹配与无权行统一显示空值；工号按文本精确匹配并保留前导零，禁止按姓名猜测。
      </p>
      <div
        role="note"
        className={`flex items-start gap-1.5 rounded-sm border p-2 text-[11px] leading-relaxed ${
          includePrimaryDept
            ? 'border-warning/40 bg-warning-soft/40 text-warning-soft-foreground'
            : 'border-separator/70 bg-surface text-muted'
        }`}
      >
        <ShieldAlert size={13} className="mt-0.5 shrink-0" aria-hidden />
        <span>
          <strong className="font-semibold text-foreground">当前主部门（非历史归属）</strong>
          ：附带经办人当前主部门需另核部门读权，并独立分列输出，严禁覆盖左表原有历史经办部门列，员工调岗时绝不冒充历史归属。
        </span>
      </div>
      {columns.length > 0 && (
        <div className="grid gap-1">
          <span className="text-[11px] font-medium text-muted">预计新增输出列（维度）</span>
          <div className="flex flex-wrap gap-1">
            {columns.map((col) => (
              <span
                key={col.name}
                className="inline-flex items-center gap-1 rounded-sm border border-separator bg-surface px-1.5 py-0.5 text-[11px] text-foreground"
              >
                <span className="font-mono">{col.name}</span>
                {col.note && <span className="text-[10px] text-muted">{col.note}</span>}
              </span>
            ))}
          </div>
        </div>
      )}
    </section>
  )
}
