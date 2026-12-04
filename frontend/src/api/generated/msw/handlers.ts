// 由 scripts/gen-msw.ts 从 backend/openapi.json 的契约样例生成，禁止手改
import { http, HttpResponse } from 'msw'

export const responseExamples = {
  "getHealth": {
    "200": {
      "status": "ok"
    }
  }
} as const

export const handlers = [
  http.get("*/api/v1/health", () => HttpResponse.json(responseExamples["getHealth"]["200"], { status: 200 })),
]
