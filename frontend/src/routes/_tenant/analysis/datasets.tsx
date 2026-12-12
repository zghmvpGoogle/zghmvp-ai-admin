import { createFileRoute } from '@tanstack/react-router'
import { DatasetsPage } from '@/features/analysis/DatasetsPage'
export const Route = createFileRoute('/_tenant/analysis/datasets')({ component: DatasetsPage })
