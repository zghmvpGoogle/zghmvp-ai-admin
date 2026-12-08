import { Alert, Button, CloseButton } from '@heroui/react'
import { ArrowRight, ShieldCheck } from 'lucide-react'
import { useCallback, useMemo, useState } from 'react'

import { ErrorCode, type MySupportAccessGrantItem } from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { SUPPORT_MAX_FIELD_LEVEL_SHORT_LABELS } from '@/features/support/constants'
import { useMySupportAccessGrantsQuery } from '@/features/support/hooks'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatDateTime, formatNumber, formatRemainingDuration } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface PlatformMySupportGrantsPageProps {
  sessionManager?: SessionManager
}

export function PlatformMySupportGrantsPage({
  sessionManager = defaultSessionManager,
}: PlatformMySupportGrantsPageProps) {
  const listQuery = useMySupportAccessGrantsQuery(sessionManager)
  const [enteringGrantId, setEnteringGrantId] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)

  const items: MySupportAccessGrantItem[] = listQuery.data?.status === 200 ? listQuery.data.data.items : []

  const handleEnterSupport = useCallback(
    async (grant: MySupportAccessGrantItem) => {
      if (enteringGrantId !== null) {
        return
      }
      setActionError(null)
      setEnteringGrantId(grant.grant_id)
      try {
        await sessionManager.enterSupportWorkspace(grant.grant_id)
      } catch (error) {
        if (isGloballyHandledClientError(error)) {
          return
        }
        if (error instanceof ApiError) {
          if (
            error.code === ErrorCode.AUTH_REQUIRED ||
            error.code === ErrorCode.AUTH_SESSION_REVOKED ||
            error.code === ErrorCode.PASSWORD_CHANGE_REQUIRED ||
            error.code === ErrorCode.TENANT_MAINTENANCE ||
            error.code === ErrorCode.TENANT_UNAVAILABLE
          ) {
            return
          }
          setActionError(error.response.message || '进入排障会话失败，请刷新后重试')
          void listQuery.refetch()
          return
        }
        setActionError('网络连接异常，进入排障会话失败')
      } finally {
        setEnteringGrantId(null)
      }
    },
    [enteringGrantId, listQuery, sessionManager],
  )

  const columns = useMemo<readonly ProTableColumn<MySupportAccessGrantItem>[]>(
    () => [
      {
        id: 'tenant',
        header: '目标租户',
        isRowHeader: true,
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <div className="flex flex-col gap-0.5">
            <span className="font-medium text-foreground">{item.tenant_name}</span>
            <span className="font-mono text-xs text-muted">{item.tenant_code}</span>
          </div>
        ),
      },
      {
        id: 'grantor',
        header: '授权人',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-xs text-foreground',
        cell: (item) => item.grantor_display_name,
      },
      {
        id: 'permission_count',
        header: '只读权限数',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap tabular-nums text-xs',
        cell: (item) => `${formatNumber(item.permission_count)} 项`,
      },
      {
        id: 'max_field_level',
        header: '字段上限',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => <ProChip tone="warning">{SUPPORT_MAX_FIELD_LEVEL_SHORT_LABELS[item.max_field_level]}</ProChip>,
      },
      {
        id: 'expires_at',
        header: '有效期至',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-xs tabular-nums',
        cell: (item) => (
          <div className="flex flex-col gap-0.5">
            <span className="text-foreground">{formatDateTime(item.expires_at)}</span>
            <span className="text-[11px] text-muted">{formatRemainingDuration(item.expires_at)}</span>
          </div>
        ),
      },
      {
        id: 'reason',
        header: '授权原因',
        cellClassName: 'min-w-[200px] max-w-[300px] text-xs text-muted',
        cell: (item) => (
          <span className="block truncate" title={item.reason}>
            {item.reason}
          </span>
        ),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (item) => (
          <Button
            type="button"
            size="sm"
            variant="primary"
            className="shrink-0 whitespace-nowrap"
            isDisabled={enteringGrantId !== null}
            isPending={enteringGrantId === item.grant_id}
            onPress={() => {
              void handleEnterSupport(item)
            }}
          >
            进入排障
            <ArrowRight className="size-3.5" aria-hidden="true" />
          </Button>
        ),
      },
    ],
    [enteringGrantId, handleEnterSupport],
  )

  return (
    <div className="flex flex-col gap-3">
      {actionError !== null ? (
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Description>{actionError}</Alert.Description>
          </Alert.Content>
          <CloseButton
            aria-label="关闭排障提示"
            onPress={() => {
              setActionError(null)
            }}
          />
        </Alert>
      ) : null}

      <ProTable
        title="我的排障授权"
        description="查看租户管理员授予您本人的限时只读排障授权，点击「进入排障」以只读身份进入对应租户工作区"
        ariaLabel="我的排障授权列表"
        minTableWidthClassName="min-w-[880px]"
        columns={columns}
        data={items}
        getRowId={(item) => item.grant_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 条可用排障授权`}
        isLoading={listQuery.isPending}
        loadingText="正在加载我的排障授权…"
        isFetching={listQuery.isFetching}
        errorMessage={listQuery.isError ? '加载排障授权列表失败，请重试' : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
            <ShieldCheck className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">当前没有可用的排障授权</p>
            <p className="text-xs text-muted">
              如需排查某个租户的问题，请先由该租户管理员在「排障授权」页面为您发起限时授权。
            </p>
          </div>
        }
      />
    </div>
  )
}
