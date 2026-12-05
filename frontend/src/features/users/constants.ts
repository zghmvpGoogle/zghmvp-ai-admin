export const USER_PERMISSIONS = {
  read: 'user:employee:read',
  create: 'user:employee:create',
  edit: 'user:employee:edit',
  updateStatus: 'user:employee:update_status',
  export: 'user:employee:export',
} as const

export const USERS_DEFAULT_PAGE = 1
export const USERS_DEFAULT_PAGE_SIZE = 20
export const USERS_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const
