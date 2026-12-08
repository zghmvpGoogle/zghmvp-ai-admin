import { Alert, Button, Input, Modal, TextArea } from '@heroui/react'
import { Database, PlugZap } from 'lucide-react'
import { useMemo, useState } from 'react'

import {
  DataSourceDbKind,
  DataSourceSslMode,
  type DataSourceConnectionTestResponse,
  type DataSourceItem,
} from '@/api/generated/model'
import { FormField } from '@/components/common/FormField'
import { ProChip } from '@/components/common/ProChip'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect } from '@/components/common/ProSelect'
import { DATA_SOURCE_SSL_MODE_OPTIONS } from '@/features/data-sources/constants'
import {
  useCreateDataSourceZeroCache,
  usePreviewDataSourceConnectionZeroCache,
  useUpdateDataSourceZeroCache,
} from '@/features/data-sources/hooks'
import {
  extractDataSourceValidationFieldErrors,
  parseAllowedTablesInput,
  resolveDataSourceActionError,
  validateAllowedTablesCount,
} from '@/features/data-sources/utils/data-source-helpers'
import { formatNumber } from '@/lib/format'

const CODE_REGEX = /^[a-z][a-z0-9_-]{1,31}$/
const SCHEMA_REGEX = /^[A-Za-z_][A-Za-z0-9_]{0,62}$/
const SSL_MODE_STRENGTH: Readonly<Record<DataSourceSslMode, number>> = {
  [DataSourceSslMode.disable]: 0,
  [DataSourceSslMode.prefer]: 1,
  [DataSourceSslMode.require]: 2,
}
const TARGET_CHANGE_PASSWORD_REQUIRED_MESSAGE =
  '修改连接主机、端口、数据库名、账号或降低 SSL 模式时，必须重新输入数据库密码'
const ALLOWED_ERROR_FIELDS = [
  'code',
  'name',
  'description',
  'host',
  'port',
  'database_name',
  'schema_name',
  'username',
  'password',
  'ssl_mode',
  'allowed_tables',
] as const

export interface DataSourceFormModalProps {
  mode: 'create' | 'edit'
  target: DataSourceItem | null
  isOpen: boolean
  onClose: () => void
  onSaved: (item: DataSourceItem, mode: 'create' | 'edit') => void
  onVersionConflict?: () => void
}

interface FormFieldErrors {
  code?: string
  name?: string
  description?: string
  host?: string
  port?: string
  database_name?: string
  schema_name?: string
  username?: string
  password?: string
  allowed_tables?: string
}

