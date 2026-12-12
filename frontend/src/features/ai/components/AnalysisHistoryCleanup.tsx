import { AlertDialog, Button } from '@heroui/react'
import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import {
  getListAnalysisConversationsQueryKey,
  useDeleteAnalysisConversation,
  useListAnalysisConversations,
} from '@/api/generated/react-query/ai/ai'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'

// 撤销画布访问权后仍可清理自己的对话。这里不读取会话详情，也不复用画布列表的缓存。
export function AnalysisHistoryCleanup({ tenant }: { tenant: string }) {
  const [open, setOpen] = useState(false)
  const [page, setPage] = useState(1)
  const params = { cleanup: true, page, page_size: 10 }
  const history = useListAnalysisConversations(params, {
    query: { enabled: open, queryKey: withTenantQueryKey(getListAnalysisConversationsQueryKey(params), tenant) },
  })
  const data = history.data?.status === 200 ? history.data.data : null
  return (
    <section aria-label="分析会话清理" className="flex flex-col gap-1 text-xs">
      <Button
        size="sm"
        variant="outline"
        aria-expanded={open}
        onPress={() => {
          setOpen(!open)
          setPage(1)
        }}
      >
        管理我的分析会话
      </Button>
      {open && (
        <>
          <p className="text-muted">仅显示本人会话的时间和编号末八位，删除后无法恢复。</p>
          {history.isError ? (
            <p role="alert">无法读取分析会话列表，请稍后重试。</p>
          ) : history.isPending ? (
            <p role="status">正在加载分析会话…</p>
          ) : !data?.total ? (
            <p>暂无分析会话</p>
          ) : (
            data.items.map((item) => {
              const label = `${formatDateTimeMinute(item.last_message_at ?? item.created_at)} · ${item.conversation_id.slice(-8)}`
              return (
                <div key={item.conversation_id} className="flex flex-wrap items-center justify-between gap-1">
                  <span className="tabular-nums">{label}</span>
                  <DeleteConversationButton
                    id={item.conversation_id}
                    label={label}
                    onDeleted={() => {
                      if (page > 1 && data.items.length === 1) setPage(page - 1)
                    }}
                  />
                </div>
              )
            })
          )}
          {(page > 1 || (data && data.total > params.page_size)) && (
            <div className="flex items-center justify-between">
              <Button
                size="sm"
                variant="ghost"
                isDisabled={page === 1}
                onPress={() => {
                  setPage(page - 1)
                }}
              >
                上一页
              </Button>
              <span>第 {formatNumber(page)} 页</span>
              <Button
                size="sm"
                variant="ghost"
                isDisabled={!data || page * params.page_size >= data.total}
                onPress={() => {
                  setPage(page + 1)
                }}
              >
                下一页
              </Button>
            </div>
          )}
        </>
      )}
    </section>
  )
}

// 两个入口共用决定和缓存失效逻辑。清理分页与各画布列表使用相同的查询键前缀。
export function DeleteConversationButton({
  id,
  label,
  disabled,
  onDeleted,
}: {
  id: string
  label: string
  disabled?: boolean
  onDeleted: () => void
}) {
  const [open, setOpen] = useState(false)
  const client = useQueryClient()
  const remove = useDeleteAnalysisConversation({
    mutation: {
      onSuccess: () => {
        setOpen(false)
        onDeleted()
        void client.invalidateQueries({ queryKey: getListAnalysisConversationsQueryKey() })
      },
    },
  })
  return (
    <>
      <Button
        size="sm"
        variant="ghost"
        isDisabled={disabled}
        aria-label={`删除分析会话 ${label}`}
        onPress={() => {
          remove.reset()
          setOpen(true)
        }}
      >
        删除
      </Button>
      <AlertDialog.Backdrop
        isOpen={open}
        onOpenChange={(next) => {
          if (!next && !remove.isPending) setOpen(false)
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px] rounded-lg">
            <AlertDialog.Header>
              <AlertDialog.Heading>确认删除分析会话</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body>
              <p>删除「{label}」的全部正文和待处理提案？删除后无法恢复，计量和工具审计仍会保留。</p>
              {remove.isError && (
                <p role="alert" className="text-danger">
                  删除未完成，请确认问答已结束后重试。
                </p>
              )}
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                size="sm"
                variant="outline"
                isDisabled={remove.isPending}
                onPress={() => {
                  setOpen(false)
                }}
              >
                取消
              </Button>
              <Button
                size="sm"
                variant="danger"
                isPending={remove.isPending}
                onPress={() => {
                  remove.mutate({ conversationId: id })
                }}
              >
                确认删除
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </>
  )
}
