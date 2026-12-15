import type { AnalysisProjectItem } from '@/api/generated/model'
import type { ProSelectOption } from '@/components/common/ProSelect'

export const SCOPE_ALL = '__all__'
export const SCOPE_STANDALONE = '__standalone__'

export interface ScopeQueryParams {
  project_id?: string | null
  standalone_only?: boolean
}

export function buildScopeQueryParams(scope: string): ScopeQueryParams {
  if (scope === SCOPE_ALL || !scope) {
    return {}
  }
  if (scope === SCOPE_STANDALONE) {
    return { standalone_only: true }
  }
  return { project_id: scope }
}

export function buildScopeFilterOptions(projects: readonly AnalysisProjectItem[]): ProSelectOption[] {
  return [
    { value: SCOPE_ALL, label: '全部范围' },
    { value: SCOPE_STANDALONE, label: '独立资产（不属项目）' },
    ...projects.map((project) => ({
      value: project.id,
      label: project.name,
      meta: project.status === 'archived' ? '已归档' : undefined,
    })),
  ]
}

export function buildProjectAssignmentOptions(projects: readonly AnalysisProjectItem[]): ProSelectOption[] {
  return [
    { value: SCOPE_STANDALONE, label: '独立资产（全局可见 / 本人维护）' },
    ...projects
      .filter((project) => project.status !== 'archived' && project.can_edit)
      .map((project) => ({
        value: project.id,
        label: project.name,
      })),
  ]
}

export function resolveScopeLabel(
  projectId: string | null | undefined,
  projectMap: ReadonlyMap<string, AnalysisProjectItem>,
): string {
  if (!projectId) {
    return '独立资产'
  }
  return projectMap.get(projectId)?.name ?? '项目资产'
}