function DataSourceFormModalContent({
  mode,
  target,
  onClose,
  onSaved,
  onVersionConflict,
}: Omit<DataSourceFormModalProps, 'isOpen'>) {
  const createMutation = useCreateDataSourceZeroCache()
  const updateMutation = useUpdateDataSourceZeroCache()
  const previewMutation = usePreviewDataSourceConnectionZeroCache()

  const [code, setCode] = useState(() => (mode === 'edit' && target ? target.code : ''))
  const [name, setName] = useState(() => (mode === 'edit' && target ? target.name : ''))
  const [description, setDescription] = useState(() => (mode === 'edit' && target ? (target.description ?? '') : ''))
  const [host, setHost] = useState(() => (mode === 'edit' && target ? target.host : ''))
  const [port, setPort] = useState<number | null>(() => (mode === 'edit' && target ? target.port : 5432))
  const [databaseName, setDatabaseName] = useState(() => (mode === 'edit' && target ? target.database_name : ''))
  const [schemaName, setSchemaName] = useState(() => (mode === 'edit' && target ? target.schema_name : 'public'))
  const [username, setUsername] = useState(() => (mode === 'edit' && target ? target.username : ''))
  const [password, setPassword] = useState('')
  const [sslMode, setSslMode] = useState<DataSourceSslMode>(() =>
    mode === 'edit' && target ? target.ssl_mode : DataSourceSslMode.prefer,
  )
  const [allowedTablesText, setAllowedTablesText] = useState(() =>
    mode === 'edit' && target ? (target.allowed_tables ?? []).join('\n') : '',
  )
  const [fieldErrors, setFieldErrors] = useState<FormFieldErrors>({})
  const [submitError, setSubmitError] = useState<string | null>(null)
  const [previewResult, setPreviewResult] = useState<DataSourceConnectionTestResponse | null>(null)

  const parsedTables = useMemo(() => parseAllowedTablesInput(allowedTablesText), [allowedTablesText])
  const requiresPasswordOnEdit = useMemo(() => {
    if (mode !== 'edit' || !target) {
      return false
    }
    return (
      host.trim() !== target.host ||
      port !== target.port ||
      databaseName.trim() !== target.database_name ||
      username.trim() !== target.username ||
      SSL_MODE_STRENGTH[sslMode] < SSL_MODE_STRENGTH[target.ssl_mode]
    )
  }, [databaseName, host, mode, port, sslMode, target, username])
  const isSubmitting = createMutation.isPending || updateMutation.isPending
  const isPreviewing = previewMutation.isPending

  const validateConnectionFields = (requirePasswordOnCreate: boolean): boolean => {
    const errors: FormFieldErrors = {}
    const cleanHost = host.trim()
    const cleanDb = databaseName.trim()
    const cleanSchema = schemaName.trim()
    const cleanUser = username.trim()

    if (!cleanHost) {
      errors.host = '请输入数据库主机地址'
    } else if (cleanHost.length > 255) {
      errors.host = '主机地址长度不能超过 255 个字符'
    }

    if (port === null || !Number.isInteger(port) || port < 1 || port > 65535) {
      errors.port = '端口须为 1–65535 之间的整数'
    }

    if (!cleanDb) {
      errors.database_name = '请输入业务数据库名'
    } else if (cleanDb.length > 63) {
      errors.database_name = '数据库名长度不能超过 63 个字符'
    }

    if (!cleanSchema || !SCHEMA_REGEX.test(cleanSchema)) {
      errors.schema_name = 'Schema 须为合法 SQL 标识符（字母或下划线开头）'
    }

    if (!cleanUser) {
      errors.username = '请输入只读数据库账号'
    } else if (cleanUser.length > 63) {
      errors.username = '账号长度不能超过 63 个字符'
    }

    if (requirePasswordOnCreate && mode === 'create' && !password) {
      errors.password = '请输入只读数据库密码'
    } else if (mode === 'edit' && requiresPasswordOnEdit && !password.trim()) {
      errors.password = TARGET_CHANGE_PASSWORD_REQUIRED_MESSAGE
    }

    setFieldErrors((prev) => ({ ...prev, ...errors }))
    return Object.keys(errors).length === 0
  }

  const validateBeforeSubmit = (): boolean => {
    const errors: FormFieldErrors = {}
    const cleanCode = code.trim()
    const cleanName = name.trim()
    const cleanDesc = description.trim()
    const cleanHost = host.trim()
    const cleanDb = databaseName.trim()
    const cleanSchema = schemaName.trim()
    const cleanUser = username.trim()

    if (mode === 'create') {
      if (!cleanCode) {
        errors.code = '请输入数据源编码'
      } else if (!CODE_REGEX.test(cleanCode)) {
        errors.code = '须以小写字母开头，仅含小写字母、数字、下划线或连字符，长度 2–32 位'
      }
    }

    if (!cleanName) {
      errors.name = '请输入数据源名称'
    } else if (cleanName.length > 64) {
      errors.name = '数据源名称长度不能超过 64 个字符'
    }

    if (cleanDesc.length > 200) {
      errors.description = '用途说明长度不能超过 200 个字符'
    }

    if (!cleanHost) {
      errors.host = '请输入数据库主机地址'
    } else if (cleanHost.length > 255) {
      errors.host = '主机地址长度不能超过 255 个字符'
    }

    if (port === null || !Number.isInteger(port) || port < 1 || port > 65535) {
      errors.port = '端口须为 1–65535 之间的整数'
    }

    if (!cleanDb) {
      errors.database_name = '请输入业务数据库名'
    } else if (cleanDb.length > 63) {
      errors.database_name = '数据库名长度不能超过 63 个字符'
    }

    if (!cleanSchema || !SCHEMA_REGEX.test(cleanSchema)) {
      errors.schema_name = 'Schema 须为合法 SQL 标识符（字母或下划线开头）'
    }

    if (!cleanUser) {
      errors.username = '请输入只读数据库账号'
    } else if (cleanUser.length > 63) {
      errors.username = '账号长度不能超过 63 个字符'
    }

    if (mode === 'create' && !password) {
      errors.password = '请输入只读数据库密码'
    } else if (mode === 'edit' && requiresPasswordOnEdit && !password.trim()) {
      errors.password = TARGET_CHANGE_PASSWORD_REQUIRED_MESSAGE
    }

    if (parsedTables.invalidNames.length > 0) {
      errors.allowed_tables = `以下表名不是合法 SQL 标识符：${parsedTables.invalidNames.slice(0, 3).join('、')}`
    } else {
      const countErr = validateAllowedTablesCount(parsedTables.tables)
      if (countErr) {
        errors.allowed_tables = countErr
      }
    }

    setFieldErrors(errors)
    return Object.keys(errors).length === 0
  }

  const handlePreviewConnection = async () => {
    setSubmitError(null)
    setPreviewResult(null)
    setFieldErrors({})
    if (!validateConnectionFields(true)) {
      return
    }
    try {
      const res = await previewMutation.mutateAsync({
        data: {
          ...(mode === 'edit' && target && !password ? { data_source_id: target.id } : {}),
          host: host.trim(),
          port: port ?? 5432,
          database_name: databaseName.trim(),
          schema_name: schemaName.trim(),
          username: username.trim(),
          ...(password ? { password } : {}),
          ssl_mode: sslMode,
        },
      })
      if (res.status === 200) {
        setPreviewResult(res.data)
      }
    } catch (error) {
      const fieldMap = extractDataSourceValidationFieldErrors(error, ALLOWED_ERROR_FIELDS)
      if (Object.keys(fieldMap).length > 0) {
        setFieldErrors((prev) => ({ ...prev, ...fieldMap }))
      }
      const resolved = resolveDataSourceActionError(error)
      if (resolved) {
        setSubmitError(resolved.message)
      }
    } finally {
      previewMutation.reset()
    }
  }

  const handleSubmit = async () => {
    setSubmitError(null)
    if (!validateBeforeSubmit()) {
      return
    }

    try {
      if (mode === 'create') {
        const res = await createMutation.mutateAsync({
          data: {
            code: code.trim(),
            name: name.trim(),
            description: description.trim() || null,
            db_kind: DataSourceDbKind.postgresql,
            host: host.trim(),
            port: port ?? 5432,
            database_name: databaseName.trim(),
            schema_name: schemaName.trim(),
            username: username.trim(),
            password,
            ssl_mode: sslMode,
            allowed_tables: parsedTables.tables,
          },
        })
        if (res.status === 201) {
          setPassword('')
          onSaved(res.data, 'create')
        }
      } else if (target) {
        const res = await updateMutation.mutateAsync({
          dataSourceId: target.id,
          data: {
            expected_version: target.version,
            name: name.trim(),
            description: description.trim() || null,
            host: host.trim(),
            port: port ?? 5432,
            database_name: databaseName.trim(),
            schema_name: schemaName.trim(),
            username: username.trim(),
            ...(password ? { password } : {}),
            ssl_mode: sslMode,
            allowed_tables: parsedTables.tables,
          },
        })
        if (res.status === 200) {
          setPassword('')
          onSaved(res.data, 'edit')
        }
      }
    } catch (error) {
      const fieldMap = extractDataSourceValidationFieldErrors(error, ALLOWED_ERROR_FIELDS)
      if (Object.keys(fieldMap).length > 0) {
        setFieldErrors((prev) => ({ ...prev, ...fieldMap }))
      }
      const resolved = resolveDataSourceActionError(error)
      if (resolved) {
        setSubmitError(resolved.message)
        if (resolved.shouldRefresh) {
          onVersionConflict?.()
        }
      }
    } finally {
      createMutation.reset()
      updateMutation.reset()
    }
  }

  return (
    <>
      <Modal.Header className="shrink-0">
        <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
          <Database className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <Modal.Heading>{mode === 'create' ? '新建业务数据源' : '编辑业务数据源'}</Modal.Heading>
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain">
        {submitError ? (
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>{submitError}</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}

        {previewResult ? (
          <Alert status={previewResult.ok ? 'success' : 'danger'}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{previewResult.ok ? '只读连接测试通过' : '只读连接测试未通过'}</Alert.Title>
              <Alert.Description>
                {previewResult.message}（耗时{' '}
                <span className="tabular-nums">{formatNumber(previewResult.latency_ms)}</span> ms）
              </Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <FormField
            htmlFor="ds-code-input"
            label="数据源编码"
            required
            description={
              mode === 'create' ? '小写字母开头，可含数字、下划线或连字符，创建后不可修改' : '编码创建后不可修改'
            }
            error={fieldErrors.code}
          >
            <Input
              id="ds-code-input"
              value={code}
              disabled={mode === 'edit' || isSubmitting}
              placeholder="例如：sales_dw"
              onChange={(event) => {
                setCode(event.target.value)
                setFieldErrors((prev) => ({ ...prev, code: undefined }))
              }}
            />
          </FormField>

          <FormField htmlFor="ds-name-input" label="数据源名称" required error={fieldErrors.name}>
            <Input
              id="ds-name-input"
              value={name}
              disabled={isSubmitting}
              placeholder="例如：销售业务数仓（只读）"
              onChange={(event) => {
                setName(event.target.value)
                setFieldErrors((prev) => ({ ...prev, name: undefined }))
              }}
            />
          </FormField>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
          <FormField
            htmlFor="ds-host-input"
            label="PostgreSQL 主机地址"
            required
            description="仅支持业务只读库，系统自动拦截链路本地与云元数据地址"
            error={fieldErrors.host}
          >
            <Input
              id="ds-host-input"
              value={host}
              disabled={isSubmitting}
              placeholder="例如：10.0.10.21 或 pg-ro.internal"
              onChange={(event) => {
                setHost(event.target.value)
                setFieldErrors((prev) => ({ ...prev, host: undefined }))
              }}
            />
          </FormField>

          <FormField htmlFor="ds-port-input" label="端口" required error={fieldErrors.port}>
            <ProNumberInput
              id="ds-port-input"
              aria-label="数据库端口"
              value={port}
              min={1}
              max={65535}
              step={1}
              disabled={isSubmitting}
              isInvalid={Boolean(fieldErrors.port)}
              onChange={(next) => {
                setPort(next)
                setFieldErrors((prev) => ({ ...prev, port: undefined }))
              }}
            />
          </FormField>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <FormField
            htmlFor="ds-database-input"
            label="业务数据库名"
            required
            description="禁止指向本系统平台库或任何租户库"
            error={fieldErrors.database_name}
          >
            <Input
              id="ds-database-input"
              value={databaseName}
              disabled={isSubmitting}
              placeholder="例如：sales_analytics"
              onChange={(event) => {
                setDatabaseName(event.target.value)
                setFieldErrors((prev) => ({ ...prev, database_name: undefined }))
              }}
            />
          </FormField>

          <FormField htmlFor="ds-schema-input" label="默认 Schema" required error={fieldErrors.schema_name}>
            <Input
              id="ds-schema-input"
              value={schemaName}
              disabled={isSubmitting}
              placeholder="public"
              onChange={(event) => {
                setSchemaName(event.target.value)
                setFieldErrors((prev) => ({ ...prev, schema_name: undefined }))
              }}
            />
          </FormField>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
          <FormField htmlFor="ds-username-input" label="只读账号" required error={fieldErrors.username}>
            <Input
              id="ds-username-input"
              value={username}
              disabled={isSubmitting}
              placeholder="例如：assessment_ro"
              onChange={(event) => {
                setUsername(event.target.value)
                setFieldErrors((prev) => ({ ...prev, username: undefined }))
              }}
            />
          </FormField>

          <FormField
            htmlFor="ds-password-input"
            label="只读密码"
            required={mode === 'create' || requiresPasswordOnEdit}
            description={
              mode === 'edit' && target
                ? requiresPasswordOnEdit
                  ? '已修改连接目标或降低 SSL 模式，请重新输入数据库密码以防凭据泄露'
                  : `留空保留原加密密码（${target.password_masked}）`
                : '服务端以 AES-256-GCM 加密存库'
            }
            error={fieldErrors.password}
          >
            <Input
              id="ds-password-input"
              type="password"
              autoComplete="new-password"
              value={password}
              disabled={isSubmitting}
              placeholder={
                mode === 'edit'
                  ? requiresPasswordOnEdit
                    ? '请重新输入只读账号密码'
                    : '留空表示不修改密码'
                  : '请输入只读账号密码'
              }
              onChange={(event) => {
                setPassword(event.target.value)
                setFieldErrors((prev) => ({ ...prev, password: undefined }))
              }}
            />
          </FormField>

          <FormField htmlFor="ds-ssl-select" label="SSL 模式" required>
            <ProSelect
              id="ds-ssl-select"
              aria-label="SSL 连接模式"
              value={sslMode}
              options={DATA_SOURCE_SSL_MODE_OPTIONS}
              disabled={isSubmitting}
              onChange={(next) => {
                if (
                  next === DataSourceSslMode.disable ||
                  next === DataSourceSslMode.prefer ||
                  next === DataSourceSslMode.require
                ) {
                  setSslMode(next)
                }
              }}
            />
          </FormField>
        </div>

        <FormField
          htmlFor="ds-allowed-tables-input"
          label="允许访问的白名单表"
          description="每行一个表名或用逗号分隔；后续考核公式绑定与表结构探测仅限访问此处登记的白名单表"
          error={fieldErrors.allowed_tables}
        >
          <TextArea
            id="ds-allowed-tables-input"
            rows={3}
            value={allowedTablesText}
            disabled={isSubmitting}
            placeholder={'monthly_sales_metrics\nemployee_targets'}
            onChange={(event) => {
              setAllowedTablesText(event.target.value)
              setFieldErrors((prev) => ({ ...prev, allowed_tables: undefined }))
            }}
          />
          {parsedTables.tables.length > 0 ? (
            <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
              <span className="text-xs text-muted">
                已识别{' '}
                <span className="font-medium text-foreground tabular-nums">
                  {formatNumber(parsedTables.tables.length)}
                </span>{' '}
                张表：
              </span>
              {parsedTables.tables.slice(0, 8).map((tbl) => (
                <ProChip key={tbl} tone="accent">
                  {tbl}
                </ProChip>
              ))}
              {parsedTables.tables.length > 8 ? (
                <span className="text-xs text-muted tabular-nums">
                  等共 {formatNumber(parsedTables.tables.length)} 张
                </span>
              ) : null}
            </div>
          ) : null}
        </FormField>

        <FormField
          htmlFor="ds-description-input"
          label="用途说明"
          description="可选，最多 200 字，说明该只读库对应的业务系统与考核用途"
          error={fieldErrors.description}
        >
          <TextArea
            id="ds-description-input"
            rows={2}
            value={description}
            disabled={isSubmitting}
            placeholder="例如：供销售月度考核读取清洗后的订单、开票与回款宽表"
            onChange={(event) => {
              setDescription(event.target.value)
              setFieldErrors((prev) => ({ ...prev, description: undefined }))
            }}
          />
        </FormField>
      </Modal.Body>

      <Modal.Footer className="flex shrink-0 flex-wrap items-center justify-between gap-2">
        <Button
          type="button"
          size="sm"
          variant="outline"
          isPending={isPreviewing}
          isDisabled={isSubmitting}
          onPress={() => {
            void handlePreviewConnection()
          }}
        >
          <PlugZap className="size-3.5" aria-hidden="true" />
          测试连接
        </Button>

        <div className="flex items-center gap-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            isDisabled={isSubmitting || isPreviewing}
            onPress={() => {
              setPassword('')
              onClose()
            }}
          >
            取消
          </Button>
          <Button
            type="button"
            size="sm"
            variant="primary"
            isPending={isSubmitting}
            isDisabled={isPreviewing}
            onPress={() => {
              void handleSubmit()
            }}
          >
            {mode === 'create' ? '创建数据源' : '保存修改'}
          </Button>
        </div>
      </Modal.Footer>
    </>
  )
}

export function DataSourceFormModal(props: DataSourceFormModalProps) {
  const { isOpen, mode, target, onClose } = props
  const contentKey = mode === 'edit' && target ? `edit-${target.id}-${String(target.version)}` : 'create'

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
          {isOpen ? <DataSourceFormModalContent key={contentKey} {...props} /> : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
