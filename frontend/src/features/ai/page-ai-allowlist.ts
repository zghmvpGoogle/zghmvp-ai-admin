/**
 * 签定的页面级 AI 组件允许导入清单（安全网单一来源，只随签定契约变更，#121 / #126）。
 *
 * 与 frontend/eslint.config.js 的 no-restricted-imports 规则及架构测试共同构成双层机器守卫：
 * - 页面级 AI 组件（<AiFilter>、<AiSummary>、<AiFill>、<AiWritingAssist>）仅允许签定业务页面导入；
 * - 全局 AI 助手侧栏（AiAssistantSidebar / AiAssistantToggleButton）仅允许租户工作区布局挂载。
 */

export const PAGE_AI_COMPONENT_NAMES = ['AiFilter', 'AiSummary', 'AiFill', 'AiWritingAssist'] as const

export type PageAiComponentName = (typeof PAGE_AI_COMPONENT_NAMES)[number]

/** 唯一允许导入页面级 AI 组件的业务源码文件（相对 frontend/src/） */
export const PAGE_AI_ALLOWED_IMPORTERS: readonly string[] = [
  'features/users/components/UsersPage.tsx',
  'features/users/components/EmployeeDetailModal.tsx',
  'features/announcements/components/AnnouncementEditorPage.tsx',
  'features/assessments/components/AssessmentResultsPage.tsx',
  'features/assessments/components/AssessmentResultDrillDownModal.tsx',
] as const

export const GLOBAL_AI_SIDEBAR_COMPONENT_NAMES = ['AiAssistantSidebar', 'AiAssistantToggleButton'] as const

/** 唯一允许挂载全局 AI 助手侧栏的布局文件（相对 frontend/src/） */
export const GLOBAL_AI_SIDEBAR_ALLOWED_IMPORTERS: readonly string[] = [
  'features/session/components/TenantLayout.tsx',
] as const

/** 签定禁止渲染任何页面 AI 组件的路由列表（用于前端渲染安全网测试） */
export const SIGNED_FORBIDDEN_PAGE_AI_ROUTES = {
  platform: [
    '/platform/admins',
    '/platform/plans',
    '/platform/tenants',
    '/platform/ai-providers',
    '/platform/announcements/new',
  ],
  public: ['/login', '/change-password', '/select-tenant'],
  tenantForbidden: ['/profile', '/system/settings', '/system/dictionaries', '/system/audit', '/system/roles'],
} as const
