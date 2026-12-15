import { Button, TextArea } from '@heroui/react'
import { useState } from 'react'
import type {
  AnalysisProjectItem,
  CanvasItem,
  DatasetGrant,
  Parameter,
  Plan,
  RunParameters,
  SqlNode,
} from '@/api/generated/model'
import { getListAnalysisCanvasesQueryKey, useListAnalysisCanvases } from '@/api/generated/react-query/analysis/analysis'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable } from '@/components/common/ProTable'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { Grants } from '@/features/analysis/DatasetsPage'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { Dialog, Text } from './Dialogs'
import { nodeDisplayName, parameterLabels, needsConfirmation } from './model'
import type { Catalogue } from './schema'

type Common = { close: () => void; busy: boolean; error?: string }
export function Library({
  tenant,
  manage,
  execute,
  load,
  remove,
  share,
  ...common
}: Common & {
  tenant: string | null
  manage: boolean
  execute: boolean
  load: (item: CanvasItem, run: boolean) => void
  remove: (item: CanvasItem) => void
  share: (item: CanvasItem) => void
}) {
  const [recipes, filter] = useState(false)
  const query = useListAnalysisCanvases(undefined, {
    query: {
      queryKey: withTenantQueryKey(getListAnalysisCanvasesQueryKey(), tenant),
      enabled: !!tenant,
      staleTime: 0,
      gcTime: 0,
    },
  })
  const data = query.data?.status === 200 ? query.data.data.items : []
  return (
    <Dialog title="画布与配方库" large {...common}>
      <ProCheckbox label="只看分析配方" checked={recipes} onChange={filter} />
      <ProTable<CanvasItem>
        title={recipes ? '分析配方' : '已保存画布'}
        ariaLabel="画布列表"
        data={data.filter((i) => !recipes || i.is_recipe)}
        getRowId={(r) => r.id}
        isLoading={query.isLoading}
        errorMessage={query.isError ? '画布加载失败，请刷新后重试' : null}
        onRefresh={() => void query.refetch()}
        columns={[
          {
            id: 'name',
            header: '名称',
            isRowHeader: true,
            cell: (r) => (
              <span className="block max-w-56 truncate" title={r.name}>
                {r.name}
              </span>
            ),
          },
          { id: 'type', header: '类型', cell: (r) => (r.is_recipe ? '配方' : '画布') },
          { id: 'version', header: '版本', cell: (r) => formatNumber(r.version) },
          { id: 'updated', header: '更新于', cell: (r) => formatDateTimeMinute(r.updated_at) },
          {
            id: 'actions',
            header: '操作',
            fixed: 'right',
            cell: (r) => (
              <div className="inline-flex flex-nowrap items-center gap-1 whitespace-nowrap">
                <Button
                  variant="ghost"
                  size="sm"
                  isDisabled={common.busy}
                  onPress={() => {
                    load(r, false)
                  }}
                >
                  打开
                </Button>
                {execute && (
                  <Button
                    variant="ghost"
                    size="sm"
                    isDisabled={common.busy || r.definition.nodes.some((n) => needsConfirmation(n, r))}
                    onPress={() => {
                      load(r, true)
                    }}
                  >
                    运行
                  </Button>
                )}
                {manage && r.is_owner && (
                  <>
                    <Button
                      variant="ghost"
                      size="sm"
                      isDisabled={common.busy}
                      onPress={() => {
                        share(r)
                      }}
                    >
                      协作
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      className="text-danger"
                      isDisabled={common.busy}
                      onPress={() => {
                        remove(r)
                      }}
                    >
                      删除
                    </Button>
                  </>
                )}
              </div>
            ),
          },
        ]}
      />
    </Dialog>
  )
}
export function SaveDialog({
  item,
  plan,
  specs,
  parameters,
  sql,
  projects,
  initialProjectId,
  submit,
  title = '保存画布',
  actionLabel = '保存',
  initialName,
  ...common
}: Common & {
  item?: CanvasItem
  plan?: Plan
  specs?: Catalogue
  parameters: Parameter[]
  sql: SqlNode[]
  projects?: AnalysisProjectItem[]
  initialProjectId?: string | null
  title?: string
  actionLabel?: string
  initialName?: string
  submit: (name: string, recipe: boolean, confirmed: SqlNode[], projectId?: string | null, note?: string | null) => void
}) {
  const [confirmed, confirm] = useState(false)
  const requiresCheck = sql.length > 0
  const [name, setName] = useState(initialName ?? item?.name ?? '')
  const [note, setNote] = useState('')
  const [recipe, setRecipe] = useState(!!item?.is_recipe || parameters.length > 0)
  const editableProjects = (projects ?? []).filter(
    (p) => p.status === 'active' && (p.can_edit || p.my_role === 'analyst'),
  )
  const [projectId, setProjectId] = useState<string>(() => {
    if (item?.project_id) return item.project_id
    if (initialProjectId && editableProjects.some((p) => p.id === initialProjectId)) return initialProjectId
    return ''
  })
  return (
    <Dialog
      title={title}
      {...common}
      action={actionLabel}
      disabled={!name.trim() || (requiresCheck && !confirmed)}
      submit={() => {
        const trimmedNote = note.trim() || null
        if (projectId || trimmedNote) {
          submit(name.trim(), recipe, confirmed ? sql : [], projectId || undefined, trimmedNote)
        } else {
          submit(name.trim(), recipe, confirmed ? sql : [])
        }
      }}
    >
      <Text label="画布名称" value={name} maxLength={80} change={setName} />
      <label className="grid min-w-0 gap-1 text-xs">
        <span className="font-medium text-foreground">版本备注（可选）</span>
        <TextArea
          aria-label="版本备注"
          placeholder="记录本次版本变更要点、口径或规则版本，便于后续版本差异与回滚核查"
          maxLength={255}
          rows={2}
          value={note}
          onChange={(e) => {
            setNote(e.target.value)
          }}
        />
      </label>
      {!item && editableProjects.length > 0 && (
        <ProSelect
          label="归属位置"
          searchable={false}
          value={projectId}
          options={[
            { value: '', label: '独立分析（个人画布，按需单独共享）' },
            ...editableProjects.map((p) => ({ value: p.id, label: `分析项目 · ${p.name}` })),
          ]}
          onChange={(val) => {
            setProjectId(val)
          }}
        />
      )}
      {requiresCheck && (
        <div className="grid gap-2">
          <p className="text-warning-soft-foreground">AI 起草·待确认</p>
          {sql.map((n) => (
            <div key={n.id} className="grid gap-1">
              {plan && <span className="text-xs font-medium text-muted">{nodeDisplayName(plan, n.id, specs)}</span>}
              <pre className="max-h-48 overflow-auto rounded-md bg-surface-secondary p-3 text-xs wrap-anywhere whitespace-pre-wrap">
                {n.config.sql}
              </pre>
            </div>
          ))}
          <ProCheckbox label="已核对并确认以上 SQL" checked={confirmed} onChange={confirm} />
        </div>
      )}
      <ProCheckbox label="设为分析配方" checked={recipe} disabled={parameters.length > 0} onChange={setRecipe} />
      {recipe && (
        <p className="text-muted">
          {parameters.length
            ? `运行时填写 ${parameters.map((p) => p.name + '（' + parameterLabels[p.kind] + '）').join('、')}`
            : '在筛选节点中勾选「运行时填写参数」可设置参数。'}
        </p>
      )}
    </Dialog>
  )
}
export function RunDialog({
  parameters,
  submit,
  ...common
}: Common & { parameters: Parameter[]; submit: (values: RunParameters) => void }) {
  const [values, set] = useState<Record<string, string | number | null>>({})
  return (
    <Dialog
      title="填写运行参数"
      action="运行"
      {...common}
      disabled={parameters.some(
        (p) => !Object.hasOwn(values, p.name) || values[p.name] == null || String(values[p.name]).trim() === '',
      )}
      submit={() => {
        submit(values)
      }}
    >
      {parameters.map(({ name, kind }) => {
        const label = `${name} · ${parameterLabels[kind]}`,
          value = values[name]
        const change = (v: string | number | null) => {
          set({ ...values, [name]: v })
        }
        if (kind === 'number')
          return (
            <ProNumberInput
              key={name}
              label={label}
              value={typeof value === 'number' ? value : null}
              onChange={change}
            />
          )
        return (
          <Text
            key={name}
            label={label}
            value={typeof value === 'string' ? value : ''}
            change={change}
            maxLength={128}
          />
        )
      })}
    </Dialog>
  )
}
export function ShareDialog({
  item,
  submit,
  ...common
}: Common & { item: CanvasItem; submit: (grants: DatasetGrant[]) => void }) {
  const [items, change] = useState(item.grants)
  return (
    <Dialog
      title="设置协作者"
      action="保存授权"
      {...common}
      submit={() => {
        submit(items)
      }}
    >
      <Grants items={items} change={change} canvas />
    </Dialog>
  )
}
