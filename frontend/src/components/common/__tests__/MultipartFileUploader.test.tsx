import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { vi } from 'vitest'

import {
  ErrorCode,
  FileCategory,
  FileStatus,
  MultipartUploadCategory,
  MultipartUploadStatus,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import * as files from '@/api/generated/react-query/files/files'
import { MultipartFileUploader } from '@/components/common/MultipartFileUploader'

const server = setupServer(...handlers)

const SESSION_ID = '00000000-0000-4000-8000-00000000a001'
const RESULT_FILE_ID = '00000000-0000-4000-8000-00000000f001'
const CHUNK_SIZE = 65_536

beforeAll(() => {
  server.listen({ onUnhandledFrame: 'error' })
})

afterEach(() => {
  server.resetHandlers()
})

afterAll(() => {
  server.close()
})

describe('MultipartFileUploader 通用分片断点上传组件', () => {
  test.each([false, true])('跳过已传片并合并，恢复时再次暂停后查询失败：%s', async (pauseAgain) => {
    const user = userEvent.setup()
    const onCompleted = vi.fn()
    const putCalls: number[] = []
    let releasePart2!: () => void
    const part2Started = new Promise<void>((resolve) => {
      server.use(
        http.post('/api/v1/tenant/files/multipart', async ({ request }) => {
          const body = (await request.json()) as {
            category: MultipartUploadCategory
            original_name: string
            total_size_bytes: number
            part_size_bytes: number
          }
          return HttpResponse.json(
            {
              session_id: SESSION_ID,
              category: body.category,
              original_name: body.original_name,
              extension: 'txt',
              total_size_bytes: body.total_size_bytes,
              part_size_bytes: body.part_size_bytes,
              total_parts: Math.ceil(body.total_size_bytes / body.part_size_bytes),
              status: MultipartUploadStatus.initiated,
              expires_at: '2026-12-10T10:00:00Z',
            },
            { status: 201 },
          )
        }),
        http.put(`/api/v1/tenant/files/multipart/${SESSION_ID}/parts/:partNumber`, async ({ params, request }) => {
          const partNumber = Number(params.partNumber)
          putCalls.push(partNumber)
          if (partNumber === 2 && putCalls.filter((n) => n === 2).length === 1) {
            resolve()
            await new Promise<void>((res, rej) => {
              releasePart2 = res
              request.signal.addEventListener('abort', () => {
                rej(new DOMException('Aborted', 'AbortError'))
              })
            })
          }
          const buf = await request.arrayBuffer()
          return HttpResponse.json({
            session_id: SESSION_ID,
            part_number: partNumber,
            size_bytes: buf.byteLength,
            sha256: 'a'.repeat(64),
            uploaded_at: '2026-12-09T10:01:00Z',
          })
        }),
        http.get(`/api/v1/tenant/files/multipart/${SESSION_ID}`, () =>
          HttpResponse.json({
            session_id: SESSION_ID,
            category: MultipartUploadCategory.staged_upload,
            original_name: 'report.txt',
            extension: 'txt',
            declared_mime_type: 'text/plain',
            total_size_bytes: CHUNK_SIZE + 10_000,
            part_size_bytes: CHUNK_SIZE,
            total_parts: 2,
            expected_sha256: null,
            status: MultipartUploadStatus.initiated,
            result_file_id: null,
            expires_at: '2026-12-10T10:00:00Z',
            created_at: '2026-12-09T10:00:00Z',
            uploaded_parts: [
              {
                part_number: 1,
                size_bytes: CHUNK_SIZE,
                sha256: 'a'.repeat(64),
                uploaded_at: '2026-12-09T10:01:00Z',
              },
            ],
          }),
        ),
        http.post(`/api/v1/tenant/files/multipart/${SESSION_ID}/complete`, () =>
          HttpResponse.json({
            session_id: SESSION_ID,
            file_id: RESULT_FILE_ID,
            category: FileCategory.staged_upload,
            status: FileStatus.staged,
            original_name: 'report.txt',
            extension: 'txt',
            mime_type: 'text/plain',
            size_bytes: CHUNK_SIZE + 10_000,
            sha256: 'b'.repeat(64),
            created_at: '2026-12-09T10:02:00Z',
          }),
        ),
      )
    })

    const { container } = render(<MultipartFileUploader partSizeBytes={CHUNK_SIZE} onCompleted={onCompleted} />)

    const fileContent = new Uint8Array(CHUNK_SIZE + 10_000).fill(65)
    const testFile = new File([fileContent], 'report.txt', { type: 'text/plain' })
    const input = container.querySelector('input[type="file"]')
    if (!(input instanceof HTMLInputElement)) {
      throw new Error('未找到 FileTrigger 渲染的文件选择控件')
    }
    await user.upload(input, testFile)

    await user.click(screen.getByRole('button', { name: '开始上传' }))
    await part2Started

    // 分片 1 已完成、分片 2 传输中时点击暂停
    await user.click(screen.getByRole('button', { name: '暂停上传' }))
    expect(await screen.findByText('已暂停，可断点续传')).toBeInTheDocument()
    releasePart2()

    if (pauseAgain) {
      let rejectQuery!: (reason: Error) => void
      const pending = new Promise<never>((_, reject) => {
        rejectQuery = reject
      })
      const query = vi.spyOn(files, 'getMultipartUploadSession').mockReturnValueOnce(pending)
      try {
        await user.click(screen.getByRole('button', { name: '继续续传' }))
        expect(query).toHaveBeenCalledWith(SESSION_ID)
        await user.click(screen.getByRole('button', { name: '暂停上传' }))
        await act(async () => {
          rejectQuery(new Error('进度查询失败'))
          await expect(pending).rejects.toThrow('进度查询失败')
        })
        expect(screen.getByText('已暂停，可断点续传')).toBeInTheDocument()
        expect(screen.queryByText('上传中断')).not.toBeInTheDocument()
        expect(putCalls).toEqual([1, 2])
        expect(onCompleted).not.toHaveBeenCalled()
      } finally {
        query.mockRestore()
      }
    }

    // 点击继续续传：必须通过 GET 会话跳过分片 1，仅重传分片 2 并调用 complete
    await user.click(screen.getByRole('button', { name: '继续续传' }))

    await waitFor(() => {
      expect(screen.getByTestId('multipart-complete-summary')).toBeInTheDocument()
    })
    expect(putCalls.filter((n) => n === 1)).toHaveLength(1)
    expect(putCalls.filter((n) => n === 2)).toHaveLength(2)
    expect(onCompleted).toHaveBeenCalledTimes(1)
  })

  test('取消上传调用 abort 释放预占配额，合并时遇到 VALIDATION_FAILED 按稳定错误码展示中文提示', async () => {
    const user = userEvent.setup()
    const onAborted = vi.fn()
    let abortCalled = false

    server.use(
      http.post('/api/v1/tenant/files/multipart', () =>
        HttpResponse.json(
          {
            session_id: SESSION_ID,
            category: MultipartUploadCategory.staged_upload,
            original_name: 'fake.png',
            extension: 'png',
            total_size_bytes: 1024,
            part_size_bytes: CHUNK_SIZE,
            total_parts: 1,
            status: MultipartUploadStatus.initiated,
            expires_at: '2026-12-10T10:00:00Z',
          },
          { status: 201 },
        ),
      ),
      http.put(`/api/v1/tenant/files/multipart/${SESSION_ID}/parts/1`, () =>
        HttpResponse.json({
          session_id: SESSION_ID,
          part_number: 1,
          size_bytes: 1024,
          sha256: 'c'.repeat(64),
          uploaded_at: '2026-12-09T10:01:00Z',
        }),
      ),
      http.post(`/api/v1/tenant/files/multipart/${SESSION_ID}/complete`, () =>
        HttpResponse.json(
          { code: ErrorCode.VALIDATION_FAILED, message: 'raw server msg', detail: null },
          { status: 422 },
        ),
      ),
      http.post(`/api/v1/tenant/files/multipart/${SESSION_ID}/abort`, () => {
        abortCalled = true
        return HttpResponse.json({
          session_id: SESSION_ID,
          status: MultipartUploadStatus.aborted,
          released_bytes: 1024,
        })
      }),
    )

    const { container } = render(<MultipartFileUploader partSizeBytes={CHUNK_SIZE} onAborted={onAborted} />)

    const fakePng = new File([new Uint8Array(1024).fill(88)], 'fake.png', { type: 'image/png' })
    const input = container.querySelector('input[type="file"]')
    if (!(input instanceof HTMLInputElement)) {
      throw new Error('未找到 FileTrigger 渲染的文件选择控件')
    }
    await user.upload(input, fakePng)
    await user.click(screen.getByRole('button', { name: '开始上传' }))

    expect(
      await screen.findByText(
        '文件校验未通过（可能超出大小上限、扩展名不在白名单或真实内容与扩展名不匹配），请检查后重试',
      ),
    ).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '取消并释放配额' }))
    await waitFor(() => {
      expect(abortCalled).toBe(true)
      expect(onAborted).toHaveBeenCalledWith(SESSION_ID)
    })
  })
})

