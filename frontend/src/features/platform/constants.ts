export const PLATFORM_ADMIN_PERMISSIONS = {
  read: 'platform:admin:read',
  resetPassword: 'platform:admin:reset_password',
  forceLogout: 'platform:admin:force_logout',
  updateStatus: 'platform:admin:update_status',
} as const

export const PLATFORM_ACCOUNT_PERMISSIONS = {
  read: 'platform:account:read',
  ban: 'platform:account:ban',
} as const

export const DEFAULT_PLATFORM_ADMINS_PAGE = 1
export const DEFAULT_PLATFORM_ADMINS_PAGE_SIZE = 20
export const MAX_PLATFORM_ADMINS_PAGE_SIZE = 100
export const PLATFORM_ADMINS_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

export const BRAND_THEMES = {
  light: 'brand-light',
  dark: 'brand-dark',
} as const

export type BrandTheme = (typeof BRAND_THEMES)[keyof typeof BRAND_THEMES]
