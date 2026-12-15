import { Button, Card, InputGroup } from '@heroui/react'
import { Plus, RefreshCw, Search, X } from 'lucide-react'
import { useRef, useState, type ReactNode } from 'react'

import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'

export interface ScopeFilterBarProps {
  scope: string
  onScopeChange: (nextScope: string) => void
  scopeOptions: readonly ProSelectOption[]
  keyword: string
  onKeywordChange: (nextKeyword: string) => void
  searchPlaceholder: string
  onRefresh: () => void
  isRefreshing?: boolean
  createLabel?: string
  canCreate?: boolean
  onCreate?: () => void
  extraActions?: ReactNode
}

export function ScopeFilterBar({
  scope,
  onScopeChange,
  scopeOptions,
  keyword,
  onKeywordChange,
  searchPlaceholder,
  onRefresh,
  isRefreshing = false,
  createLabel,
  canCreate = false,
  onCreate,
  extraActions,
}: ScopeFilterBarProps) {
  const [draftKeyword, setDraftKeyword] = useState(keyword)
  const [trackedExternalKeyword, setTrackedExternalKeyword] = useState(keyword)
  const isComposingRef = useRef(false)

  if (keyword !== trackedExternalKeyword) {
    setTrackedExternalKeyword(keyword)
    setDraftKeyword(keyword)
  }

  return (
    <Card className="rounded-lg border border-separator bg-surface p-3">
      <div className="flex flex-wrap items-center gap-2.5">
        <div className="w-full sm:w-56">
          <ProSelect
            aria-label="资产归属范围筛选"
            value={scope}
            onChange={onScopeChange}
            options={scopeOptions}
            placeholder="全部范围"
          />
        </div>

        <div className="min-w-[200px] flex-1">
          <InputGroup className="h-8 rounded-md border border-border bg-surface">
            <InputGroup.Prefix className="border-e-0 pe-0 text-muted">
              <Search className="size-3.5" aria-hidden="true" />
            </InputGroup.Prefix>
            <InputGroup.Input
              aria-label={searchPlaceholder}
              placeholder={searchPlaceholder}
              value={draftKeyword}
              onCompositionStart={() => {
                isComposingRef.current = true
              }}
              onCompositionEnd={(event) => {
                isComposingRef.current = false
                const nextValue = event.currentTarget.value
                setDraftKeyword(nextValue)
                onKeywordChange(nextValue)
              }}
              onChange={(event) => {
                const nextValue = event.target.value
                setDraftKeyword(nextValue)
                if (!isComposingRef.current) {
                  onKeywordChange(nextValue)
                }
              }}
              className="min-w-0 flex-1 text-sm"
            />
            {draftKeyword ? (
              <InputGroup.Suffix className="border-s-0 ps-0">
                <Button
                  type="button"
                  isIconOnly
                  size="sm"
                  variant="ghost"
                  aria-label="清空搜索词"
                  className="size-6 min-w-6 text-muted"
                  onPress={() => {
                    setDraftKeyword('')
                    onKeywordChange('')
                  }}
                >
                  <X className="size-3.5" aria-hidden="true" />
                </Button>
              </InputGroup.Suffix>
            ) : null}
          </InputGroup>
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-2">
          {extraActions}
          <Button type="button" variant="outline" isPending={isRefreshing} onPress={onRefresh} aria-label="刷新列表">
            <RefreshCw className="size-3.5" aria-hidden="true" />
            <span>刷新</span>
          </Button>
          {createLabel && onCreate ? (
            <Button type="button" variant="primary" isDisabled={!canCreate} onPress={onCreate}>
              <Plus className="size-4" aria-hidden="true" />
              <span>{createLabel}</span>
            </Button>
          ) : null}
        </div>
      </div>
    </Card>
  )
}
