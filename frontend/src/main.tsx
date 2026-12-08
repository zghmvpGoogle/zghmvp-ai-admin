import '@/lib/csp-init'
import { RouterProvider } from '@tanstack/react-router'
import { StrictMode } from 'react'
import { I18nProvider } from 'react-aria-components'
import { createRoot } from 'react-dom/client'

import { router } from '@/app/router'
import { initFrontendMonitoring } from '@/lib/monitoring'
import '@/styles/index.css'

void initFrontendMonitoring().catch((error: unknown) => {
  // 监控 SDK 加载失败不阻断业务界面，但必须在控制台留痕，便于排查异常上报缺失
  console.error('前端异常监控初始化失败', error)
})

const rootElement = document.getElementById('root')
if (!rootElement) throw new Error('缺少 #root 挂载节点')

createRoot(rootElement).render(
  <StrictMode>
    <I18nProvider locale="zh-CN">
      <RouterProvider router={router} />
    </I18nProvider>
  </StrictMode>,
)
