import { RouterProvider } from '@tanstack/react-router'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'

import { router } from '@/app/router'
import '@/styles/index.css'

const rootElement = document.getElementById('root')
if (!rootElement) throw new Error('缺少 #root 挂载节点')

createRoot(rootElement).render(
  <StrictMode>
    <RouterProvider router={router} />
  </StrictMode>,
)
