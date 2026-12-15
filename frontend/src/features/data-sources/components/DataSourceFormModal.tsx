import { Alert, Button, Input, Modal, TextArea } from '@heroui/react'
import { Database, PlugZap } from 'lucide-react'
import { useMemo, useRef, useState } from 'react'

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
import {
  CONNECTOR_AUTH_HEADER_MODE_OPTIONS,
  CONNECTOR_REMOTE_FILE_FORMAT_OPTIONS,
  DATA_SOURCE_DB_KIND_META,
  DATA_SOURCE_DB_KIND_OPTIONS,
  DATA_SOURCE_SSL_MODE_OPTIONS,
  DEFAULT_CONNECTOR_MAX_BYTES,
  DEFAULT_CONNECTOR_TIMEOUT_SECONDS,
  MAX_CONNECTOR_MAX_BYTES,
  MAX_CONNECTOR_TIMEOUT_SECONDS,
  MIN_CONNECTOR_MAX_BYTES,
  MIN_CONNECTOR_TIMEOUT_SECONDS,
  type ConnectorAuthHeaderMode,
  type RemoteFileFormat,
} from '@/features/data-sources/constants'
import {
  useCreateDataSourceZeroCache,
  usePreviewDataSourceConnectionZeroCache,
  useUpdateDataSourceZeroCache,
} from '@/features/data-sources/hooks'
import {
  extractDataSourceValidationFieldErrors,
  normalizeEndpointPath,
  parseAllowedTablesInput,
  readConnectorConfigFromItem,
  resolveDataSourceActionError,
  validateAllowedTablesCount,
  validateRecordsPath,
} from '@/features/data-sources/utils/data-source-helpers'
import { formatBytes, formatNumber } from '@/lib/format'

const CODE_REGEX = /^[a-z][a-z0-9_-]{1,31}$/
const SCHEMA_REGEX = /^[A-Za-z_][A-Za-z0-9_]{0,62}$/
const SSL_MODE_STRENGTH: Readonly<Record<DataSourceSslMode, number>> = {
  [DataSourceSslMode.disable]: 0,
  [DataSourceSslMode.prefer]: 1,
  [DataSourceSslMode.require]: 2,
}
const PG_TARGET_CHANGE_PASSWORD_REQUIRED_MESSAGE =
  '修改连接主机、端口、数据库名、账号或降低 SSL 模式时，必须重新输入数据库密码'
const EXTENDED_TARGET_CHANGE_PASSWORD_REQUIRED_MESSAGE =
  '修改连接主机、端口、数据库名、账号、接口路径、认证模式或降低 SSL 模式时，必须重新输入加密凭据以防重定向外泄'
const DEFAULT_CONNECTOR_PORTS = new Set([5432, 443, 8443])

const ALLOWED_ERROR_FIELDS = [
  'code',
  'name',
  'description',
  'db_kind',
  'host',
  'port',
  'database_name',
  'schema_name',
  'username',
  'password',
  'ssl_mode',
  'allowed_tables',
  'endpoint_path',
  'records_path',
  'file_format',
  'auth_header_mode',
  'query_timeout_seconds',
  'max_bytes',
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
  // 编辑时的跨字段校验只在连接目标仍有变化时生效，独立保留服务端字段错误。
  targetPassword?: string
  allowed_tables?: string
  endpoint_path?: string
  records_path?: string
  file_format?: string
  auth_header_mode?: string
  query_timeout_seconds?: string
  max_bytes?: string
}

