import { Alert, Button, Modal, Spinner } from '@heroui/react'
import { RefreshCw, Table2 } from 'lucide-react'

import type { DataSourceItem } from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { useDataSourceTablesQuery } from '@/features/data-sources/hooks'
import { resolveDataSourceActionError } from '@/features/data-sources/utils/data-source-helpers'
import { formatNumber } from '@/lib/format'
import type { SessionManager } from '@/lib/session-manager'

export interface DataSourceTablesModalProps {
  target: DataSourceItem | null
  sessionManager?: SessionManager
  onClose: () => void
}

function DataSourceTablesModalContent({
  target,
  sessionManager,
  onClose,
}: {
  target: DataSourceItem
  sessionManager?: SessionManager
  onClose: () => void
}) {
  const tablesQuery = useDataSourceTablesQuery(target.id, sessionManager)
  const payload = tablesQuery.data?.status === 200 ? tablesQuery.data.data : undefined
  const errorInfo = tablesQuery.isError ? resolveDataSourceActionError(tablesQuery.error) : null
  const targetAllowedTables = target.allowed_tables ?? []
  const payloadAllowedTables = payload?.allowed_tables ?? []
  const payloadTables = payload?.tables ?? []

  return (
    <>
      <Modal.Header className="shrink-0">
        <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
          <Table2 className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <div className="min-w-0 flex-1">
          <Modal.Heading>白名单表结构 · {target.name}</Modal.Heading>
          <p className="mt-0.5 text-xs text-muted">
            目标库 <span className="font-mono text-foreground">{target.database_name}</span> · Schema{' '}
            <span className="font-mono text-foreground">{target.schema_name}</span> · 仅探测白名单内{' '}
            <span className="font-medium text-foreground tabular-nums">{formatNumber(targetAllowedTables.length)}</span>{' '}
            张表
          </p>
        </div>
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto overscroll-contain">
        {tablesQuery.isPending ? (
          <div className="flex items-center justify-center gap-2 py-10 text-sm text-muted">
            <Spinner size="sm" />
            正在以只读会话探测白名单表与列结构…
          </div>
        ) : errorInfo ? (
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>探测白名单表结构失败</Alert.Title>
              <Alert.Description>{errorInfo.message}</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : payload && payloadAllowedTables.length === 0 ? (
          <div className="rounded-lg border border-separator bg-surface-secondary p-6 text-center">
            <p className="text-sm font-medium text-foreground">尚未配置白名单表</p>
            <p className="mt-1 text-xs text-muted">
              请先编辑该数据源并在「允许访问的白名单表」中登记业务表名，随后即可在此探测列结构供考核公式绑定。
            </p>
          </div>
        ) : payload ? (
          <div className="flex flex-col gap-3">
            {payloadTables.map((tbl) => {
              const columns = tbl.columns ?? []
              return (
                <div key={tbl.table_name} className="overflow-hidden rounded-lg border border-separator bg-surface">
                  <div className="flex flex-wrap items-center justify-between gap-2 border-b border-separator bg-surface-secondary px-3 py-2">
                    <div className="flex items-center gap-2">
                      <span className="font-mono text-sm font-semibold text-foreground">{tbl.table_name}</span>
                      <ProChip tone={tbl.exists_in_schema ? 'success' : 'warning'}>
                        {tbl.exists_in_schema ? '已就绪' : '目标 Schema 未找到'}
                      </ProChip>
                    </div>
                    <span className="text-xs text-muted tabular-nums">共 {formatNumber(columns.length)} 列</span>
                  </div>

                  {columns.length > 0 ? (
                    <div className="overflow-x-auto">
                      <table className="w-full border-separate border-spacing-0 text-left text-xs">
                        <thead>
                          <tr className="bg-surface-tertiary text-muted">
                            <th
                              scope="col"
                              className="border-b border-separator px-3 py-2 font-medium whitespace-nowrap"
                            >
                              序号
                            </th>
                            <th
                              scope="col"
                              className="border-b border-separator px-3 py-2 font-medium whitespace-nowrap"
                            >
                              列名
                            </th>
                            <th
                              scope="col"
                              className="border-b border-separator px-3 py-2 font-medium whitespace-nowrap"
                            >
                              SQL 类型
                            </th>
                            <th
                              scope="col"
                              className="border-b border-separator px-3 py-2 font-medium whitespace-nowrap"
                            >
                              底层类型
                            </th>
                            <th
                              scope="col"
                              className="border-b border-separator px-3 py-2 font-medium whitespace-nowrap"
                            >
                              允许为空
                            </th>
                          </tr>
                        </thead>
                        <tbody>
                          {columns.map((col) => (
                            <tr key={col.column_name} className="hover:bg-surface-secondary">
                              <td className="border-b border-separator px-3 py-2 text-muted tabular-nums">
                                {col.ordinal_position}
                              </td>
                              <td className="border-b border-separator px-3 py-2 font-mono font-medium text-foreground">
                                {col.column_name}
                              </td>
                              <td className="border-b border-separator px-3 py-2 text-foreground">{col.data_type}</td>
                              <td className="border-b border-separator px-3 py-2 font-mono text-muted">
                                {col.udt_name}
                              </td>
                              <td className="border-b border-separator px-3 py-2 text-foreground">
                                {col.is_nullable ? '是' : '否'}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <p className="px-3 py-4 text-xs text-muted">
                      {tbl.exists_in_schema
                        ? '该表暂无可见列信息（请核对只读账号对该表的查询权限）。'
                        : '当前 Schema 下未找到该表，请核对表名拼写或 Schema 配置。'}
                    </p>
                  )}
                </div>
              )
            })}
          </div>
        ) : null}
      </Modal.Body>

      <Modal.Footer className="flex shrink-0 items-center justify-between gap-2">
        <Button
          type="button"
          size="sm"
          variant="outline"
          isPending={tablesQuery.isFetching}
          onPress={() => {
            void tablesQuery.refetch()
          }}
        >
          <RefreshCw className="size-3.5" aria-hidden="true" />
          重新探测
        </Button>
        <Button type="button" size="sm" variant="primary" onPress={onClose}>
          关闭
        </Button>
      </Modal.Footer>
    </>
  )
}

export function DataSourceTablesModal({ target, sessionManager, onClose }: DataSourceTablesModalProps) {
  const isOpen = target !== null
  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[760px] flex-col overflow-hidden rounded-lg">
          {target ? (
            <DataSourceTablesModalContent
              key={`${target.id}-${String(target.version)}`}
              target={target}
              sessionManager={sessionManager}
              onClose={onClose}
            />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