it.each(['暂停上传', '取消上传'])('初始化尚未返回时%s，迟到的会话不得开始传片', async (action) => {
  const user = userEvent.setup()
  let startedResolve!: () => void
  const started = new Promise<void>((resolve) => {
    startedResolve = resolve
  })
  let releaseResolve!: () => void
  const release = new Promise<void>((resolve) => {
    releaseResolve = resolve
  })
  const aborted = vi.fn()
  const upload = vi.fn()
  server.use(
    http.post('/api/v1/tenant/files/multipart', async () => {
      startedResolve()
      await release
      return HttpResponse.json(
        {
          session_id: SESSION_ID,
          category: MultipartUploadCategory.staged_upload,
          original_name: 'a.txt',
          extension: 'txt',
          total_size_bytes: 1024,
          part_size_bytes: CHUNK_SIZE,
          total_parts: 1,
          status: MultipartUploadStatus.initiated,
          expires_at: '2026-12-10T10:00:00Z',
        },
        { status: 201 },
      )
    }),
    http.put(`/api/v1/tenant/files/multipart/${SESSION_ID}/parts/1`, () => {
      upload()
      return new HttpResponse(null, { status: 500 })
    }),
    http.post(`/api/v1/tenant/files/multipart/${SESSION_ID}/abort`, () =>
      HttpResponse.json({ session_id: SESSION_ID, status: MultipartUploadStatus.aborted, released_bytes: 1024 }),
    ),
  )
  const { container } = render(<MultipartFileUploader partSizeBytes={CHUNK_SIZE} onAborted={aborted} />)
  const input = container.querySelector('input[type="file"]')
  if (!(input instanceof HTMLInputElement)) throw new Error('缺少文件选择控件')
  await user.upload(input, new File([new Uint8Array(1024)], 'a.txt', { type: 'text/plain' }))
  await user.click(screen.getByRole('button', { name: '开始上传' }))
  await started
  await user.click(screen.getByRole('button', { name: action }))
  releaseResolve()
  if (action === '取消上传')
    await waitFor(() => {
      expect(aborted).toHaveBeenCalledWith(SESSION_ID)
    })
  else {
    await waitFor(() => {
      expect(screen.getByRole('button', { name: '继续续传' })).toBeEnabled()
    })
    await user.click(screen.getByRole('button', { name: '取消并释放配额' }))
    await waitFor(() => {
      expect(aborted).toHaveBeenCalledWith(SESSION_ID)
    })
  }
  expect(upload).not.toHaveBeenCalled()
  expect(aborted).toHaveBeenCalledTimes(1)
})