function isDataSourceDbKind(value: string): value is DataSourceDbKind {
  return (
    value === DataSourceDbKind.postgresql ||
    value === DataSourceDbKind.http_json ||
    value === DataSourceDbKind.clickhouse_http ||
    value === DataSourceDbKind.remote_file_https
  )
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

  const initialConnectorConfig = useMemo(
    () => readConnectorConfigFromItem(mode === 'edit' ? target : null),
    [mode, target],
  )

  const [dbKind, setDbKind] = useState<DataSourceDbKind>(() =>
    mode === 'edit' && target ? target.db_kind : DataSourceDbKind.postgresql,
  )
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

  // 扩展只读连接器非密附加配置
  const [endpointPath, setEndpointPath] = useState(() => initialConnectorConfig.endpointPath)
  const [recordsPath, setRecordsPath] = useState(() => initialConnectorConfig.recordsPath)
  const [fileFormat, setFileFormat] = useState<RemoteFileFormat>(() => initialConnectorConfig.fileFormat)
  const [authHeaderMode, setAuthHeaderMode] = useState<ConnectorAuthHeaderMode>(
    () => initialConnectorConfig.authHeaderMode,
  )
  const [queryTimeoutSeconds, setQueryTimeoutSeconds] = useState<number | null>(
    () => initialConnectorConfig.queryTimeoutSeconds,
  )
  const [maxBytes, setMaxBytes] = useState<number | null>(() => initialConnectorConfig.maxBytes)

  const [saveFields, setSaveFields] = useState<FormFieldErrors>({})
  const [saveError, setSaveError] = useState<string | null>(null)
  const [previewError, setPreviewError] = useState<{ fields: FormFieldErrors; message?: string } | null>(null)
  const fieldErrors = { ...saveFields, ...previewError?.fields }
  const submitErrors = [...new Set([saveError, previewError?.message].filter((message) => message != null))]
  const [previewResult, setPreviewResult] = useState<DataSourceConnectionTestResponse | null>(null)

  const isExtendedKind = dbKind !== DataSourceDbKind.postgresql
  const kindMeta = DATA_SOURCE_DB_KIND_META[dbKind]
  const parsedTables = useMemo(
    () => parseAllowedTablesInput(allowedTablesText, { allowResourcePaths: kindMeta.allowResourcePaths }),
    [allowedTablesText, kindMeta.allowResourcePaths],
  )

  const requiresPasswordOnEdit = useMemo(() => {
    if (mode !== 'edit' || !target) {
      return false
    }
    const baseChanged =
      host.trim() !== target.host ||
      port !== target.port ||
      databaseName.trim() !== target.database_name ||
      username.trim() !== target.username ||
      SSL_MODE_STRENGTH[sslMode] < SSL_MODE_STRENGTH[target.ssl_mode]
    if (baseChanged) {
      return true
    }
    if (isExtendedKind) {
      const normalizedNextEndpoint = normalizeEndpointPath(endpointPath).normalized
      const normalizedPrevEndpoint = normalizeEndpointPath(initialConnectorConfig.endpointPath).normalized
      return (
        normalizedNextEndpoint !== normalizedPrevEndpoint || authHeaderMode !== initialConnectorConfig.authHeaderMode
      )
    }
    return false
  }, [
    authHeaderMode,
    databaseName,
    endpointPath,
    host,
    initialConnectorConfig.authHeaderMode,
    initialConnectorConfig.endpointPath,
    isExtendedKind,
    mode,
    port,
    sslMode,
    target,
    username,
  ])

  const isSubmitting = createMutation.isPending || updateMutation.isPending
  const isPreviewing = previewMutation.isPending

  const previewVersion = useRef(0)
  const invalidatePreview = () => {
    previewVersion.current += 1
    setPreviewResult(null)
    setPreviewError(null)
  }

  const handleDbKindChange = (next: string) => {
    if (!isDataSourceDbKind(next) || next === dbKind) {
      return
    }
    invalidatePreview()
    const nextMeta = DATA_SOURCE_DB_KIND_META[next]
    setDbKind(next)
    if (port === null || DEFAULT_CONNECTOR_PORTS.has(port)) {
      setPort(nextMeta.defaultPort)
    }
    if (next !== DataSourceDbKind.postgresql) {
      setSslMode(DataSourceSslMode.require)
      setAuthHeaderMode(nextMeta.defaultAuthHeaderMode)
    } else {
      setSslMode(DataSourceSslMode.prefer)
    }
    setSaveFields((prev) => ({
      ...prev,
      port: undefined,
      allowed_tables: undefined,
      endpoint_path: undefined,
      records_path: undefined,
      file_format: undefined,
      auth_header_mode: undefined,
      query_timeout_seconds: undefined,
      max_bytes: undefined,
    }))
  }

  const buildConnectorConfigPayload = (): Record<string, unknown> | undefined => {
    if (!isExtendedKind) {
      return undefined
    }
    const { normalized } = normalizeEndpointPath(endpointPath)
    const config: Record<string, unknown> = {
      endpoint_path: normalized,
      auth_header_mode: authHeaderMode,
      query_timeout_seconds: queryTimeoutSeconds ?? DEFAULT_CONNECTOR_TIMEOUT_SECONDS,
      max_bytes: maxBytes ?? DEFAULT_CONNECTOR_MAX_BYTES,
    }
    if (dbKind === DataSourceDbKind.http_json) {
      const cleanRecordsPath = recordsPath.trim()
      if (cleanRecordsPath) {
        config.records_path = cleanRecordsPath
      }
    }
    if (dbKind === DataSourceDbKind.remote_file_https) {
      config.file_format = fileFormat
    }
    return config
  }

  const connectionErrors = (): FormFieldErrors => {
    const errors: FormFieldErrors = {}
    const cleanHost = host.trim()
    const cleanDb = databaseName.trim()
    const cleanSchema = schemaName.trim()
    const cleanUser = username.trim()

    if (!cleanHost) {
      errors.host = isExtendedKind ? '请输入公网 HTTPS 主机域名' : '请输入数据库主机地址'
    } else if (cleanHost.length > 255) {
      errors.host = '主机地址长度不能超过 255 个字符'
    }

    if (port === null || !Number.isInteger(port) || port < 1 || port > 65535) {
      errors.port = '端口须为 1–65535 之间的整数'
    }

    if (!cleanDb) {
      errors.database_name = isExtendedKind ? '请输入数据库名或逻辑命名空间' : '请输入业务数据库名'
    } else if (cleanDb.length > 63) {
      errors.database_name = '数据库名长度不能超过 63 个字符'
    }

    if (!cleanSchema || !SCHEMA_REGEX.test(cleanSchema)) {
      errors.schema_name = 'Schema 须为合法 SQL 标识符（字母或下划线开头）'
    }

    if (!cleanUser) {
      errors.username = isExtendedKind ? '请输入只读访问账号或认证标识' : '请输入只读数据库账号'
    } else if (cleanUser.length > 63) {
      errors.username = '账号长度不能超过 63 个字符'
    }

    if (mode === 'create' && !password) {
      errors.password = isExtendedKind ? '请输入只读加密凭据（密码或令牌）' : '请输入只读数据库密码'
    } else if (mode === 'edit' && requiresPasswordOnEdit && !password.trim()) {
      errors.targetPassword = isExtendedKind
        ? EXTENDED_TARGET_CHANGE_PASSWORD_REQUIRED_MESSAGE
        : PG_TARGET_CHANGE_PASSWORD_REQUIRED_MESSAGE
    }

    if (isExtendedKind) {
      const endpointCheck = normalizeEndpointPath(endpointPath)
      if (endpointCheck.error) {
        errors.endpoint_path = endpointCheck.error
      }
      if (dbKind === DataSourceDbKind.http_json) {
        const recErr = validateRecordsPath(recordsPath)
        if (recErr) {
          errors.records_path = recErr
        }
      }
      if (
        queryTimeoutSeconds === null ||
        !Number.isInteger(queryTimeoutSeconds) ||
        queryTimeoutSeconds < MIN_CONNECTOR_TIMEOUT_SECONDS ||
        queryTimeoutSeconds > MAX_CONNECTOR_TIMEOUT_SECONDS
      ) {
        errors.query_timeout_seconds = `超时上限须为 ${String(MIN_CONNECTOR_TIMEOUT_SECONDS)}–${String(MAX_CONNECTOR_TIMEOUT_SECONDS)} 秒之间的整数`
      }
      if (
        maxBytes === null ||
        !Number.isInteger(maxBytes) ||
        maxBytes < MIN_CONNECTOR_MAX_BYTES ||
        maxBytes > MAX_CONNECTOR_MAX_BYTES
      ) {
        errors.max_bytes = `响应体积上限须为 ${formatNumber(MIN_CONNECTOR_MAX_BYTES)}–${formatNumber(MAX_CONNECTOR_MAX_BYTES)} 字节`
      }
    }

    return errors
  }

  const validateBeforeSubmit = (): boolean => {
    const errors = connectionErrors()
    const cleanCode = code.trim()
    const cleanName = name.trim()
    const cleanDesc = description.trim()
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

    if (parsedTables.invalidNames.length > 0) {
      errors.allowed_tables = kindMeta.allowResourcePaths
        ? `以下资源路径格式无效：${parsedTables.invalidNames.slice(0, 3).join('、')}`
        : `以下表名不是合法 SQL 标识符：${parsedTables.invalidNames.slice(0, 3).join('、')}`
    } else {
      const countErr = validateAllowedTablesCount(parsedTables.tables)
      if (countErr) {
        errors.allowed_tables = countErr
      }
    }

    setSaveFields(errors)
    return Object.keys(errors).length === 0
  }

  const handlePreviewConnection = async () => {
    invalidatePreview()
    const version = previewVersion.current
    const errors = connectionErrors()
    if (Object.keys(errors).length > 0) {
      setPreviewError({ fields: errors })
      return
    }
    const connectorConfig = buildConnectorConfigPayload()
    try {
      const res = await previewMutation.mutateAsync({
        data: {
          ...(mode === 'edit' && target && !password ? { data_source_id: target.id } : {}),
          db_kind: dbKind,
          host: host.trim(),
          port: port ?? kindMeta.defaultPort,
          database_name: databaseName.trim(),
          schema_name: schemaName.trim(),
          username: username.trim(),
          ...(password ? { password } : {}),
          ssl_mode: sslMode,
          ...(isExtendedKind ? { allowed_tables: parsedTables.tables } : {}),
          ...(connectorConfig ? { connector_config: connectorConfig } : {}),
        },
      })
      if (version === previewVersion.current && res.status === 200) {
        setPreviewResult(res.data)
      }
    } catch (error) {
      if (version !== previewVersion.current) return
      setPreviewError({
        fields: extractDataSourceValidationFieldErrors(error, ALLOWED_ERROR_FIELDS),
        message: resolveDataSourceActionError(error)?.message,
      })
    } finally {
      previewMutation.reset()
    }
  }

  const handleSubmit = async () => {
    setPreviewError(null)
    setSaveError(null)
    if (!validateBeforeSubmit()) {
      return
    }

    const connectorConfig = buildConnectorConfigPayload()

    try {
      if (mode === 'create') {
        const res = await createMutation.mutateAsync({
          data: {
            code: code.trim(),
            name: name.trim(),
            description: description.trim() || null,
            db_kind: dbKind,
            host: host.trim(),
            port: port ?? kindMeta.defaultPort,
            database_name: databaseName.trim(),
            schema_name: schemaName.trim(),
            username: username.trim(),
            password,
            ssl_mode: sslMode,
            allowed_tables: parsedTables.tables,
            ...(connectorConfig ? { connector_config: connectorConfig } : {}),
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
            port: port ?? kindMeta.defaultPort,
            database_name: databaseName.trim(),
            schema_name: schemaName.trim(),
            username: username.trim(),
            ...(password ? { password } : {}),
            ssl_mode: sslMode,
            allowed_tables: parsedTables.tables,
            ...(connectorConfig ? { connector_config: connectorConfig } : {}),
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
        setSaveFields((prev) => ({ ...prev, ...fieldMap }))
      }
      const resolved = resolveDataSourceActionError(error)
      if (resolved) {
        setSaveError(resolved.message)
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
        {submitErrors.length > 0 ? (
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>
                {submitErrors.map((message) => (
                  <span key={message} className="block">
                    {message}
                  </span>
                ))}
              </Alert.Description>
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

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
          <FormField
            htmlFor="ds-kind-select"
            label="连接器类型"
            required
            description={mode === 'edit' ? '创建后不可变更数据源类型' : '支持 PostgreSQL 与扩展 HTTPS 只读连接器'}
          >
            <ProSelect
              id="ds-kind-select"
              aria-label="数据源连接器类型"
              value={dbKind}
              options={DATA_SOURCE_DB_KIND_OPTIONS}
              disabled={mode === 'edit' || isSubmitting}
              onChange={handleDbKindChange}
            />
          </FormField>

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
                setSaveFields((prev) => ({ ...prev, code: undefined }))
              }}
            />
          </FormField>

          <FormField htmlFor="ds-name-input" label="数据源名称" required error={fieldErrors.name}>
            <Input
              id="ds-name-input"
              value={name}
              disabled={isSubmitting}
              placeholder={isExtendedKind ? '例如：外部行情只读 API' : '例如：销售业务数仓（只读）'}
              onChange={(event) => {
                setName(event.target.value)
                setSaveFields((prev) => ({ ...prev, name: undefined }))
              }}
            />
          </FormField>
        </div>

        {isExtendedKind ? (
          <Alert status="warning">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>扩展只读连接器安全底线</Alert.Title>
              <Alert.Description>
                强制 HTTPS 传输并禁用 3xx 重定向，自动拦截内网、环回与云元数据地址（防
                SSRF）；严禁在非密附加配置中写入密码、API Key
                或令牌，所有凭据一律经下方加密凭据字段保存；编辑修改主机、端口、接口路径或认证模式时须重新填写凭据以防重定向外泄。
              </Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
          <FormField
            htmlFor="ds-host-input"
            label={isExtendedKind ? 'HTTPS 主机域名' : 'PostgreSQL 主机地址'}
            required
            description={
              isExtendedKind
                ? '仅允许公网可达 HTTPS 域名或公网 IP，自动拦截内网与云元数据地址'
                : '仅支持业务只读库，系统自动拦截链路本地与云元数据地址'
            }
            error={fieldErrors.host}
          >
            <Input
              id="ds-host-input"
              value={host}
              disabled={isSubmitting}
              placeholder={
                dbKind === DataSourceDbKind.clickhouse_http
                  ? '例如：ch-ro.example.com'
                  : isExtendedKind
                    ? '例如：api.example.com'
                    : '例如：10.0.10.21 或 pg-ro.internal'
              }
              onChange={(event) => {
                invalidatePreview()
                setHost(event.target.value)
                setSaveFields((prev) => ({ ...prev, host: undefined }))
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
                invalidatePreview()
                setPort(next)
                setSaveFields((prev) => ({ ...prev, port: undefined }))
              }}
            />
          </FormField>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <FormField
            htmlFor="ds-database-input"
            label={
              dbKind === DataSourceDbKind.postgresql || dbKind === DataSourceDbKind.clickhouse_http
                ? '业务数据库名'
                : '业务数据库名 / 逻辑命名空间'
            }
            required
            description={
              isExtendedKind
                ? '用于标识目标库或逻辑数据域（ClickHouse 填只读库名，HTTP/文件可填业务域标识）'
                : '禁止指向本系统平台库或任何租户库'
            }
            error={fieldErrors.database_name}
          >
            <Input
              id="ds-database-input"
              value={databaseName}
              disabled={isSubmitting}
              placeholder={isExtendedKind ? '例如：analytics_api' : '例如：sales_analytics'}
              onChange={(event) => {
                invalidatePreview()
                setDatabaseName(event.target.value)
                setSaveFields((prev) => ({ ...prev, database_name: undefined }))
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
                invalidatePreview()
                setSchemaName(event.target.value)
                setSaveFields((prev) => ({ ...prev, schema_name: undefined }))
              }}
            />
          </FormField>
        </div>

        {isExtendedKind ? (
          <div className="flex flex-col gap-3 rounded-lg border border-separator bg-surface-secondary p-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-xs font-semibold text-foreground">
                扩展只读连接器非密配置（{kindMeta.badgeLabel}）
              </span>
              <ProChip tone={kindMeta.tone}>白名单非密字段</ProChip>
            </div>

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <FormField
                htmlFor="ds-endpoint-path-input"
                label="接口 / 目录路径（endpoint_path）"
                required
                description="必须以 / 开头，例如 /v1 或 /exports；修改路径时须重填下方凭据"
                error={fieldErrors.endpoint_path}
              >
                <Input
                  id="ds-endpoint-path-input"
                  className="font-mono"
                  value={endpointPath}
                  disabled={isSubmitting}
                  placeholder="/v1"
                  onChange={(event) => {
                    invalidatePreview()
                    setEndpointPath(event.target.value)
                    setSaveFields((prev) => ({ ...prev, endpoint_path: undefined }))
                  }}
                />
              </FormField>

              <FormField
                htmlFor="ds-auth-mode-select"
                label="认证头模式（auth_header_mode）"
                required
                description="凭据从下方加密密码字段注入，绝不写入非密配置"
                error={fieldErrors.auth_header_mode}
              >
                <ProSelect
                  id="ds-auth-mode-select"
                  aria-label="认证头模式"
                  value={authHeaderMode}
                  options={CONNECTOR_AUTH_HEADER_MODE_OPTIONS}
                  disabled={isSubmitting}
                  onChange={(next) => {
                    if (next === 'none' || next === 'bearer' || next === 'basic') {
                      invalidatePreview()
                      setAuthHeaderMode(next)
                      setSaveFields((prev) => ({ ...prev, auth_header_mode: undefined }))
                    }
                  }}
                />
              </FormField>
            </div>

            {dbKind === DataSourceDbKind.http_json ? (
              <FormField
                htmlFor="ds-records-path-input"
                label="JSON 记录数组路径（records_path）"
                description="可选点分路径（例如 data.items）；留空表示响应根部即为对象数组"
                error={fieldErrors.records_path}
              >
                <Input
                  id="ds-records-path-input"
                  className="font-mono"
                  value={recordsPath}
                  disabled={isSubmitting}
                  placeholder="例如：data.items"
                  onChange={(event) => {
                    invalidatePreview()
                    setRecordsPath(event.target.value)
                    setSaveFields((prev) => ({ ...prev, records_path: undefined }))
                  }}
                />
              </FormField>
            ) : null}

            {dbKind === DataSourceDbKind.remote_file_https ? (
              <FormField
                htmlFor="ds-file-format-select"
                label="远程文件格式（file_format）"
                required
                description="系统在纯内存中流式解析远程只读文件，绝不落盘"
                error={fieldErrors.file_format}
              >
                <ProSelect
                  id="ds-file-format-select"
                  aria-label="远程文件格式"
                  value={fileFormat}
                  options={CONNECTOR_REMOTE_FILE_FORMAT_OPTIONS}
                  disabled={isSubmitting}
                  onChange={(next) => {
                    if (next === 'csv' || next === 'parquet') {
                      invalidatePreview()
                      setFileFormat(next)
                      setSaveFields((prev) => ({ ...prev, file_format: undefined }))
                    }
                  }}
                />
              </FormField>
            ) : null}

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <FormField
                htmlFor="ds-timeout-input"
                label="查询超时上限（秒）"
                required
                description={`单次只读请求超时硬上限（${String(MIN_CONNECTOR_TIMEOUT_SECONDS)}–${String(MAX_CONNECTOR_TIMEOUT_SECONDS)} 秒）`}
                error={fieldErrors.query_timeout_seconds}
              >
                <ProNumberInput
                  id="ds-timeout-input"
                  aria-label="查询超时上限（秒）"
                  value={queryTimeoutSeconds}
                  min={MIN_CONNECTOR_TIMEOUT_SECONDS}
                  max={MAX_CONNECTOR_TIMEOUT_SECONDS}
                  step={1}
                  disabled={isSubmitting}
                  isInvalid={Boolean(fieldErrors.query_timeout_seconds)}
                  onChange={(next) => {
                    invalidatePreview()
                    setQueryTimeoutSeconds(next)
                    setSaveFields((prev) => ({ ...prev, query_timeout_seconds: undefined }))
                  }}
                />
              </FormField>

              <FormField
                htmlFor="ds-max-bytes-input"
                label="响应体积上限（字节）"
                required
                description={`当前上限：${formatBytes(maxBytes)}（允许 ${formatBytes(MIN_CONNECTOR_MAX_BYTES)} – ${formatBytes(MAX_CONNECTOR_MAX_BYTES)}）`}
                error={fieldErrors.max_bytes}
              >
                <ProNumberInput
                  id="ds-max-bytes-input"
                  aria-label="响应体积上限（字节）"
                  value={maxBytes}
                  min={MIN_CONNECTOR_MAX_BYTES}
                  max={MAX_CONNECTOR_MAX_BYTES}
                  step={1024 * 1024}
                  disabled={isSubmitting}
                  isInvalid={Boolean(fieldErrors.max_bytes)}
                  onChange={(next) => {
                    invalidatePreview()
                    setMaxBytes(next)
                    setSaveFields((prev) => ({ ...prev, max_bytes: undefined }))
                  }}
                />
              </FormField>
            </div>
          </div>
        ) : null}

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
          <FormField htmlFor="ds-username-input" label="只读账号" required error={fieldErrors.username}>
            <Input
              id="ds-username-input"
              value={username}
              disabled={isSubmitting}
              placeholder={isExtendedKind ? '例如：readonly_client' : '例如：analytics_ro'}
              onChange={(event) => {
                invalidatePreview()
                setUsername(event.target.value)
                setSaveFields((prev) => ({ ...prev, username: undefined }))
              }}
            />
          </FormField>

          <FormField
            htmlFor="ds-password-input"
            label={isExtendedKind ? '只读加密凭据（密码 / 令牌）' : '只读密码'}
            required={mode === 'create' || requiresPasswordOnEdit}
            description={
              mode === 'edit' && target
                ? requiresPasswordOnEdit
                  ? isExtendedKind
                    ? '已修改连接主机、端口、接口路径、认证模式或降低 SSL 模式，请重新输入凭据以防重定向外泄'
                    : '已修改连接目标或降低 SSL 模式，请重新输入数据库密码以防凭据泄露'
                  : `留空保留原加密密码（${target.password_masked}）`
                : isExtendedKind
                  ? '服务端 AES-256-GCM 加密存库（Bearer 模式下填令牌，none 模式可填占位值）'
                  : '服务端以 AES-256-GCM 加密存库'
            }
            error={(requiresPasswordOnEdit && fieldErrors.targetPassword) || fieldErrors.password}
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
                    ? '请重新输入只读账号凭据'
                    : '留空表示不修改凭据'
                  : isExtendedKind
                    ? '请输入只读密码或 Bearer 令牌'
                    : '请输入只读账号密码'
              }
              onChange={(event) => {
                invalidatePreview()
                setPassword(event.target.value)
                setSaveFields((prev) => ({ ...prev, password: undefined, targetPassword: undefined }))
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
                  invalidatePreview()
                  setSslMode(next)
                }
              }}
            />
          </FormField>
        </div>

        <FormField
          htmlFor="ds-allowed-tables-input"
          label={kindMeta.allowResourcePaths ? '允许访问的白名单资源路径' : '允许访问的白名单表'}
          description={
            kindMeta.allowResourcePaths
              ? '每行一个相对资源路径或用逗号分隔（例如 orders.json 或 reports/sales.csv），仅限白名单路径可读取。'
              : '每行一个表名或用逗号分隔。数据集取数和表结构探测仅限白名单内的表。'
          }
          error={fieldErrors.allowed_tables}
        >
          <TextArea
            id="ds-allowed-tables-input"
            rows={3}
            value={allowedTablesText}
            disabled={isSubmitting}
            placeholder={
              dbKind === DataSourceDbKind.http_json
                ? 'orders.json\nmetrics/monthly'
                : dbKind === DataSourceDbKind.remote_file_https
                  ? 'sales_2026.csv\nwarehouse/summary.parquet'
                  : 'monthly_sales_metrics\nemployee_targets'
            }
            onChange={(event) => {
              invalidatePreview()
              setAllowedTablesText(event.target.value)
              setSaveFields((prev) => ({ ...prev, allowed_tables: undefined }))
            }}
          />
          {parsedTables.tables.length > 0 ? (
            <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
              <span className="text-xs text-muted">
                已识别{' '}
                <span className="font-medium text-foreground tabular-nums">
                  {formatNumber(parsedTables.tables.length)}
                </span>{' '}
                {kindMeta.allowResourcePaths ? '条路径：' : '张表：'}
              </span>
              {parsedTables.tables.slice(0, 8).map((tbl) => (
                <ProChip key={tbl} tone="accent">
                  {tbl}
                </ProChip>
              ))}
              {parsedTables.tables.length > 8 ? (
                <span className="text-xs text-muted tabular-nums">
                  等共 {formatNumber(parsedTables.tables.length)} 项
                </span>
              ) : null}
            </div>
          ) : null}
        </FormField>

        <FormField
          htmlFor="ds-description-input"
          label="用途说明"
          description="可选，最多 200 字，说明该只读数据源对应的业务系统与分析用途"
          error={fieldErrors.description}
        >
          <TextArea
            id="ds-description-input"
            rows={2}
            value={description}
            disabled={isSubmitting}
            placeholder="例如：用于分析销售订单、开票与回款情况"
            onChange={(event) => {
              setDescription(event.target.value)
              setSaveFields((prev) => ({ ...prev, description: undefined }))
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
