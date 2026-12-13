import {
  DataSourceDbKind,
  DataSourceSslMode,
  DataSourceStatus,
  SessionType,
  type CurrentSessionResponse,
  type DataSourceItem,
  type DataSourceTablesResponse,
} from '@/api/generated/model'

export const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const DEPT_ROOT_ID = '00000000-0000-4000-8000-000000000201'
export const DS_ID = '00000000-0000-4000-8000-000000000901'

export function makeSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000010',
      username: 'admin_alpha',
      display_name: '张明',
      email: 'admin@alpha.example.com',
    },
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '阿尔法集团' },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000301',
      employee_no: 'EMP001',
      display_name: '张明',
      primary_department: { department_id: DEPT_ROOT_ID, name: '阿尔法集团' },
    },
    menus: [{ key: 'tenant.analysis.data_sources', title: '数据源', path: '/analysis/data-sources' }],
    permissions,
  }
}

export function makeDataSourceItem(overrides?: Partial<DataSourceItem>): DataSourceItem {
  return {
    id: DS_ID,
    code: 'sales_dw',
    name: '销售业务数仓（只读）',
    description: '用于分析订单与回款数据',
    db_kind: DataSourceDbKind.postgresql,
    host: '10.0.10.21',
    port: 5432,
    database_name: 'sales_analytics',
    schema_name: 'public',
    username: 'analytics_ro',
    password_masked: '••••••••9012',
    password_last4: '9012',
    ssl_mode: DataSourceSslMode.prefer,
    allowed_tables: ['monthly_sales', 'monthly_collections'],
    status: DataSourceStatus.enabled,
    last_tested_at: '2026-12-10T02:00:00Z',
    last_test_ok: true,
    last_test_message: '只读连接测试成功（PostgreSQL 18.6）',
    version: 1,
    created_by_employee_id: '00000000-0000-4000-8000-000000000301',
    created_at: '2026-12-09T08:00:00Z',
    updated_at: '2026-12-10T02:00:00Z',
    ...overrides,
  }
}

export function makeTablesResponse(): DataSourceTablesResponse {
  return {
    data_source_id: DS_ID,
    schema_name: 'public',
    allowed_tables: ['monthly_sales'],
    tables: [
      {
        table_name: 'monthly_sales',
        exists_in_schema: true,
        columns: [
          {
            column_name: 'employee_no',
            data_type: 'character varying',
            udt_name: 'varchar',
            is_nullable: false,
            ordinal_position: 1,
          },
          {
            column_name: 'sales_actual',
            data_type: 'double precision',
            udt_name: 'float8',
            is_nullable: false,
            ordinal_position: 2,
          },
        ],
      },
    ],
  }
}
