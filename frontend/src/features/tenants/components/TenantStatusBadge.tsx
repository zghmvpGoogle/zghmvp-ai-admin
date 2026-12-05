import { Chip } from '@heroui/react'

import type { TenantDisplayStatus } from '@/api/generated/model'
import { TENANT_STATUS_META } from '@/features/tenants/utils/tenant-status'

export interface TenantStatusBadgeProps {
  status: TenantDisplayStatus
}

export function TenantStatusBadge({ status }: TenantStatusBadgeProps) {
  const meta = TENANT_STATUS_META[status]

  return (
    <Chip
      color={meta.chipColor}
      size="sm"
      variant={meta.chipVariant}
      className="rounded-sm whitespace-nowrap"
      data-tenant-status={status}
    >
      <span aria-hidden="true" className={`size-1.5 shrink-0 rounded-full ${meta.dotClassName}`} />
      <Chip.Label className="whitespace-nowrap">{meta.label}</Chip.Label>
    </Chip>
  )
}
