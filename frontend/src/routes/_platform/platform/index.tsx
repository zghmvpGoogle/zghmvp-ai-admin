import { createFileRoute, redirect } from '@tanstack/react-router'

import { DEFAULT_PLATFORM_ADMINS_PAGE, DEFAULT_PLATFORM_ADMINS_PAGE_SIZE } from '@/features/platform/constants'

export const Route = createFileRoute('/_platform/platform/')({
  beforeLoad: () => {
    redirect({
      to: '/platform/admins',
      search: {
        page: DEFAULT_PLATFORM_ADMINS_PAGE,
        page_size: DEFAULT_PLATFORM_ADMINS_PAGE_SIZE,
      },
      replace: true,
      throw: true,
    })
  },
})
