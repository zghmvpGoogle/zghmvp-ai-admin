import { defineConfig } from 'orval'

const input = { target: '../backend/openapi.json' }

export default defineConfig({
  api: {
    input,
    output: {
      mode: 'tags-split',
      target: 'src/api/generated/react-query',
      schemas: 'src/api/generated/model',
      client: 'react-query',
      httpClient: 'fetch',
      clean: true,
      override: {
        mutator: {
          path: 'src/lib/api-client.ts',
          name: 'apiFetch',
        },
      },
    },
  },
  zod: {
    input,
    output: {
      mode: 'tags-split',
      target: 'src/api/generated/zod',
      client: 'zod',
      fileExtension: '.zod.ts',
      clean: true,
      override: {
        zod: {
          generateEachHttpStatus: true,
        },
      },
    },
  },
})
