export const GROUP_PERMISSIONS = {
  read: 'group:group:read',
  create: 'group:group:create',
  update: 'group:group:update',
  delete: 'group:group:delete',
  assignmentUpdate: 'role:assignment:update',
} as const

export const GROUPS_DEFAULT_PAGE = 1
export const GROUPS_DEFAULT_PAGE_SIZE = 20
export const GROUPS_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const
