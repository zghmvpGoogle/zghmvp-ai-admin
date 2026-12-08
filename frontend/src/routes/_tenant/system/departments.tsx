import { createFileRoute } from '@tanstack/react-router'

import { DepartmentsPage } from '@/features/org/components/DepartmentsPage'

function DepartmentsRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <DepartmentsPage sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_tenant/system/departments')({
  component: DepartmentsRoutePage,
})
