import { Button, Input } from '@heroui/react'
import { useRef, useState } from 'react'

import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { useDataSourceQuery, useDataSourcesListQuery } from '@/features/data-sources/hooks'
import { formatNumber } from '@/lib/format'

export function DataSourcePicker({ value, onChange }: { value: string; onChange: (id: string) => void }) {
  const isComposing = useRef(false)
  const [keyword, setKeyword] = useState('')
  const [page, setPage] = useState(1)
  const sources = useDataSourcesListQuery({ page, page_size: 100, status: 'enabled', ...(keyword ? { keyword } : {}) })
  // 列表页翻页时保留旧行，选择器只允许操作本次查询的结果。
  const result =
    !sources.isPlaceholderData && !sources.isError && sources.data?.status === 200 ? sources.data.data : null
  const pages = result ? Math.ceil(result.total / result.page_size) : 0
  // 服务端可能截断请求页长，或在翻页间停用末页最后一项。仅按本轮返回值收缩页码。
  const lastPage = Math.max(1, pages)
  if (result && !sources.isFetching && page > lastPage) setPage(lastPage)
  const options: ProSelectOption[] = result?.items.map((s) => ({ value: s.id, label: s.name })) ?? []
  const outsidePage = value !== '' && !options.some((o) => o.value === value)
  const detail = useDataSourceQuery(outsidePage && (result || sources.isError) ? value : null)
  // 原绑定仅供回显，不能把已停用或不匹配的源变成可选项。
  if (outsidePage && detail.data?.status === 200) {
    const selected = detail.data.data
    options.unshift({
      value: selected.id,
      label: selected.name,
      meta: selected.status === 'enabled' ? '当前绑定' : '已停用',
      disabled: true,
    })
  }
  return (
    <section className="flex min-w-0 flex-col gap-2" aria-label="数据源选择">
      <form
        role="search"
        aria-label="检索数据源"
        className="flex items-center gap-2"
        onCompositionStart={() => {
          isComposing.current = true
        }}
        onCompositionEnd={() => {
          isComposing.current = false
        }}
        onSubmit={(event) => {
          event.preventDefault()
          if (isComposing.current) return
          const term = new FormData(event.currentTarget).get('keyword')
          if (typeof term === 'string') {
            setKeyword(term.trim())
            setPage(1)
          }
        }}
      >
        <Input
          type="search"
          name="keyword"
          maxLength={64}
          aria-label="搜索数据源"
          placeholder="搜索编码、名称、主机或库名"
          className="min-w-0 flex-1"
        />
        <Button type="submit" size="sm" variant="secondary">
          查询
        </Button>
      </form>
      <ProSelect
        label="只读数据源"
        searchable={false}
        value={value}
        options={options}
        disabled={!result?.items.length}
        onChange={(id) => {
          if (id && id !== value) onChange(id)
        }}
      />
      {sources.isError || detail.isError ? (
        <div className="flex items-center gap-2" role="alert">
          <span className="text-danger">{sources.isError ? '数据源列表加载失败' : '当前绑定的数据源加载失败'}</span>
          <Button
            size="sm"
            variant="ghost"
            onPress={() => {
              if (sources.isError) void sources.refetch()
              if (detail.isError) void detail.refetch()
            }}
          >
            重试
          </Button>
        </div>
      ) : !result ? (
        <p role="status" className="text-xs text-muted">
          正在加载数据源…
        </p>
      ) : outsidePage && detail.isPending ? (
        <p role="status" className="text-xs text-muted">
          正在加载当前绑定的数据源…
        </p>
      ) : result.items.length === 0 ? (
        <p role="status" className="text-xs text-muted">
          没有匹配的启用数据源
        </p>
      ) : null}
      {(pages > 1 || page > 1) && (
        <div className="flex flex-wrap items-center justify-end gap-2">
          <Button
            size="sm"
            variant="ghost"
            aria-label="上一页数据源"
            isDisabled={!result || page === 1}
            onPress={() => {
              setPage(page - 1)
            }}
          >
            上一页
          </Button>
          {result && page <= pages && (
            <span className="text-xs text-muted tabular-nums" role="status">
              第 {formatNumber(page)} / {formatNumber(pages)} 页
            </span>
          )}
          <Button
            size="sm"
            variant="ghost"
            aria-label="下一页数据源"
            isDisabled={!result || page >= pages}
            onPress={() => {
              setPage(page + 1)
            }}
          >
            下一页
          </Button>
        </div>
      )}
    </section>
  )
}
