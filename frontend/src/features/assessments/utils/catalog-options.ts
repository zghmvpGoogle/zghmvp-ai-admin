import type { DataSourceItem, DepartmentTreeNode } from '@/api/generated/model'
import type { ProSelectOption } from '@/components/common/ProSelect'
import { flattenDepartmentTree } from '@/features/org/utils/department-tree'

export interface PrimaryDepartmentFallback {
  department_id: string
  name: string
}

export interface DepartmentCatalog {
  options: readonly ProSelectOption[]
  nameById: ReadonlyMap<string, string>
  pathById: ReadonlyMap<string, string>
}

export function buildDepartmentCatalog(
  root: DepartmentTreeNode | null | undefined,
  fallbackPrimary?: PrimaryDepartmentFallback | null,
): DepartmentCatalog {
  const options: ProSelectOption[] = []
  const nameById = new Map<string, string>()
  const pathById = new Map<string, string>()

  if (root) {
    for (const entry of flattenDepartmentTree(root)) {
      const id = entry.node.department_id
      const pathText = entry.pathNames.join(' / ')
      const prefix = entry.depth > 0 ? `${'　'.repeat(entry.depth)}└ ` : ''
      nameById.set(id, entry.node.name)
      pathById.set(id, pathText)
      options.push({
        value: id,
        label: `${prefix}${entry.node.name}`,
        meta: entry.depth > 0 ? pathText : undefined,
      })
    }
  } else if (fallbackPrimary) {
    nameById.set(fallbackPrimary.department_id, fallbackPrimary.name)
    pathById.set(fallbackPrimary.department_id, fallbackPrimary.name)
    options.push({
      value: fallbackPrimary.department_id,
      label: fallbackPrimary.name,
    })
  }

  return { options, nameById, pathById }
}

export interface DataSourceCatalog {
  options: readonly ProSelectOption[]
  itemById: ReadonlyMap<string, DataSourceItem>
}

export function buildDataSourceCatalog(items: readonly DataSourceItem[]): DataSourceCatalog {
  const options: ProSelectOption[] = [{ value: '', label: '不指定默认数据源' }]
  const itemById = new Map<string, DataSourceItem>()

  for (const item of items) {
    itemById.set(item.id, item)
    options.push({
      value: item.id,
      label: item.name,
      meta: item.code,
      description: `${item.database_name}.${item.schema_name}`,
    })
  }

  return { options, itemById }
}
