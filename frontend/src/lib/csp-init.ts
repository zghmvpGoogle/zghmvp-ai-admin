import { z } from 'zod'

// 生产环境启用严格 CSP（script-src 'self'，不含 'unsafe-eval'）：
// 关闭 Zod v4 的 JIT（new Function）探测，避免浏览器在首屏与页面加载时触发 securitypolicyviolation。
z.config({ jitless: true })
