import { createFileRoute } from '@tanstack/react-router'

import { DictionariesPage, validateDictionariesSearchParams } from '@/features/dictionaries'

function DictionariesRoutePage() {
  const search = Route.useSearch()
  const navigate = Route.useNavigate()
  const { sessionManager } = Route.useRouteContext()

  return (
    <DictionariesPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/dictionaries')({
  validateSearch: validateDictionariesSearchParams,
  component: DictionariesRoutePage,
})
