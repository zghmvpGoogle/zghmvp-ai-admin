import { createFileRoute } from '@tanstack/react-router'
import { CanvasPage } from '@/features/canvas/CanvasPage'

export const Route = createFileRoute('/_tenant/analysis/canvas')({ component: CanvasPage })
