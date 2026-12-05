// 由 scripts/gen-msw.ts 从 backend/openapi.json 的契约样例生成，禁止手改
import { http, HttpResponse } from 'msw'

export const responseExamples = {
  "abandonTenantProvisioning": {
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "租户不存在",
      "detail": null
    },
    "409": {
      "code": "TENANT_STATE_CONFLICT",
      "message": "仅开通中或开通失败状态的租户允许放弃开通",
      "detail": {
        "status": "ready"
      }
    }
  },
  "changePassword": {
    "200": {
      "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJzdiI6Mn0.signature",
      "expires_in": 900,
      "session_type": "pending_tenant",
      "session_version": 2,
      "tenant_id": null,
      "next_step": "tenant_selection"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "当前密码错误",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "current_password"
            ],
            "code": "invalid_current_password",
            "message": "当前密码错误"
          }
        ]
      }
    }
  },
  "createDepartment": {
    "201": {
      "department_id": "00000000-0000-4000-8000-000000000203",
      "name": "销售一部",
      "sort_order": 0,
      "dingtalk_dept_id": null,
      "employee_count": 0,
      "version": 1
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "上级部门不存在",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "同一上级部门下已存在同名部门",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "name"
            ],
            "code": "duplicate_department_name",
            "message": "同一上级部门下已存在同名部门"
          }
        ]
      }
    }
  },
  "createDictionaryItem": {
    "201": {
      "item_id": "22222222-2222-4222-8222-222222222222",
      "value": "active",
      "label": "正常",
      "color": "success",
      "status": "enabled",
      "remark": null,
      "builtin": true,
      "sort_order": 1,
      "version": 1
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号缺少访问该资源所需的权限",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "指定的字典对象不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "字典类型已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "内置字典类型不允许修改或删除",
      "detail": {
        "fields": [
          {
            "loc": [
              "path"
            ],
            "code": "builtin_readonly",
            "message": "内置字典类型不允许修改或删除"
          }
        ]
      }
    }
  },
  "createDictionaryType": {
    "201": {
      "type_id": "11111111-1111-4111-8111-111111111111",
      "code": "member_status",
      "name": "成员状态",
      "description": "租户成员在工作区内的启用与停用状态",
      "status": "enabled",
      "builtin": true,
      "sort_order": 1,
      "item_count": 1,
      "updated_at": "2026-04-12T08:00:00Z",
      "version": 1,
      "items": [
        {
          "item_id": "22222222-2222-4222-8222-222222222222",
          "value": "active",
          "label": "正常",
          "color": "success",
          "status": "enabled",
          "remark": null,
          "builtin": true,
          "sort_order": 1,
          "version": 1
        }
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号缺少访问该资源所需的权限",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "字典类型编码或名称已存在",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "code"
            ],
            "code": "code_taken",
            "message": "字典类型编码「order_status」已存在"
          }
        ]
      }
    }
  },
  "createEmployee": {
    "201": {
      "employee_id": "00000000-0000-4000-8000-000000000301",
      "employee_no": "E1001",
      "display_name": "员工甲一",
      "username": "zhang_r1",
      "email": "zhang_r1@example.com",
      "phone": "13800138001",
      "phone_level": "plain",
      "primary_department": {
        "department_id": "00000000-0000-4000-8000-000000000203",
        "name": "销售一部"
      },
      "part_time_departments": [],
      "position": "客户经理",
      "roles": [],
      "member_status": "active",
      "last_login_at": null,
      "allowed_actions": [
        "edit",
        "transfer",
        "update_status"
      ],
      "role_assignments": [],
      "version": 1,
      "initial_password": "Sample#InitPassword1"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PLAN_LIMIT_EXCEEDED",
      "message": "本租户成员数已达到套餐用户数上限，请联系平台管理员",
      "detail": {
        "quota": "max_users",
        "limit": 50,
        "current": 50
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "工号已被其他员工使用",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "employee_no"
            ],
            "code": "duplicate_employee_no",
            "message": "工号已被其他员工使用"
          }
        ]
      }
    }
  },
  "createEmployeeExport": {
    "201": {
      "export_id": "00000000-0000-4000-8000-000000000601",
      "scope": "all_filtered",
      "status": "ready",
      "row_count": 1,
      "file_name": "员工列表_20261205_100005.xlsx",
      "created_at": "2026-12-04T09:30:00Z",
      "finished_at": "2026-12-05T10:00:05Z",
      "expires_at": "2026-12-12T10:00:05Z",
      "error_message": null
    },
    "202": {
      "export_id": "00000000-0000-4000-8000-000000000601",
      "scope": "all_filtered",
      "status": "queued",
      "row_count": 2500,
      "file_name": null,
      "created_at": "2026-12-04T09:30:00Z",
      "finished_at": null,
      "expires_at": null,
      "error_message": null
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "422": {
      "code": "EXPORT_ROW_LIMIT_EXCEEDED",
      "message": "符合条件的记录共 120000 行，超过单次导出上限 100000 行，请缩小筛选条件后重试",
      "detail": {
        "row_count": 120000,
        "limit": 100000
      }
    }
  },
  "createPlan": {
    "201": {
      "plan_id": "00000000-0000-4000-8000-000000000101",
      "code": "basic",
      "name": "基础套餐",
      "status": "enabled",
      "permission_count": 0,
      "quotas": {
        "max_users": 200,
        "storage_quota_gb": 10,
        "max_concurrent_tasks": 5,
        "ai_monthly_token_quota": 5000000,
        "ai_requests_per_user_per_minute": 10
      },
      "tenant_count": 0,
      "updated_at": "2026-12-04T12:00:00Z",
      "permission_codes": [],
      "version": 1
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "套餐编码「basic」已存在",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "code"
            ],
            "code": "duplicate_plan_code",
            "message": "套餐编码已存在"
          }
        ]
      }
    }
  },
  "createRole": {
    "201": {
      "role_id": "00000000-0000-4000-8000-000000000402",
      "code": "dept_manager",
      "name": "部门经理",
      "builtin": false,
      "parent_role": null,
      "data_scope_type": "department_and_below",
      "permission_count": 3,
      "assignment_count": 0,
      "has_deprecated_permissions": false,
      "updated_at": "2026-12-05T10:00:00Z",
      "description": "负责本部门及下级部门日常人员查看、编辑与导出",
      "permission_codes": [
        "user:employee:edit",
        "user:employee:export",
        "user:employee:read"
      ],
      "data_scope": {
        "type": "department_and_below",
        "department_ids": []
      },
      "field_policies": [
        {
          "field_key": "user.employee.phone",
          "level": "plain"
        }
      ],
      "version": 1
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "角色编码「dept_manager」已存在",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "code"
            ],
            "code": "duplicate_role_code",
            "message": "角色编码「dept_manager」已存在"
          }
        ]
      }
    }
  },
  "createRoleAssignment": {
    "201": {
      "assignment_id": "00000000-0000-4000-8000-000000000403",
      "employee_id": "00000000-0000-4000-8000-000000000301",
      "role": {
        "role_id": "00000000-0000-4000-8000-000000000402",
        "code": "dept_manager",
        "name": "部门经理"
      },
      "department": {
        "department_id": "00000000-0000-4000-8000-000000000203",
        "name": "销售一部"
      },
      "created_at": "2026-12-05T10:00:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "APPROVAL_REQUIRED",
      "message": "该操作属于高危操作，需经高危审批",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "员工不存在",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "该员工在此部门域已持有该角色，请勿重复分配",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "role_id"
            ],
            "code": "duplicate_role_assignment",
            "message": "该员工在此部门域已持有该角色，请勿重复分配"
          }
        ]
      }
    }
  },
  "createTenant": {
    "202": {
      "tenant": {
        "tenant_id": "00000000-0000-4000-8000-000000000201",
        "code": "alpha",
        "name": "阿尔法事业部",
        "plan": {
          "plan_id": "00000000-0000-4000-8000-000000000101",
          "code": "basic",
          "name": "基础套餐"
        },
        "status": "provisioning",
        "schema_revision": null,
        "provisioning": {
          "completed_steps": 0,
          "total_steps": 6
        },
        "expires_at": "2027-12-04T12:00:00Z",
        "created_at": "2026-12-04T12:00:00Z"
      },
      "provisioning": {
        "task_id": "00000000-0000-4000-8000-000000000401",
        "status": "provisioning",
        "steps": [
          {
            "step": 1,
            "key": "create_database",
            "title": "创建租户数据库",
            "status": "pending",
            "attempts": 0,
            "started_at": null,
            "finished_at": null,
            "error_message": null
          },
          {
            "step": 2,
            "key": "migrate_database",
            "title": "执行租户库迁移",
            "status": "pending",
            "attempts": 0,
            "started_at": null,
            "finished_at": null,
            "error_message": null
          },
          {
            "step": 3,
            "key": "initialize_tenant",
            "title": "初始化租户数据",
            "status": "pending",
            "attempts": 0,
            "started_at": null,
            "finished_at": null,
            "error_message": null
          },
          {
            "step": 4,
            "key": "initial_admin_account",
            "title": "准备初始租户管理员账号",
            "status": "pending",
            "attempts": 0,
            "started_at": null,
            "finished_at": null,
            "error_message": null
          },
          {
            "step": 5,
            "key": "membership",
            "title": "建立租户成员关系与员工资料",
            "status": "pending",
            "attempts": 0,
            "started_at": null,
            "finished_at": null,
            "error_message": null
          },
          {
            "step": 6,
            "key": "mark_ready",
            "title": "标记租户已就绪",
            "status": "pending",
            "attempts": 0,
            "started_at": null,
            "finished_at": null,
            "error_message": null
          }
        ]
      },
      "initial_admin_password": "SampleInit#2026Pass"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "租户编码「alpha」已存在",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "code"
            ],
            "code": "duplicate_tenant_code",
            "message": "租户编码已存在"
          }
        ]
      }
    }
  },
  "deleteDepartment": {
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "部门不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_IN_USE",
      "message": "部门仍被引用，不能删除",
      "detail": {
        "references": {
          "child_departments": 1,
          "primary_employees": 2,
          "part_time_employees": 0,
          "role_assignments": 1,
          "deny_rules": 0,
          "role_scope_departments": 0
        }
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "根部门不能删除",
      "detail": {
        "fields": [
          {
            "loc": [
              "path",
              "department_id"
            ],
            "code": "root_department_immutable",
            "message": "根部门不能删除"
          }
        ]
      }
    }
  },
  "deleteDictionaryItem": {
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号缺少访问该资源所需的权限",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "指定的字典对象不存在",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "内置字典类型不允许修改或删除",
      "detail": {
        "fields": [
          {
            "loc": [
              "path"
            ],
            "code": "builtin_readonly",
            "message": "内置字典类型不允许修改或删除"
          }
        ]
      }
    }
  },
  "deleteDictionaryType": {
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号缺少访问该资源所需的权限",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "指定的字典对象不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_IN_USE",
      "message": "该字典类型下仍有 2 个字典项，请先清空后再删除",
      "detail": {
        "references": {
          "items": 2
        }
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "内置字典类型不允许修改或删除",
      "detail": {
        "fields": [
          {
            "loc": [
              "path"
            ],
            "code": "builtin_readonly",
            "message": "内置字典类型不允许修改或删除"
          }
        ]
      }
    }
  },
  "deleteRole": {
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "角色不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_IN_USE",
      "message": "角色仍被成员分配或下级角色引用，不能删除",
      "detail": {
        "references": {
          "role_assignments": 2,
          "child_roles": 1
        }
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "系统内置角色不可删除",
      "detail": {
        "fields": [
          {
            "loc": [
              "path",
              "role_id"
            ],
            "code": "builtin_role_immutable",
            "message": "系统内置角色不可删除"
          }
        ]
      }
    }
  },
  "deleteRoleAssignment": {
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "角色分配记录不存在",
      "detail": null
    },
    "409": {
      "code": "LAST_TENANT_ADMIN",
      "message": "操作会导致本租户没有可用租户管理员，请至少保留一名可用租户管理员",
      "detail": null
    }
  },
  "disableEmployee": {
    "200": {
      "employee_id": "00000000-0000-4000-8000-000000000301",
      "employee_no": "R1",
      "display_name": "员工甲一",
      "username": "zhang_r1",
      "email": "zhang_r1@example.com",
      "phone": "13800138001",
      "phone_level": "plain",
      "primary_department": {
        "department_id": "00000000-0000-4000-8000-000000000203",
        "name": "销售一部"
      },
      "part_time_departments": [],
      "position": "客户经理",
      "roles": [
        {
          "role_id": "00000000-0000-4000-8000-000000000402",
          "name": "普通成员"
        }
      ],
      "member_status": "disabled",
      "last_login_at": "2026-12-04T09:30:00Z",
      "allowed_actions": [
        "edit",
        "transfer",
        "update_status"
      ]
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "员工不存在",
      "detail": null
    },
    "409": {
      "code": "LAST_TENANT_ADMIN",
      "message": "操作会导致本租户没有可用租户管理员，请至少保留一名可用租户管理员",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "不能停用本人在本租户的成员关系",
      "detail": {
        "fields": [
          {
            "loc": [
              "path",
              "employee_id"
            ],
            "code": "cannot_disable_self",
            "message": "不能停用本人在本租户的成员关系"
          }
        ]
      }
    }
  },
  "disableTenant": {
    "200": {
      "tenant_id": "00000000-0000-4000-8000-000000000201",
      "code": "alpha",
      "name": "阿尔法事业部",
      "plan": {
        "plan_id": "00000000-0000-4000-8000-000000000101",
        "code": "basic",
        "name": "基础套餐"
      },
      "status": "disabled",
      "schema_revision": "9c3a7e12d4b0",
      "provisioning": {
        "completed_steps": 6,
        "total_steps": 6
      },
      "expires_at": "2027-12-04T12:00:00Z",
      "created_at": "2026-12-04T12:00:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "租户不存在",
      "detail": null
    },
    "409": {
      "code": "TENANT_STATE_CONFLICT",
      "message": "租户尚未完成开通，当前状态不允许停用",
      "detail": {
        "status": "provisioning"
      }
    }
  },
  "downloadEmployeeExport": {
    "200": "UEsDBBQAAAAIAAAAIQAAAAAAAAAAAAAAAAAJAAAAdGVzdC54bHN4UEsFBgAAAAABAAEAOwAAADcAAAAAAA==",
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "导出任务不存在",
      "detail": null
    },
    "409": {
      "code": "EXPORT_STALE",
      "message": "您的访问或导出权限已变化，旧导出文件不可下载，请按当前权限重新生成",
      "detail": {
        "reason": "authorization_changed"
      }
    }
  },
  "enableEmployee": {
    "200": {
      "employee_id": "00000000-0000-4000-8000-000000000301",
      "employee_no": "R1",
      "display_name": "员工甲一",
      "username": "zhang_r1",
      "email": "zhang_r1@example.com",
      "phone": "13800138001",
      "phone_level": "plain",
      "primary_department": {
        "department_id": "00000000-0000-4000-8000-000000000203",
        "name": "销售一部"
      },
      "part_time_departments": [],
      "position": "客户经理",
      "roles": [
        {
          "role_id": "00000000-0000-4000-8000-000000000402",
          "name": "普通成员"
        }
      ],
      "member_status": "active",
      "last_login_at": "2026-12-04T09:30:00Z",
      "allowed_actions": [
        "edit",
        "transfer"
      ]
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PLAN_LIMIT_EXCEEDED",
      "message": "本租户成员数已达到套餐用户数上限，请联系平台管理员",
      "detail": {
        "quota": "max_users",
        "limit": 50,
        "current": 50
      }
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "员工不存在",
      "detail": null
    }
  },
  "enableTenant": {
    "200": {
      "tenant_id": "00000000-0000-4000-8000-000000000201",
      "code": "alpha",
      "name": "阿尔法事业部",
      "plan": {
        "plan_id": "00000000-0000-4000-8000-000000000101",
        "code": "basic",
        "name": "基础套餐"
      },
      "status": "ready",
      "schema_revision": "9c3a7e12d4b0",
      "provisioning": {
        "completed_steps": 6,
        "total_steps": 6
      },
      "expires_at": "2027-12-04T12:00:00Z",
      "created_at": "2026-12-04T12:00:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "租户不存在",
      "detail": null
    },
    "409": {
      "code": "TENANT_STATE_CONFLICT",
      "message": "租户尚未完成开通，当前状态不允许启用",
      "detail": {
        "status": "failed"
      }
    }
  },
  "enterPlatform": {
    "200": {
      "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJzdiI6M30.signature",
      "expires_in": 900,
      "session_type": "platform",
      "session_version": 3,
      "tenant_id": null
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号不具备可用的平台管理员身份",
      "detail": null
    }
  },
  "enterTenant": {
    "200": {
      "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJzdiI6NH0.signature",
      "expires_in": 900,
      "session_type": "tenant",
      "session_version": 4,
      "tenant_id": "00000000-0000-4000-8000-000000000101"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "503": {
      "code": "TENANT_MAINTENANCE",
      "message": "租户正在维护中，请稍后再试",
      "detail": null
    }
  },
  "exportPlatformAuditLogs": {
    "200": "UEsFBgAAAAAAAAAAAAAAAAAAAAAAAA==",
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "422": {
      "code": "EXPORT_ROW_LIMIT_EXCEEDED",
      "message": "符合条件的审计记录共 12000 行，超过单次导出上限 10000 行，请缩小筛选范围后重试",
      "detail": {
        "row_count": 12000,
        "limit": 10000
      }
    }
  },
  "exportTenantAuditEvents": {
    "200": "UEsFBgAAAAAAAAAAAAAAAAAAAAAAAA==",
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "422": {
      "code": "EXPORT_ROW_LIMIT_EXCEEDED",
      "message": "符合条件的审计记录共 12000 行，超过单次导出上限 10000 行，请缩小筛选范围后重试",
      "detail": {
        "row_count": 12000,
        "limit": 10000
      }
    }
  },
  "forcePlatformAdminLogout": {
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "TENANT_SELECTION_REQUIRED",
      "message": "请先进入平台管理工作区",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "未找到指定的平台管理员",
      "detail": null
    },
    "409": {
      "code": "LAST_PLATFORM_ADMIN",
      "message": "至少需保留一名可用平台管理员，无法执行该操作",
      "detail": null
    }
  },
  "getCurrentSession": {
    "200": {
      "session_type": "pending_tenant",
      "session_version": 1,
      "password_change_required": true,
      "can_enter_platform": true,
      "account": {
        "account_id": "00000000-0000-4000-8000-000000000001",
        "username": "admin",
        "display_name": "平台管理员",
        "email": "admin@example.com"
      },
      "tenant": null,
      "employee": null,
      "menus": [],
      "permissions": [],
      "display": null
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    }
  },
  "getDepartmentTree": {
    "200": {
      "root": {
        "department_id": "00000000-0000-4000-8000-000000000201",
        "name": "华东医药集团",
        "sort_order": 0,
        "dingtalk_dept_id": null,
        "employee_count": 1,
        "version": 1,
        "children": [
          {
            "department_id": "00000000-0000-4000-8000-000000000202",
            "name": "华东大区",
            "sort_order": 10,
            "dingtalk_dept_id": "dt_east_01",
            "employee_count": 2,
            "version": 1,
            "children": [
              {
                "department_id": "00000000-0000-4000-8000-000000000203",
                "name": "销售一部",
                "sort_order": 0,
                "dingtalk_dept_id": null,
                "employee_count": 5,
                "version": 1,
                "children": []
              }
            ]
          }
        ]
      }
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    }
  },
  "getDictionaryType": {
    "200": {
      "type_id": "11111111-1111-4111-8111-111111111111",
      "code": "member_status",
      "name": "成员状态",
      "description": "租户成员在工作区内的启用与停用状态",
      "status": "enabled",
      "builtin": true,
      "sort_order": 1,
      "item_count": 1,
      "updated_at": "2026-04-12T08:00:00Z",
      "version": 1,
      "items": [
        {
          "item_id": "22222222-2222-4222-8222-222222222222",
          "value": "active",
          "label": "正常",
          "color": "success",
          "status": "enabled",
          "remark": null,
          "builtin": true,
          "sort_order": 1,
          "version": 1
        }
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号缺少访问该资源所需的权限",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "指定的字典对象不存在",
      "detail": null
    }
  },
  "getEmployee": {
    "200": {
      "employee_id": "00000000-0000-4000-8000-000000000301",
      "employee_no": "R1",
      "display_name": "员工甲一",
      "username": "zhang_r1",
      "email": "zhang_r1@example.com",
      "phone": "13800138001",
      "phone_level": "plain",
      "primary_department": {
        "department_id": "00000000-0000-4000-8000-000000000203",
        "name": "销售一部"
      },
      "part_time_departments": [],
      "position": "客户经理",
      "roles": [
        {
          "role_id": "00000000-0000-4000-8000-000000000402",
          "name": "普通成员"
        }
      ],
      "member_status": "active",
      "last_login_at": "2026-12-04T09:30:00Z",
      "allowed_actions": [
        "edit",
        "transfer"
      ],
      "role_assignments": [
        {
          "assignment_id": "00000000-0000-4000-8000-000000000501",
          "role": {
            "role_id": "00000000-0000-4000-8000-000000000402",
            "name": "普通成员"
          },
          "department": {
            "department_id": "00000000-0000-4000-8000-000000000203",
            "name": "销售一部"
          }
        }
      ],
      "version": 1
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "员工不存在",
      "detail": null
    }
  },
  "getEmployeeExport": {
    "200": {
      "export_id": "00000000-0000-4000-8000-000000000601",
      "scope": "all_filtered",
      "status": "ready",
      "row_count": 1,
      "file_name": "员工列表_20261205_100005.xlsx",
      "created_at": "2026-12-04T09:30:00Z",
      "finished_at": "2026-12-05T10:00:05Z",
      "expires_at": "2026-12-12T10:00:05Z",
      "error_message": null
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "导出任务不存在",
      "detail": null
    }
  },
  "getHealth": {
    "200": {
      "status": "ok"
    }
  },
  "getMyProfile": {
    "200": {
      "account": {
        "account_id": "11111111-1111-4111-8111-111111111111",
        "username": "zhangsan",
        "display_name": "张三",
        "email": "zhangsan@example.com",
        "last_login_at": "2026-04-12T08:00:00Z",
        "password_changed_at": "2026-04-12T08:00:00Z",
        "created_at": "2026-04-12T08:00:00Z",
        "is_platform_admin": false
      },
      "workspace": {
        "session_type": "tenant",
        "tenant": {
          "code": "demo_corp",
          "name": "示例科技"
        }
      },
      "employee": {
        "employee_no": "E0001",
        "display_name": "张三",
        "primary_department": {
          "department_id": "22222222-2222-4222-8222-222222222222",
          "name": "华东销售部"
        },
        "part_time_departments": [],
        "position": "高级数据分析师",
        "phone": "13800138000",
        "role_assignments": [
          {
            "role_id": "33333333-3333-4333-8333-333333333333",
            "role_name": "部门主管",
            "department_id": "22222222-2222-4222-8222-222222222222",
            "department_name": "华东销售部"
          }
        ]
      }
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "登录凭据缺失或已失效，请重新登录",
      "detail": null
    },
    "403": {
      "code": "PASSWORD_CHANGE_REQUIRED",
      "message": "请先修改初始密码后再继续操作",
      "detail": null
    }
  },
  "getMyTask": {
    "200": {
      "task_id": "00000000-0000-4000-8000-000000000801",
      "kind": "exports.generate",
      "kind_label": "数据导出",
      "title": "导出员工列表",
      "status": "succeeded",
      "progress": {
        "done": 120,
        "total": 120,
        "percent": 100
      },
      "stage_label": "导出已完成",
      "error_message": null,
      "retryable": false,
      "retry_operation": null,
      "result_action": {
        "type": "download_export",
        "subject_id": "00000000-0000-4000-8000-000000000801"
      },
      "subject_type": "export_job",
      "subject_id": "00000000-0000-4000-8000-000000000801",
      "initiator": {
        "account_id": "00000000-0000-4000-8000-000000000101",
        "display_name": "管理员"
      },
      "run_no": 1,
      "attempts": 1,
      "state_version": 3,
      "created_at": "2026-12-05T10:00:00Z",
      "started_at": "2026-12-05T10:00:00Z",
      "finished_at": "2026-12-05T10:00:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "任务不存在",
      "detail": null
    }
  },
  "getPlan": {
    "200": {
      "plan_id": "00000000-0000-4000-8000-000000000101",
      "code": "basic",
      "name": "基础套餐",
      "status": "enabled",
      "permission_count": 0,
      "quotas": {
        "max_users": 200,
        "storage_quota_gb": 10,
        "max_concurrent_tasks": 5,
        "ai_monthly_token_quota": 5000000,
        "ai_requests_per_user_per_minute": 10
      },
      "tenant_count": 2,
      "updated_at": "2026-12-04T12:00:00Z",
      "permission_codes": [],
      "version": 1
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "功能套餐不存在",
      "detail": null
    }
  },
  "getPlatformSettings": {
    "200": {
      "config_version": 2,
      "categories": [
        {
          "key": "session",
          "title": "会话",
          "order": 20
        },
        {
          "key": "monitoring",
          "title": "错误监控",
          "order": 70
        }
      ],
      "items": [
        {
          "key": "session.idle_timeout_seconds",
          "title": "会话空闲超时",
          "description": "服务端会话无刷新活动后的空闲失效时间（秒，租户覆盖仅可调短不可调长）",
          "category": "session",
          "value_type": "int",
          "unit": "seconds",
          "minimum": 900,
          "maximum": 86400,
          "pattern_hint": null,
          "effect": "immediate",
          "allow_tenant_override": true,
          "stricter_direction": "lower",
          "default_value": 28800,
          "value": 28800,
          "secret": null,
          "is_default": true,
          "updated_at": null,
          "updated_by": null
        },
        {
          "key": "monitoring.server_dsn",
          "title": "后端错误监控上报地址",
          "description": "后端错误监控服务（Sentry / GlitchTip）DSN 地址，加密存储且接口仅显示末四位",
          "category": "monitoring",
          "value_type": "secret",
          "unit": null,
          "minimum": 12,
          "maximum": 512,
          "pattern_hint": "须符合 http(s)://<密钥>@<主机>/<项目编号> 格式",
          "effect": "immediate",
          "allow_tenant_override": false,
          "stricter_direction": "none",
          "default_value": null,
          "value": null,
          "secret": {
            "configured": true,
            "last4": "/123"
          },
          "is_default": false,
          "updated_at": "2026-12-05T10:00:00Z",
          "updated_by": "平台管理员"
        }
      ]
    }
  },
  "getRole": {
    "200": {
      "role_id": "00000000-0000-4000-8000-000000000402",
      "code": "dept_manager",
      "name": "部门经理",
      "builtin": false,
      "parent_role": null,
      "data_scope_type": "department_and_below",
      "permission_count": 3,
      "assignment_count": 2,
      "has_deprecated_permissions": false,
      "updated_at": "2026-12-05T10:00:00Z",
      "description": "负责本部门及下级部门日常人员查看、编辑与导出",
      "permission_codes": [
        "user:employee:edit",
        "user:employee:export",
        "user:employee:read"
      ],
      "data_scope": {
        "type": "department_and_below",
        "department_ids": []
      },
      "field_policies": [
        {
          "field_key": "user.employee.phone",
          "level": "plain"
        }
      ],
      "version": 1
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "角色不存在",
      "detail": null
    }
  },
  "getTenant": {
    "200": {
      "tenant_id": "00000000-0000-4000-8000-000000000201",
      "code": "alpha",
      "name": "阿尔法事业部",
      "plan": {
        "plan_id": "00000000-0000-4000-8000-000000000101",
        "code": "basic",
        "name": "基础套餐"
      },
      "status": "ready",
      "schema_revision": "9c3a7e12d4b0",
      "provisioning": {
        "completed_steps": 6,
        "total_steps": 6
      },
      "expires_at": "2027-12-04T12:00:00Z",
      "created_at": "2026-12-04T12:00:00Z",
      "initial_admin": {
        "account_id": "00000000-0000-4000-8000-000000000301",
        "username": "alpha_admin",
        "display_name": "张明"
      }
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "租户不存在",
      "detail": null
    }
  },
  "getTenantProvisioning": {
    "200": {
      "task_id": "00000000-0000-4000-8000-000000000401",
      "status": "provisioning",
      "steps": [
        {
          "step": 1,
          "key": "create_database",
          "title": "创建租户数据库",
          "status": "pending",
          "attempts": 0,
          "started_at": null,
          "finished_at": null,
          "error_message": null
        },
        {
          "step": 2,
          "key": "migrate_database",
          "title": "执行租户库迁移",
          "status": "pending",
          "attempts": 0,
          "started_at": null,
          "finished_at": null,
          "error_message": null
        },
        {
          "step": 3,
          "key": "initialize_tenant",
          "title": "初始化租户数据",
          "status": "pending",
          "attempts": 0,
          "started_at": null,
          "finished_at": null,
          "error_message": null
        },
        {
          "step": 4,
          "key": "initial_admin_account",
          "title": "准备初始租户管理员账号",
          "status": "pending",
          "attempts": 0,
          "started_at": null,
          "finished_at": null,
          "error_message": null
        },
        {
          "step": 5,
          "key": "membership",
          "title": "建立租户成员关系与员工资料",
          "status": "pending",
          "attempts": 0,
          "started_at": null,
          "finished_at": null,
          "error_message": null
        },
        {
          "step": 6,
          "key": "mark_ready",
          "title": "标记租户已就绪",
          "status": "pending",
          "attempts": 0,
          "started_at": null,
          "finished_at": null,
          "error_message": null
        }
      ]
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "租户不存在",
      "detail": null
    }
  },
  "getTenantSettings": {
    "200": {
      "config_version": 2,
      "categories": [
        {
          "key": "session",
          "title": "会话",
          "order": 20
        }
      ],
      "items": [
        {
          "key": "session.idle_timeout_seconds",
          "title": "会话空闲超时",
          "description": "服务端会话无刷新活动后的空闲失效时间（秒，租户覆盖仅可调短不可调长）",
          "category": "session",
          "value_type": "int",
          "unit": "seconds",
          "minimum": 900,
          "maximum": 86400,
          "pattern_hint": null,
          "effect": "immediate",
          "allow_tenant_override": true,
          "stricter_direction": "lower",
          "default_value": 28800,
          "platform_value": 28800,
          "override_value": 7200,
          "effective_value": 7200,
          "override_effective": true,
          "allowed_range": {
            "minimum": 900,
            "maximum": 28800
          },
          "locked": false,
          "updated_at": "2026-12-05T10:00:00Z",
          "updated_by": "租户管理员"
        }
      ]
    }
  },
  "getTenantStorageUsage": {
    "200": {
      "used_bytes": 204800,
      "quota_bytes": 10737418240,
      "file_count": 3,
      "by_category": [
        {
          "category": "export",
          "bytes": 204800,
          "count": 3
        }
      ],
      "calibrated_at": "2026-12-05T10:00:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    }
  },
  "listDictionaryTypes": {
    "200": {
      "items": [
        {
          "type_id": "11111111-1111-4111-8111-111111111111",
          "code": "member_status",
          "name": "成员状态",
          "description": "租户成员在工作区内的启用与停用状态",
          "status": "enabled",
          "builtin": true,
          "sort_order": 1,
          "item_count": 2,
          "updated_at": "2026-04-12T08:00:00Z",
          "version": 1
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号缺少访问该资源所需的权限",
      "detail": null
    }
  },
  "listEmployeeFilterOptions": {
    "200": {
      "departments": [
        {
          "department_id": "00000000-0000-4000-8000-000000000201",
          "name": "华东医药集团",
          "selectable": false,
          "children": [
            {
              "department_id": "00000000-0000-4000-8000-000000000202",
              "name": "华东大区",
              "selectable": false,
              "children": [
                {
                  "department_id": "00000000-0000-4000-8000-000000000203",
                  "name": "销售一部",
                  "selectable": true,
                  "children": []
                },
                {
                  "department_id": "00000000-0000-4000-8000-000000000204",
                  "name": "销售二部",
                  "selectable": true,
                  "children": []
                }
              ]
            }
          ]
        }
      ],
      "roles": [
        {
          "role_id": "00000000-0000-4000-8000-000000000402",
          "name": "普通成员"
        },
        {
          "role_id": "00000000-0000-4000-8000-000000000401",
          "name": "部门经理"
        }
      ]
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    }
  },
  "listEmployees": {
    "200": {
      "items": [
        {
          "employee_id": "00000000-0000-4000-8000-000000000301",
          "employee_no": "R1",
          "display_name": "员工甲一",
          "username": "zhang_r1",
          "email": "zhang_r1@example.com",
          "phone": "13800138001",
          "phone_level": "plain",
          "primary_department": {
            "department_id": "00000000-0000-4000-8000-000000000203",
            "name": "销售一部"
          },
          "part_time_departments": [],
          "position": "客户经理",
          "roles": [
            {
              "role_id": "00000000-0000-4000-8000-000000000402",
              "name": "普通成员"
            }
          ],
          "member_status": "active",
          "last_login_at": "2026-12-04T09:30:00Z",
          "allowed_actions": [
            "edit",
            "transfer"
          ]
        },
        {
          "employee_id": "00000000-0000-4000-8000-000000000302",
          "employee_no": "R2",
          "display_name": "员工甲二",
          "username": "wang_r2",
          "email": "wang_r2@example.com",
          "phone": "138****8002",
          "phone_level": "mask",
          "primary_department": {
            "department_id": "00000000-0000-4000-8000-000000000204",
            "name": "销售二部"
          },
          "part_time_departments": [],
          "position": null,
          "roles": [
            {
              "role_id": "00000000-0000-4000-8000-000000000402",
              "name": "普通成员"
            }
          ],
          "member_status": "active",
          "last_login_at": null,
          "allowed_actions": []
        }
      ],
      "total": 2,
      "page": 1,
      "page_size": 20
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "请求参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "query",
              "keyword"
            ],
            "code": "string_too_short",
            "message": "String should have at least 2 characters"
          }
        ]
      }
    }
  },
  "listFieldCatalog": {
    "200": [
      {
        "field_key": "user.employee.phone",
        "title": "手机号",
        "levels": [
          "plain",
          "mask",
          "hide"
        ]
      }
    ],
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    }
  },
  "listMySessions": {
    "200": {
      "items": [
        {
          "session_id": "44444444-4444-4444-8444-444444444444",
          "session_type": "tenant",
          "tenant_name": "示例科技",
          "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
          "client_ip": "127.0.0.1",
          "created_at": "2026-04-12T08:00:00Z",
          "last_refreshed_at": "2026-04-12T08:00:00Z",
          "idle_expires_at": "2026-04-12T16:00:00Z",
          "is_current": true
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "登录凭据缺失或已失效，请重新登录",
      "detail": null
    },
    "403": {
      "code": "PASSWORD_CHANGE_REQUIRED",
      "message": "请先修改初始密码后再继续操作",
      "detail": null
    }
  },
  "listMyTasks": {
    "200": {
      "items": [
        {
          "task_id": "00000000-0000-4000-8000-000000000801",
          "kind": "exports.generate",
          "kind_label": "数据导出",
          "title": "导出员工列表",
          "status": "succeeded",
          "progress": {
            "done": 120,
            "total": 120,
            "percent": 100
          },
          "stage_label": "导出已完成",
          "error_message": null,
          "retryable": false,
          "retry_operation": null,
          "result_action": {
            "type": "download_export",
            "subject_id": "00000000-0000-4000-8000-000000000801"
          },
          "subject_type": "export_job",
          "subject_id": "00000000-0000-4000-8000-000000000801",
          "initiator": {
            "account_id": "00000000-0000-4000-8000-000000000101",
            "display_name": "管理员"
          },
          "run_no": 1,
          "attempts": 1,
          "state_version": 3,
          "created_at": "2026-12-05T10:00:00Z",
          "started_at": "2026-12-05T10:00:00Z",
          "finished_at": "2026-12-05T10:00:00Z"
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    }
  },
  "listMyTenants": {
    "200": {
      "items": [
        {
          "tenant_id": "00000000-0000-4000-8000-000000000101",
          "code": "alpha",
          "name": "阿尔法集团",
          "status": "ready",
          "can_enter": true,
          "unavailable_reason": null,
          "employee": {
            "employee_id": "00000000-0000-4000-8000-000000000201",
            "display_name": "张明",
            "primary_department_name": "阿尔法集团"
          }
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PASSWORD_CHANGE_REQUIRED",
      "message": "请先修改初始密码后再继续操作",
      "detail": null
    }
  },
  "listPermissionCatalog": {
    "200": [
      {
        "module": "users",
        "module_title": "用户管理",
        "permissions": [
          {
            "code": "user:employee:edit",
            "title": "编辑与调岗员工"
          },
          {
            "code": "user:employee:export",
            "title": "导出员工"
          },
          {
            "code": "user:employee:read",
            "title": "查看员工"
          }
        ]
      }
    ],
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    }
  },
  "listPlanPermissionOptions": {
    "200": [
      {
        "module": "audit",
        "module_title": "审计日志",
        "permissions": [
          {
            "code": "audit:log:export",
            "title": "导出租户审计日志"
          },
          {
            "code": "audit:log:read",
            "title": "查看租户审计日志"
          }
        ]
      },
      {
        "module": "dictionaries",
        "module_title": "数据字典",
        "permissions": [
          {
            "code": "dictionary:item:update",
            "title": "维护字典项"
          },
          {
            "code": "dictionary:type:create",
            "title": "新建字典类型"
          },
          {
            "code": "dictionary:type:delete",
            "title": "删除字典类型"
          },
          {
            "code": "dictionary:type:read",
            "title": "查看数据字典"
          },
          {
            "code": "dictionary:type:update",
            "title": "编辑 / 停用启用字典类型"
          }
        ]
      },
      {
        "module": "files",
        "module_title": "文件管理",
        "permissions": [
          {
            "code": "file:item:read",
            "title": "查看文件与存储用量"
          }
        ]
      },
      {
        "module": "org",
        "module_title": "部门管理",
        "permissions": [
          {
            "code": "org:department:create",
            "title": "新增部门"
          },
          {
            "code": "org:department:delete",
            "title": "删除部门"
          },
          {
            "code": "org:department:read",
            "title": "查看部门"
          },
          {
            "code": "org:department:update",
            "title": "编辑与移动部门"
          }
        ]
      },
      {
        "module": "roles",
        "module_title": "角色权限",
        "permissions": [
          {
            "code": "role:assignment:update",
            "title": "分配 / 撤销角色"
          },
          {
            "code": "role:role:create",
            "title": "新增角色"
          },
          {
            "code": "role:role:delete",
            "title": "删除角色"
          },
          {
            "code": "role:role:read",
            "title": "查看角色"
          },
          {
            "code": "role:role:update",
            "title": "编辑角色"
          }
        ]
      },
      {
        "module": "settings",
        "module_title": "系统参数",
        "permissions": [
          {
            "code": "setting:config:read",
            "title": "查看租户系统参数"
          },
          {
            "code": "setting:config:update",
            "title": "修改租户系统参数"
          }
        ]
      },
      {
        "module": "tasks",
        "module_title": "任务中心",
        "permissions": [
          {
            "code": "task:item:read",
            "title": "查看租户全部任务"
          }
        ]
      },
      {
        "module": "users",
        "module_title": "用户管理",
        "permissions": [
          {
            "code": "user:employee:create",
            "title": "新增员工"
          },
          {
            "code": "user:employee:edit",
            "title": "编辑与调岗员工"
          },
          {
            "code": "user:employee:export",
            "title": "导出员工"
          },
          {
            "code": "user:employee:read",
            "title": "查看员工"
          },
          {
            "code": "user:employee:update_status",
            "title": "停用 / 启用成员"
          }
        ]
      }
    ],
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    }
  },
  "listPlans": {
    "200": {
      "items": [
        {
          "plan_id": "00000000-0000-4000-8000-000000000101",
          "code": "basic",
          "name": "基础套餐",
          "status": "enabled",
          "permission_count": 0,
          "quotas": {
            "max_users": 200,
            "storage_quota_gb": 10,
            "max_concurrent_tasks": 5,
            "ai_monthly_token_quota": 5000000,
            "ai_requests_per_user_per_minute": 10
          },
          "tenant_count": 2,
          "updated_at": "2026-12-04T12:00:00Z"
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    }
  },
  "listPlatformAdmins": {
    "200": {
      "items": [
        {
          "account_id": "00000000-0000-4000-8000-000000000001",
          "username": "admin",
          "display_name": "平台管理员",
          "email": "admin@example.com",
          "status": "enabled",
          "last_login_at": "2026-12-04T08:30:00Z"
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "TENANT_SELECTION_REQUIRED",
      "message": "请先进入平台管理工作区",
      "detail": null
    }
  },
  "listPlatformAuditActions": {
    "200": {
      "items": [
        {
          "action": "tenant.status_changed",
          "label": "变更租户状态"
        }
      ]
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    }
  },
  "listPlatformAuditLogs": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000901",
          "occurred_at": "2026-12-05T10:00:00Z",
          "actor_type": "account",
          "actor": {
            "account_id": "00000000-0000-4000-8000-000000000101",
            "username": "admin",
            "display_name": "平台管理员"
          },
          "actor_description": null,
          "action": "tenant.status_changed",
          "action_label": "变更租户状态",
          "target_type": "tenant",
          "target_id": "00000000-0000-4000-8000-000000000901",
          "outcome": "allowed",
          "denied_reason": null,
          "reason": null,
          "request_id": "req-audit-001",
          "client_ip": "127.0.0.1",
          "detail": [
            {
              "key": "tenant_code",
              "label": "租户编码",
              "value": "acme"
            }
          ]
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "审计查询时间跨度不能超过 366 天",
      "detail": {
        "fields": [
          {
            "loc": [
              "query",
              "occurred_to"
            ],
            "code": "audit_range_too_wide",
            "message": "审计查询时间跨度不能超过 366 天"
          }
        ]
      }
    }
  },
  "listPlatformTasks": {
    "200": {
      "items": [
        {
          "task_id": "00000000-0000-4000-8000-000000000801",
          "kind": "exports.generate",
          "kind_label": "数据导出",
          "title": "导出员工列表",
          "status": "succeeded",
          "progress": {
            "done": 120,
            "total": 120,
            "percent": 100
          },
          "stage_label": "导出已完成",
          "error_message": null,
          "retryable": false,
          "retry_operation": null,
          "result_action": {
            "type": "download_export",
            "subject_id": "00000000-0000-4000-8000-000000000801"
          },
          "subject_type": "export_job",
          "subject_id": "00000000-0000-4000-8000-000000000801",
          "initiator": {
            "account_id": "00000000-0000-4000-8000-000000000101",
            "display_name": "管理员"
          },
          "run_no": 1,
          "attempts": 1,
          "state_version": 3,
          "created_at": "2026-12-05T10:00:00Z",
          "started_at": "2026-12-05T10:00:00Z",
          "finished_at": "2026-12-05T10:00:00Z"
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    }
  },
  "listRoles": {
    "200": {
      "items": [
        {
          "role_id": "00000000-0000-4000-8000-000000000401",
          "code": "tenant_admin",
          "name": "租户管理员",
          "builtin": true,
          "parent_role": null,
          "data_scope_type": "all",
          "permission_count": 14,
          "assignment_count": 1,
          "has_deprecated_permissions": false,
          "updated_at": "2026-12-05T10:00:00Z"
        },
        {
          "role_id": "00000000-0000-4000-8000-000000000402",
          "code": "dept_manager",
          "name": "部门经理",
          "builtin": false,
          "parent_role": null,
          "data_scope_type": "department_and_below",
          "permission_count": 3,
          "assignment_count": 2,
          "has_deprecated_permissions": false,
          "updated_at": "2026-12-05T10:00:00Z"
        }
      ],
      "total": 2,
      "page": 1,
      "page_size": 20
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "查询参数不合法",
      "detail": {
        "fields": [
          {
            "loc": [
              "query",
              "page"
            ],
            "code": "greater_than_equal",
            "message": "页码必须大于或等于 1"
          }
        ]
      }
    }
  },
  "listTenantAdminCandidates": {
    "200": {
      "items": [
        {
          "account_id": "00000000-0000-4000-8000-000000000301",
          "username": "alpha_admin",
          "display_name": "张明",
          "email": "alpha_admin@example.com"
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "搜索关键字去除首尾空白后长度须为 2–64 个字符",
      "detail": {
        "fields": [
          {
            "loc": [
              "query",
              "keyword"
            ],
            "code": "invalid_keyword",
            "message": "搜索关键字去除首尾空白后长度须为 2–64 个字符"
          }
        ]
      }
    }
  },
  "listTenantAuditActions": {
    "200": {
      "items": [
        {
          "action": "employee.created",
          "label": "新建员工",
          "category": "operation"
        }
      ]
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    }
  },
  "listTenantAuditEvents": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000901",
          "occurred_at": "2026-12-05T10:00:00Z",
          "category": "operation",
          "actor_type": "account",
          "actor": {
            "account_id": "00000000-0000-4000-8000-000000000101",
            "employee_id": "00000000-0000-4000-8000-000000000301",
            "username": "zhang_r1",
            "display_name": "员工甲一",
            "employee_no": "E1001"
          },
          "actor_description": null,
          "action": "employee.created",
          "action_label": "新建员工",
          "target_type": "employee",
          "target_id": "00000000-0000-4000-8000-000000000301",
          "outcome": "allowed",
          "denied_reason": null,
          "request_id": "req-audit-002",
          "detail": [
            {
              "key": "employee_no",
              "label": "工号",
              "value": "E1001"
            }
          ]
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "审计查询时间跨度不能超过 366 天",
      "detail": {
        "fields": [
          {
            "loc": [
              "query",
              "occurred_to"
            ],
            "code": "audit_range_too_wide",
            "message": "审计查询时间跨度不能超过 366 天"
          }
        ]
      }
    }
  },
  "listTenantFiles": {
    "200": {
      "items": [
        {
          "file_id": "00000000-0000-4000-8000-000000000701",
          "category": "export",
          "status": "bound",
          "original_name": "员工列表_20261205_100000.xlsx",
          "extension": "xlsx",
          "size_bytes": 68200,
          "owner": {
            "employee_id": "00000000-0000-4000-8000-000000000301",
            "display_name": "员工甲一",
            "employee_no": "R1"
          },
          "bound_object": {
            "object_type": "export_job",
            "object_id": "00000000-0000-4000-8000-000000000601"
          },
          "created_at": "2026-12-05T10:00:00Z",
          "purge_after": "2026-12-12T10:00:00Z"
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "创建起始时间不能晚于截止时间",
      "detail": {
        "fields": [
          {
            "loc": [
              "query",
              "created_from"
            ],
            "code": "invalid_time_range",
            "message": "创建起始时间不能晚于截止时间"
          }
        ]
      }
    }
  },
  "listTenants": {
    "200": {
      "items": [
        {
          "tenant_id": "00000000-0000-4000-8000-000000000201",
          "code": "alpha",
          "name": "阿尔法事业部",
          "plan": {
            "plan_id": "00000000-0000-4000-8000-000000000101",
            "code": "basic",
            "name": "基础套餐"
          },
          "status": "ready",
          "schema_revision": "9c3a7e12d4b0",
          "provisioning": {
            "completed_steps": 6,
            "total_steps": 6
          },
          "expires_at": "2027-12-04T12:00:00Z",
          "created_at": "2026-12-04T12:00:00Z"
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    }
  },
  "listTenantTasks": {
    "200": {
      "items": [
        {
          "task_id": "00000000-0000-4000-8000-000000000801",
          "kind": "exports.generate",
          "kind_label": "数据导出",
          "title": "导出员工列表",
          "status": "succeeded",
          "progress": {
            "done": 120,
            "total": 120,
            "percent": 100
          },
          "stage_label": "导出已完成",
          "error_message": null,
          "retryable": false,
          "retry_operation": null,
          "result_action": {
            "type": "download_export",
            "subject_id": "00000000-0000-4000-8000-000000000801"
          },
          "subject_type": "export_job",
          "subject_id": "00000000-0000-4000-8000-000000000801",
          "initiator": {
            "account_id": "00000000-0000-4000-8000-000000000101",
            "display_name": "管理员"
          },
          "run_no": 1,
          "attempts": 1,
          "state_version": 3,
          "created_at": "2026-12-05T10:00:00Z",
          "started_at": "2026-12-05T10:00:00Z",
          "finished_at": "2026-12-05T10:00:00Z"
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    }
  },
  "login": {
    "200": {
      "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEifQ.signature",
      "expires_in": 900,
      "session_type": "pending_tenant",
      "session_version": 1,
      "tenant_id": null,
      "next_step": "password_change"
    },
    "401": {
      "code": "AUTH_INVALID_CREDENTIALS",
      "message": "账号或密码错误",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "请求参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "login"
            ],
            "code": "string_too_short",
            "message": "请输入用户名或邮箱"
          }
        ]
      }
    },
    "429": {
      "code": "RATE_LIMITED",
      "message": "登录失败次数过多，已暂时锁定，请 15 分钟（900 秒）后重试",
      "detail": {
        "retry_after_seconds": 900
      }
    }
  },
  "logout": {
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    }
  },
  "moveDepartment": {
    "200": {
      "department_id": "00000000-0000-4000-8000-000000000203",
      "name": "销售一部",
      "sort_order": 0,
      "dingtalk_dept_id": null,
      "employee_count": 5,
      "version": 2
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "上级部门不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "部门已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "不能将部门移动到其自身或下级部门下",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "new_parent_id"
            ],
            "code": "invalid_parent",
            "message": "不能将部门移动到其自身或下级部门下"
          }
        ]
      }
    }
  },
  "openEventStream": {
    "200": "event: ready\ndata: {\"tenant_id\":null,\"session_version\":2,\"emitted_at\":\"2026-12-05T10:00:00Z\",\"type\":\"ready\",\"data\":{\"connection_id\":\"conn001\",\"heartbeat_seconds\":15,\"access_token_expires_at\":\"2026-12-05T10:15:00Z\",\"policy_version\":null,\"config_versions\":{\"platform\":1,\"tenant\":null}}}\n\n",
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "TENANT_SELECTION_REQUIRED",
      "message": "请先选择租户或进入平台管理后再建立实时连接",
      "detail": null
    },
    "429": {
      "code": "RATE_LIMITED",
      "message": "当前账号的实时连接数已达上限，请关闭多余标签页后重试",
      "detail": {
        "retry_after_seconds": 5
      }
    },
    "503": {
      "code": "TENANT_UNAVAILABLE",
      "message": "租户不存在或不可用",
      "detail": {
        "reason": "disabled"
      }
    }
  },
  "previewEmployeeTransfer": {
    "200": {
      "roles_to_revoke": [
        {
          "assignment_id": "00000000-0000-4000-8000-000000000501",
          "role": {
            "role_id": "00000000-0000-4000-8000-000000000401",
            "name": "部门经理"
          },
          "department": {
            "department_id": "00000000-0000-4000-8000-000000000203",
            "name": "销售一部"
          }
        }
      ],
      "revoke_by_default": true
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "员工不存在",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "目标部门与当前主部门相同",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "to_department_id"
            ],
            "code": "same_department",
            "message": "目标部门与当前主部门相同"
          }
        ]
      }
    }
  },
  "refreshSession": {
    "200": {
      "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJzdiI6MX0.signature",
      "expires_in": 900,
      "session_type": "pending_tenant",
      "session_version": 1,
      "tenant_id": null
    }
  },
  "reorderDictionaryItems": {
    "200": {
      "type_id": "11111111-1111-4111-8111-111111111111",
      "code": "member_status",
      "name": "成员状态",
      "description": "租户成员在工作区内的启用与停用状态",
      "status": "enabled",
      "builtin": true,
      "sort_order": 1,
      "item_count": 1,
      "updated_at": "2026-04-12T08:00:00Z",
      "version": 1,
      "items": [
        {
          "item_id": "22222222-2222-4222-8222-222222222222",
          "value": "active",
          "label": "正常",
          "color": "success",
          "status": "enabled",
          "remark": null,
          "builtin": true,
          "sort_order": 1,
          "version": 1
        }
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号缺少访问该资源所需的权限",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "指定的字典对象不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "字典类型已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "排序字典项列表必须与该类型当前全部字典项完全一致",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "item_ids"
            ],
            "code": "item_set_mismatch",
            "message": "排序字典项列表必须与该类型当前全部字典项完全一致"
          }
        ]
      }
    }
  },
  "resetPlatformAdminPassword": {
    "200": {
      "temporary_password": "Temp#Sample92Km!"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "TENANT_SELECTION_REQUIRED",
      "message": "请先进入平台管理工作区",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "未找到指定的平台管理员",
      "detail": null
    }
  },
  "retryEmployeeExport": {
    "202": {
      "export_id": "00000000-0000-4000-8000-000000000601",
      "scope": "all_filtered",
      "status": "queued",
      "row_count": 2500,
      "file_name": null,
      "created_at": "2026-12-04T09:30:00Z",
      "finished_at": null,
      "expires_at": null,
      "error_message": null
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "导出任务不存在",
      "detail": null
    },
    "409": {
      "code": "TASK_NOT_RETRYABLE",
      "message": "该任务失败原因不可手动重试，请修正前置条件后重新发起",
      "detail": {
        "status": "failed",
        "reason": "non_retryable"
      }
    }
  },
  "retryTenantProvisioning": {
    "202": {
      "task_id": "00000000-0000-4000-8000-000000000401",
      "status": "provisioning",
      "steps": [
        {
          "step": 1,
          "key": "create_database",
          "title": "创建租户数据库",
          "status": "pending",
          "attempts": 0,
          "started_at": null,
          "finished_at": null,
          "error_message": null
        },
        {
          "step": 2,
          "key": "migrate_database",
          "title": "执行租户库迁移",
          "status": "pending",
          "attempts": 0,
          "started_at": null,
          "finished_at": null,
          "error_message": null
        },
        {
          "step": 3,
          "key": "initialize_tenant",
          "title": "初始化租户数据",
          "status": "pending",
          "attempts": 0,
          "started_at": null,
          "finished_at": null,
          "error_message": null
        },
        {
          "step": 4,
          "key": "initial_admin_account",
          "title": "准备初始租户管理员账号",
          "status": "pending",
          "attempts": 0,
          "started_at": null,
          "finished_at": null,
          "error_message": null
        },
        {
          "step": 5,
          "key": "membership",
          "title": "建立租户成员关系与员工资料",
          "status": "pending",
          "attempts": 0,
          "started_at": null,
          "finished_at": null,
          "error_message": null
        },
        {
          "step": 6,
          "key": "mark_ready",
          "title": "标记租户已就绪",
          "status": "pending",
          "attempts": 0,
          "started_at": null,
          "finished_at": null,
          "error_message": null
        }
      ]
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "租户不存在",
      "detail": null
    },
    "409": {
      "code": "TENANT_STATE_CONFLICT",
      "message": "仅开通失败状态的租户允许续跑",
      "detail": {
        "status": "provisioning"
      }
    }
  },
  "revokeMyOtherSessions": {
    "200": {
      "revoked_count": 2
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "登录凭据缺失或已失效，请重新登录",
      "detail": null
    },
    "403": {
      "code": "PASSWORD_CHANGE_REQUIRED",
      "message": "请先修改初始密码后再继续操作",
      "detail": null
    }
  },
  "revokeMySession": {
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "登录凭据缺失或已失效，请重新登录",
      "detail": null
    },
    "403": {
      "code": "PASSWORD_CHANGE_REQUIRED",
      "message": "请先修改初始密码后再继续操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "指定的登录会话不存在或已失效",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "当前会话请使用退出登录",
      "detail": {
        "fields": [
          {
            "loc": [
              "path",
              "session_id"
            ],
            "code": "current_session",
            "message": "当前会话请使用退出登录"
          }
        ]
      }
    }
  },
  "transferEmployee": {
    "200": {
      "employee_id": "00000000-0000-4000-8000-000000000301",
      "employee_no": "R1",
      "display_name": "员工甲一",
      "username": "zhang_r1",
      "email": "zhang_r1@example.com",
      "phone": "13800138001",
      "phone_level": "plain",
      "primary_department": {
        "department_id": "00000000-0000-4000-8000-000000000204",
        "name": "销售二部"
      },
      "part_time_departments": [],
      "position": "客户经理",
      "roles": [],
      "member_status": "active",
      "last_login_at": "2026-12-04T09:30:00Z",
      "allowed_actions": [
        "edit",
        "transfer"
      ],
      "role_assignments": [],
      "version": 2
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "员工不存在",
      "detail": null
    },
    "409": {
      "code": "LAST_TENANT_ADMIN",
      "message": "操作会导致本租户没有可用租户管理员，请至少保留一名可用租户管理员",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "目标部门与当前主部门相同",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "to_department_id"
            ],
            "code": "same_department",
            "message": "目标部门与当前主部门相同"
          }
        ]
      }
    }
  },
  "updateDepartment": {
    "200": {
      "department_id": "00000000-0000-4000-8000-000000000203",
      "name": "销售一部（直营）",
      "sort_order": 10,
      "dingtalk_dept_id": "dt_sales_01",
      "employee_count": 5,
      "version": 2
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "部门不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "部门已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "同一上级部门下已存在同名部门",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "name"
            ],
            "code": "duplicate_department_name",
            "message": "同一上级部门下已存在同名部门"
          }
        ]
      }
    }
  },
  "updateDictionaryItem": {
    "200": {
      "item_id": "22222222-2222-4222-8222-222222222222",
      "value": "active",
      "label": "正常",
      "color": "success",
      "status": "enabled",
      "remark": null,
      "builtin": true,
      "sort_order": 1,
      "version": 1
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号缺少访问该资源所需的权限",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "指定的字典对象不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "字典类型已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "内置字典类型不允许修改或删除",
      "detail": {
        "fields": [
          {
            "loc": [
              "path"
            ],
            "code": "builtin_readonly",
            "message": "内置字典类型不允许修改或删除"
          }
        ]
      }
    }
  },
  "updateDictionaryType": {
    "200": {
      "type_id": "11111111-1111-4111-8111-111111111111",
      "code": "member_status",
      "name": "成员状态",
      "description": "租户成员在工作区内的启用与停用状态",
      "status": "enabled",
      "builtin": true,
      "sort_order": 1,
      "item_count": 1,
      "updated_at": "2026-04-12T08:00:00Z",
      "version": 1,
      "items": [
        {
          "item_id": "22222222-2222-4222-8222-222222222222",
          "value": "active",
          "label": "正常",
          "color": "success",
          "status": "enabled",
          "remark": null,
          "builtin": true,
          "sort_order": 1,
          "version": 1
        }
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号缺少访问该资源所需的权限",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "指定的字典对象不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "字典类型已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "内置字典类型不允许修改或删除",
      "detail": {
        "fields": [
          {
            "loc": [
              "path"
            ],
            "code": "builtin_readonly",
            "message": "内置字典类型不允许修改或删除"
          }
        ]
      }
    }
  },
  "updateDictionaryTypeStatus": {
    "200": {
      "type_id": "11111111-1111-4111-8111-111111111111",
      "code": "member_status",
      "name": "成员状态",
      "description": "租户成员在工作区内的启用与停用状态",
      "status": "enabled",
      "builtin": true,
      "sort_order": 1,
      "item_count": 1,
      "updated_at": "2026-04-12T08:00:00Z",
      "version": 1,
      "items": [
        {
          "item_id": "22222222-2222-4222-8222-222222222222",
          "value": "active",
          "label": "正常",
          "color": "success",
          "status": "enabled",
          "remark": null,
          "builtin": true,
          "sort_order": 1,
          "version": 1
        }
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号缺少访问该资源所需的权限",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "指定的字典对象不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "字典类型已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "内置字典类型不允许修改或删除",
      "detail": {
        "fields": [
          {
            "loc": [
              "path"
            ],
            "code": "builtin_readonly",
            "message": "内置字典类型不允许修改或删除"
          }
        ]
      }
    }
  },
  "updateEmployee": {
    "200": {
      "employee_id": "00000000-0000-4000-8000-000000000301",
      "employee_no": "R1",
      "display_name": "员工甲一",
      "username": "zhang_r1",
      "email": "zhang_r1@example.com",
      "phone": "13800138001",
      "phone_level": "plain",
      "primary_department": {
        "department_id": "00000000-0000-4000-8000-000000000203",
        "name": "销售一部"
      },
      "part_time_departments": [],
      "position": "高级客户经理",
      "roles": [
        {
          "role_id": "00000000-0000-4000-8000-000000000402",
          "name": "普通成员"
        }
      ],
      "member_status": "active",
      "last_login_at": "2026-12-04T09:30:00Z",
      "allowed_actions": [
        "edit",
        "transfer"
      ],
      "role_assignments": [
        {
          "assignment_id": "00000000-0000-4000-8000-000000000501",
          "role": {
            "role_id": "00000000-0000-4000-8000-000000000402",
            "name": "普通成员"
          },
          "department": {
            "department_id": "00000000-0000-4000-8000-000000000203",
            "name": "销售一部"
          }
        }
      ],
      "version": 2
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "员工不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "员工资料已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "工号已被其他员工使用",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "employee_no"
            ],
            "code": "duplicate_employee_no",
            "message": "工号已被其他员工使用"
          }
        ]
      }
    }
  },
  "updateMyProfile": {
    "200": {
      "account": {
        "account_id": "11111111-1111-4111-8111-111111111111",
        "username": "zhangsan",
        "display_name": "张三",
        "email": "zhangsan@example.com",
        "last_login_at": "2026-04-12T08:00:00Z",
        "password_changed_at": "2026-04-12T08:00:00Z",
        "created_at": "2026-04-12T08:00:00Z",
        "is_platform_admin": false
      },
      "workspace": {
        "session_type": "tenant",
        "tenant": {
          "code": "demo_corp",
          "name": "示例科技"
        }
      },
      "employee": {
        "employee_no": "E0001",
        "display_name": "张三",
        "primary_department": {
          "department_id": "22222222-2222-4222-8222-222222222222",
          "name": "华东销售部"
        },
        "part_time_departments": [],
        "position": "高级数据分析师",
        "phone": "13800138000",
        "role_assignments": [
          {
            "role_id": "33333333-3333-4333-8333-333333333333",
            "role_name": "部门主管",
            "department_id": "22222222-2222-4222-8222-222222222222",
            "department_name": "华东销售部"
          }
        ]
      }
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "登录凭据缺失或已失效，请重新登录",
      "detail": null
    },
    "403": {
      "code": "PASSWORD_CHANGE_REQUIRED",
      "message": "请先修改初始密码后再继续操作",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "修改邮箱时必须输入当前密码",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "current_password"
            ],
            "code": "current_password_required",
            "message": "修改邮箱时必须输入当前密码"
          }
        ]
      }
    }
  },
  "updatePlan": {
    "200": {
      "plan_id": "00000000-0000-4000-8000-000000000101",
      "code": "basic",
      "name": "基础套餐（升级版）",
      "status": "enabled",
      "permission_count": 0,
      "quotas": {
        "max_users": 200,
        "storage_quota_gb": 10,
        "max_concurrent_tasks": 5,
        "ai_monthly_token_quota": 5000000,
        "ai_requests_per_user_per_minute": 10
      },
      "tenant_count": 2,
      "updated_at": "2026-12-04T12:00:00Z",
      "permission_codes": [],
      "version": 2
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "功能套餐不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "功能套餐已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "套餐只能包含租户类权限码，不能包含平台权限码：platform:admin:read",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_codes",
              0
            ],
            "code": "non_tenant_permission_code",
            "message": "套餐只能包含租户类权限码，不能包含平台权限码：platform:admin:read"
          }
        ]
      }
    }
  },
  "updatePlanStatus": {
    "200": {
      "plan_id": "00000000-0000-4000-8000-000000000101",
      "code": "basic",
      "name": "基础套餐",
      "status": "disabled",
      "permission_count": 0,
      "quotas": {
        "max_users": 200,
        "storage_quota_gb": 10,
        "max_concurrent_tasks": 5,
        "ai_monthly_token_quota": 5000000,
        "ai_requests_per_user_per_minute": 10
      },
      "tenant_count": 2,
      "updated_at": "2026-12-04T12:00:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "功能套餐不存在",
      "detail": null
    }
  },
  "updatePlatformAdminStatus": {
    "200": {
      "account_id": "00000000-0000-4000-8000-000000000001",
      "username": "admin",
      "display_name": "平台管理员",
      "email": "admin@example.com",
      "status": "disabled",
      "last_login_at": "2026-12-04T08:30:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "TENANT_SELECTION_REQUIRED",
      "message": "请先进入平台管理工作区",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "未找到指定的平台管理员",
      "detail": null
    },
    "409": {
      "code": "LAST_PLATFORM_ADMIN",
      "message": "至少需保留一名可用平台管理员，无法执行该操作",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "请求参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "status"
            ],
            "code": "enum",
            "message": "Input should be 'enabled' or 'disabled'"
          }
        ]
      }
    }
  },
  "updatePlatformSettings": {
    "200": {
      "config_version": 2,
      "categories": [
        {
          "key": "session",
          "title": "会话",
          "order": 20
        },
        {
          "key": "monitoring",
          "title": "错误监控",
          "order": 70
        }
      ],
      "items": [
        {
          "key": "session.idle_timeout_seconds",
          "title": "会话空闲超时",
          "description": "服务端会话无刷新活动后的空闲失效时间（秒，租户覆盖仅可调短不可调长）",
          "category": "session",
          "value_type": "int",
          "unit": "seconds",
          "minimum": 900,
          "maximum": 86400,
          "pattern_hint": null,
          "effect": "immediate",
          "allow_tenant_override": true,
          "stricter_direction": "lower",
          "default_value": 28800,
          "value": 28800,
          "secret": null,
          "is_default": true,
          "updated_at": null,
          "updated_by": null
        },
        {
          "key": "monitoring.server_dsn",
          "title": "后端错误监控上报地址",
          "description": "后端错误监控服务（Sentry / GlitchTip）DSN 地址，加密存储且接口仅显示末四位",
          "category": "monitoring",
          "value_type": "secret",
          "unit": null,
          "minimum": 12,
          "maximum": 512,
          "pattern_hint": "须符合 http(s)://<密钥>@<主机>/<项目编号> 格式",
          "effect": "immediate",
          "allow_tenant_override": false,
          "stricter_direction": "none",
          "default_value": null,
          "value": null,
          "secret": {
            "configured": true,
            "last4": "/123"
          },
          "is_default": false,
          "updated_at": "2026-12-05T10:00:00Z",
          "updated_by": "平台管理员"
        }
      ]
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "参数已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 3
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "仅可调严：不得大于平台值 28800秒",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "changes",
              0,
              "value"
            ],
            "code": "config_not_stricter",
            "message": "仅可调严：不得大于平台值 28800秒"
          }
        ]
      }
    }
  },
  "updateRole": {
    "200": {
      "role_id": "00000000-0000-4000-8000-000000000402",
      "code": "dept_manager",
      "name": "部门经理（已更新）",
      "builtin": false,
      "parent_role": null,
      "data_scope_type": "department",
      "permission_count": 2,
      "assignment_count": 2,
      "has_deprecated_permissions": false,
      "updated_at": "2026-12-05T10:00:00Z",
      "description": "仅查看与编辑本部门员工",
      "permission_codes": [
        "user:employee:edit",
        "user:employee:read"
      ],
      "data_scope": {
        "type": "department",
        "department_ids": []
      },
      "field_policies": [
        {
          "field_key": "user.employee.phone",
          "level": "mask"
        }
      ],
      "version": 2
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "角色不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "角色已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "上级角色不能指向自身或下级角色（禁止角色继承成环）",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "parent_role_id"
            ],
            "code": "cyclic_parent_role",
            "message": "上级角色不能指向自身或下级角色（禁止角色继承成环）"
          }
        ]
      }
    }
  },
  "updateTenantExpiry": {
    "200": {
      "tenant_id": "00000000-0000-4000-8000-000000000201",
      "code": "alpha",
      "name": "阿尔法事业部",
      "plan": {
        "plan_id": "00000000-0000-4000-8000-000000000101",
        "code": "basic",
        "name": "基础套餐"
      },
      "status": "ready",
      "schema_revision": "9c3a7e12d4b0",
      "provisioning": {
        "completed_steps": 6,
        "total_steps": 6
      },
      "expires_at": null,
      "created_at": "2026-12-04T12:00:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "租户不存在",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "到期时间必须晚于当前时间",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "expires_at"
            ],
            "code": "expires_at_not_in_future",
            "message": "到期时间必须晚于当前时间"
          }
        ]
      }
    }
  },
  "updateTenantPlan": {
    "200": {
      "tenant_id": "00000000-0000-4000-8000-000000000201",
      "code": "alpha",
      "name": "阿尔法事业部",
      "plan": {
        "plan_id": "00000000-0000-4000-8000-000000000102",
        "code": "pro",
        "name": "专业套餐"
      },
      "status": "ready",
      "schema_revision": "9c3a7e12d4b0",
      "provisioning": {
        "completed_steps": 6,
        "total_steps": 6
      },
      "expires_at": "2027-12-04T12:00:00Z",
      "created_at": "2026-12-04T12:00:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "租户不存在",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "所选功能套餐已停用，请选择其他启用中的套餐",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "plan_id"
            ],
            "code": "plan_disabled",
            "message": "所选功能套餐已停用"
          }
        ]
      }
    }
  },
  "updateTenantSettings": {
    "200": {
      "config_version": 2,
      "categories": [
        {
          "key": "session",
          "title": "会话",
          "order": 20
        }
      ],
      "items": [
        {
          "key": "session.idle_timeout_seconds",
          "title": "会话空闲超时",
          "description": "服务端会话无刷新活动后的空闲失效时间（秒，租户覆盖仅可调短不可调长）",
          "category": "session",
          "value_type": "int",
          "unit": "seconds",
          "minimum": 900,
          "maximum": 86400,
          "pattern_hint": null,
          "effect": "immediate",
          "allow_tenant_override": true,
          "stricter_direction": "lower",
          "default_value": 28800,
          "platform_value": 28800,
          "override_value": 7200,
          "effective_value": 7200,
          "override_effective": true,
          "allowed_range": {
            "minimum": 900,
            "maximum": 28800
          },
          "locked": false,
          "updated_at": "2026-12-05T10:00:00Z",
          "updated_by": "租户管理员"
        }
      ]
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "参数已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 3
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "仅可调严：不得大于平台值 28800秒",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "changes",
              0,
              "value"
            ],
            "code": "config_not_stricter",
            "message": "仅可调严：不得大于平台值 28800秒"
          }
        ]
      }
    }
  }
} as const

export const namedResponseExamples = {
  "enterTenant": {
    "403": {
      "password_change_required": {
        "code": "PASSWORD_CHANGE_REQUIRED",
        "message": "请先修改初始密码后再继续操作",
        "detail": null
      },
      "tenant_unavailable": {
        "code": "TENANT_UNAVAILABLE",
        "message": "您不是该租户的成员",
        "detail": {
          "reason": "not_member"
        }
      }
    }
  },
  "refreshSession": {
    "401": {
      "auth_required": {
        "code": "AUTH_REQUIRED",
        "message": "请先登录",
        "detail": null
      },
      "auth_session_revoked": {
        "code": "AUTH_SESSION_REVOKED",
        "message": "当前会话已失效，请重新登录",
        "detail": null
      }
    }
  }
} as const

export const errorHandlers = {
  "abandonTenantProvisioning": {
    "401": http.post("*/api/v1/platform/tenants/:tenant_id/provisioning/abandon", () => HttpResponse.json(responseExamples["abandonTenantProvisioning"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/tenants/:tenant_id/provisioning/abandon", () => HttpResponse.json(responseExamples["abandonTenantProvisioning"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/tenants/:tenant_id/provisioning/abandon", () => HttpResponse.json(responseExamples["abandonTenantProvisioning"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/platform/tenants/:tenant_id/provisioning/abandon", () => HttpResponse.json(responseExamples["abandonTenantProvisioning"]["409"], { status: 409 })),
  },
  "changePassword": {
    "401": http.post("*/api/v1/session/password", () => HttpResponse.json(responseExamples["changePassword"]["401"], { status: 401 })),
    "422": http.post("*/api/v1/session/password", () => HttpResponse.json(responseExamples["changePassword"]["422"], { status: 422 })),
  },
  "createDepartment": {
    "401": http.post("*/api/v1/tenant/org/departments", () => HttpResponse.json(responseExamples["createDepartment"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/org/departments", () => HttpResponse.json(responseExamples["createDepartment"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/org/departments", () => HttpResponse.json(responseExamples["createDepartment"]["404"], { status: 404 })),
    "422": http.post("*/api/v1/tenant/org/departments", () => HttpResponse.json(responseExamples["createDepartment"]["422"], { status: 422 })),
  },
  "createDictionaryItem": {
    "403": http.post("*/api/v1/tenant/dictionaries/types/:type_id/items", () => HttpResponse.json(responseExamples["createDictionaryItem"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/dictionaries/types/:type_id/items", () => HttpResponse.json(responseExamples["createDictionaryItem"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/dictionaries/types/:type_id/items", () => HttpResponse.json(responseExamples["createDictionaryItem"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/dictionaries/types/:type_id/items", () => HttpResponse.json(responseExamples["createDictionaryItem"]["422"], { status: 422 })),
  },
  "createDictionaryType": {
    "403": http.post("*/api/v1/tenant/dictionaries/types", () => HttpResponse.json(responseExamples["createDictionaryType"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/tenant/dictionaries/types", () => HttpResponse.json(responseExamples["createDictionaryType"]["422"], { status: 422 })),
  },
  "createEmployee": {
    "401": http.post("*/api/v1/tenant/users/employees", () => HttpResponse.json(responseExamples["createEmployee"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/users/employees", () => HttpResponse.json(responseExamples["createEmployee"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/tenant/users/employees", () => HttpResponse.json(responseExamples["createEmployee"]["422"], { status: 422 })),
  },
  "createEmployeeExport": {
    "401": http.post("*/api/v1/tenant/users/exports", () => HttpResponse.json(responseExamples["createEmployeeExport"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/users/exports", () => HttpResponse.json(responseExamples["createEmployeeExport"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/tenant/users/exports", () => HttpResponse.json(responseExamples["createEmployeeExport"]["422"], { status: 422 })),
  },
  "createPlan": {
    "401": http.post("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["createPlan"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["createPlan"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["createPlan"]["422"], { status: 422 })),
  },
  "createRole": {
    "401": http.post("*/api/v1/tenant/roles", () => HttpResponse.json(responseExamples["createRole"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/roles", () => HttpResponse.json(responseExamples["createRole"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/tenant/roles", () => HttpResponse.json(responseExamples["createRole"]["422"], { status: 422 })),
  },
  "createRoleAssignment": {
    "401": http.post("*/api/v1/tenant/roles/assignments", () => HttpResponse.json(responseExamples["createRoleAssignment"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/roles/assignments", () => HttpResponse.json(responseExamples["createRoleAssignment"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/roles/assignments", () => HttpResponse.json(responseExamples["createRoleAssignment"]["404"], { status: 404 })),
    "422": http.post("*/api/v1/tenant/roles/assignments", () => HttpResponse.json(responseExamples["createRoleAssignment"]["422"], { status: 422 })),
  },
  "createTenant": {
    "401": http.post("*/api/v1/platform/tenants", () => HttpResponse.json(responseExamples["createTenant"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/tenants", () => HttpResponse.json(responseExamples["createTenant"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/platform/tenants", () => HttpResponse.json(responseExamples["createTenant"]["422"], { status: 422 })),
  },
  "deleteDepartment": {
    "401": http.delete("*/api/v1/tenant/org/departments/:department_id", () => HttpResponse.json(responseExamples["deleteDepartment"]["401"], { status: 401 })),
    "403": http.delete("*/api/v1/tenant/org/departments/:department_id", () => HttpResponse.json(responseExamples["deleteDepartment"]["403"], { status: 403 })),
    "404": http.delete("*/api/v1/tenant/org/departments/:department_id", () => HttpResponse.json(responseExamples["deleteDepartment"]["404"], { status: 404 })),
    "409": http.delete("*/api/v1/tenant/org/departments/:department_id", () => HttpResponse.json(responseExamples["deleteDepartment"]["409"], { status: 409 })),
    "422": http.delete("*/api/v1/tenant/org/departments/:department_id", () => HttpResponse.json(responseExamples["deleteDepartment"]["422"], { status: 422 })),
  },
  "deleteDictionaryItem": {
    "403": http.delete("*/api/v1/tenant/dictionaries/items/:item_id", () => HttpResponse.json(responseExamples["deleteDictionaryItem"]["403"], { status: 403 })),
    "404": http.delete("*/api/v1/tenant/dictionaries/items/:item_id", () => HttpResponse.json(responseExamples["deleteDictionaryItem"]["404"], { status: 404 })),
    "422": http.delete("*/api/v1/tenant/dictionaries/items/:item_id", () => HttpResponse.json(responseExamples["deleteDictionaryItem"]["422"], { status: 422 })),
  },
  "deleteDictionaryType": {
    "403": http.delete("*/api/v1/tenant/dictionaries/types/:type_id", () => HttpResponse.json(responseExamples["deleteDictionaryType"]["403"], { status: 403 })),
    "404": http.delete("*/api/v1/tenant/dictionaries/types/:type_id", () => HttpResponse.json(responseExamples["deleteDictionaryType"]["404"], { status: 404 })),
    "409": http.delete("*/api/v1/tenant/dictionaries/types/:type_id", () => HttpResponse.json(responseExamples["deleteDictionaryType"]["409"], { status: 409 })),
    "422": http.delete("*/api/v1/tenant/dictionaries/types/:type_id", () => HttpResponse.json(responseExamples["deleteDictionaryType"]["422"], { status: 422 })),
  },
  "deleteRole": {
    "401": http.delete("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["deleteRole"]["401"], { status: 401 })),
    "403": http.delete("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["deleteRole"]["403"], { status: 403 })),
    "404": http.delete("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["deleteRole"]["404"], { status: 404 })),
    "409": http.delete("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["deleteRole"]["409"], { status: 409 })),
    "422": http.delete("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["deleteRole"]["422"], { status: 422 })),
  },
  "deleteRoleAssignment": {
    "401": http.delete("*/api/v1/tenant/roles/assignments/:assignment_id", () => HttpResponse.json(responseExamples["deleteRoleAssignment"]["401"], { status: 401 })),
    "403": http.delete("*/api/v1/tenant/roles/assignments/:assignment_id", () => HttpResponse.json(responseExamples["deleteRoleAssignment"]["403"], { status: 403 })),
    "404": http.delete("*/api/v1/tenant/roles/assignments/:assignment_id", () => HttpResponse.json(responseExamples["deleteRoleAssignment"]["404"], { status: 404 })),
    "409": http.delete("*/api/v1/tenant/roles/assignments/:assignment_id", () => HttpResponse.json(responseExamples["deleteRoleAssignment"]["409"], { status: 409 })),
  },
  "disableEmployee": {
    "401": http.post("*/api/v1/tenant/users/employees/:employee_id/disable", () => HttpResponse.json(responseExamples["disableEmployee"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/users/employees/:employee_id/disable", () => HttpResponse.json(responseExamples["disableEmployee"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/users/employees/:employee_id/disable", () => HttpResponse.json(responseExamples["disableEmployee"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/users/employees/:employee_id/disable", () => HttpResponse.json(responseExamples["disableEmployee"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/users/employees/:employee_id/disable", () => HttpResponse.json(responseExamples["disableEmployee"]["422"], { status: 422 })),
  },
  "disableTenant": {
    "401": http.post("*/api/v1/platform/tenants/:tenant_id/disable", () => HttpResponse.json(responseExamples["disableTenant"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/tenants/:tenant_id/disable", () => HttpResponse.json(responseExamples["disableTenant"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/tenants/:tenant_id/disable", () => HttpResponse.json(responseExamples["disableTenant"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/platform/tenants/:tenant_id/disable", () => HttpResponse.json(responseExamples["disableTenant"]["409"], { status: 409 })),
  },
  "downloadEmployeeExport": {
    "401": http.get("*/api/v1/tenant/users/exports/:export_id/file", () => HttpResponse.json(responseExamples["downloadEmployeeExport"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/users/exports/:export_id/file", () => HttpResponse.json(responseExamples["downloadEmployeeExport"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/users/exports/:export_id/file", () => HttpResponse.json(responseExamples["downloadEmployeeExport"]["404"], { status: 404 })),
    "409": http.get("*/api/v1/tenant/users/exports/:export_id/file", () => HttpResponse.json(responseExamples["downloadEmployeeExport"]["409"], { status: 409 })),
  },
  "enableEmployee": {
    "401": http.post("*/api/v1/tenant/users/employees/:employee_id/enable", () => HttpResponse.json(responseExamples["enableEmployee"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/users/employees/:employee_id/enable", () => HttpResponse.json(responseExamples["enableEmployee"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/users/employees/:employee_id/enable", () => HttpResponse.json(responseExamples["enableEmployee"]["404"], { status: 404 })),
  },
  "enableTenant": {
    "401": http.post("*/api/v1/platform/tenants/:tenant_id/enable", () => HttpResponse.json(responseExamples["enableTenant"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/tenants/:tenant_id/enable", () => HttpResponse.json(responseExamples["enableTenant"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/tenants/:tenant_id/enable", () => HttpResponse.json(responseExamples["enableTenant"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/platform/tenants/:tenant_id/enable", () => HttpResponse.json(responseExamples["enableTenant"]["409"], { status: 409 })),
  },
  "enterPlatform": {
    "401": http.post("*/api/v1/session/platform", () => HttpResponse.json(responseExamples["enterPlatform"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/session/platform", () => HttpResponse.json(responseExamples["enterPlatform"]["403"], { status: 403 })),
  },
  "enterTenant": {
    "401": http.post("*/api/v1/session/tenant", () => HttpResponse.json(responseExamples["enterTenant"]["401"], { status: 401 })),
    "403": {
      "password_change_required": http.post("*/api/v1/session/tenant", () => HttpResponse.json(namedResponseExamples["enterTenant"]["403"]["password_change_required"], { status: 403 })),
      "tenant_unavailable": http.post("*/api/v1/session/tenant", () => HttpResponse.json(namedResponseExamples["enterTenant"]["403"]["tenant_unavailable"], { status: 403 })),
    },
    "503": http.post("*/api/v1/session/tenant", () => HttpResponse.json(responseExamples["enterTenant"]["503"], { status: 503 })),
  },
  "exportPlatformAuditLogs": {
    "401": http.post("*/api/v1/platform/audit-logs/exports", () => HttpResponse.json(responseExamples["exportPlatformAuditLogs"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/audit-logs/exports", () => HttpResponse.json(responseExamples["exportPlatformAuditLogs"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/platform/audit-logs/exports", () => HttpResponse.json(responseExamples["exportPlatformAuditLogs"]["422"], { status: 422 })),
  },
  "exportTenantAuditEvents": {
    "401": http.post("*/api/v1/tenant/audit-events/exports", () => HttpResponse.json(responseExamples["exportTenantAuditEvents"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/audit-events/exports", () => HttpResponse.json(responseExamples["exportTenantAuditEvents"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/tenant/audit-events/exports", () => HttpResponse.json(responseExamples["exportTenantAuditEvents"]["422"], { status: 422 })),
  },
  "forcePlatformAdminLogout": {
    "401": http.post("*/api/v1/platform/admins/:account_id/force-logout", () => HttpResponse.json(responseExamples["forcePlatformAdminLogout"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/admins/:account_id/force-logout", () => HttpResponse.json(responseExamples["forcePlatformAdminLogout"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/admins/:account_id/force-logout", () => HttpResponse.json(responseExamples["forcePlatformAdminLogout"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/platform/admins/:account_id/force-logout", () => HttpResponse.json(responseExamples["forcePlatformAdminLogout"]["409"], { status: 409 })),
  },
  "getCurrentSession": {
    "401": http.get("*/api/v1/session/me", () => HttpResponse.json(responseExamples["getCurrentSession"]["401"], { status: 401 })),
  },
  "getDepartmentTree": {
    "401": http.get("*/api/v1/tenant/org/departments", () => HttpResponse.json(responseExamples["getDepartmentTree"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/org/departments", () => HttpResponse.json(responseExamples["getDepartmentTree"]["403"], { status: 403 })),
  },
  "getDictionaryType": {
    "403": http.get("*/api/v1/tenant/dictionaries/types/:type_id", () => HttpResponse.json(responseExamples["getDictionaryType"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/dictionaries/types/:type_id", () => HttpResponse.json(responseExamples["getDictionaryType"]["404"], { status: 404 })),
  },
  "getEmployee": {
    "401": http.get("*/api/v1/tenant/users/employees/:employee_id", () => HttpResponse.json(responseExamples["getEmployee"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/users/employees/:employee_id", () => HttpResponse.json(responseExamples["getEmployee"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/users/employees/:employee_id", () => HttpResponse.json(responseExamples["getEmployee"]["404"], { status: 404 })),
  },
  "getEmployeeExport": {
    "401": http.get("*/api/v1/tenant/users/exports/:export_id", () => HttpResponse.json(responseExamples["getEmployeeExport"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/users/exports/:export_id", () => HttpResponse.json(responseExamples["getEmployeeExport"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/users/exports/:export_id", () => HttpResponse.json(responseExamples["getEmployeeExport"]["404"], { status: 404 })),
  },
  "getMyProfile": {
    "401": http.get("*/api/v1/profile/me", () => HttpResponse.json(responseExamples["getMyProfile"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/profile/me", () => HttpResponse.json(responseExamples["getMyProfile"]["403"], { status: 403 })),
  },
  "getMyTask": {
    "401": http.get("*/api/v1/me/tasks/:task_id", () => HttpResponse.json(responseExamples["getMyTask"]["401"], { status: 401 })),
    "404": http.get("*/api/v1/me/tasks/:task_id", () => HttpResponse.json(responseExamples["getMyTask"]["404"], { status: 404 })),
  },
  "getPlan": {
    "401": http.get("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["getPlan"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["getPlan"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["getPlan"]["404"], { status: 404 })),
  },
  "getRole": {
    "401": http.get("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["getRole"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["getRole"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["getRole"]["404"], { status: 404 })),
  },
  "getTenant": {
    "401": http.get("*/api/v1/platform/tenants/:tenant_id", () => HttpResponse.json(responseExamples["getTenant"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/tenants/:tenant_id", () => HttpResponse.json(responseExamples["getTenant"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/platform/tenants/:tenant_id", () => HttpResponse.json(responseExamples["getTenant"]["404"], { status: 404 })),
  },
  "getTenantProvisioning": {
    "401": http.get("*/api/v1/platform/tenants/:tenant_id/provisioning", () => HttpResponse.json(responseExamples["getTenantProvisioning"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/tenants/:tenant_id/provisioning", () => HttpResponse.json(responseExamples["getTenantProvisioning"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/platform/tenants/:tenant_id/provisioning", () => HttpResponse.json(responseExamples["getTenantProvisioning"]["404"], { status: 404 })),
  },
  "getTenantStorageUsage": {
    "401": http.get("*/api/v1/tenant/files/usage", () => HttpResponse.json(responseExamples["getTenantStorageUsage"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/files/usage", () => HttpResponse.json(responseExamples["getTenantStorageUsage"]["403"], { status: 403 })),
  },
  "listDictionaryTypes": {
    "403": http.get("*/api/v1/tenant/dictionaries/types", () => HttpResponse.json(responseExamples["listDictionaryTypes"]["403"], { status: 403 })),
  },
  "listEmployeeFilterOptions": {
    "401": http.get("*/api/v1/tenant/users/filter-options", () => HttpResponse.json(responseExamples["listEmployeeFilterOptions"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/users/filter-options", () => HttpResponse.json(responseExamples["listEmployeeFilterOptions"]["403"], { status: 403 })),
  },
  "listEmployees": {
    "401": http.get("*/api/v1/tenant/users/employees", () => HttpResponse.json(responseExamples["listEmployees"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/users/employees", () => HttpResponse.json(responseExamples["listEmployees"]["403"], { status: 403 })),
    "422": http.get("*/api/v1/tenant/users/employees", () => HttpResponse.json(responseExamples["listEmployees"]["422"], { status: 422 })),
  },
  "listFieldCatalog": {
    "401": http.get("*/api/v1/tenant/roles/field-catalog", () => HttpResponse.json(responseExamples["listFieldCatalog"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/roles/field-catalog", () => HttpResponse.json(responseExamples["listFieldCatalog"]["403"], { status: 403 })),
  },
  "listMySessions": {
    "401": http.get("*/api/v1/profile/sessions", () => HttpResponse.json(responseExamples["listMySessions"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/profile/sessions", () => HttpResponse.json(responseExamples["listMySessions"]["403"], { status: 403 })),
  },
  "listMyTasks": {
    "401": http.get("*/api/v1/me/tasks", () => HttpResponse.json(responseExamples["listMyTasks"]["401"], { status: 401 })),
  },
  "listMyTenants": {
    "401": http.get("*/api/v1/session/tenants", () => HttpResponse.json(responseExamples["listMyTenants"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/session/tenants", () => HttpResponse.json(responseExamples["listMyTenants"]["403"], { status: 403 })),
  },
  "listPermissionCatalog": {
    "401": http.get("*/api/v1/tenant/roles/permission-catalog", () => HttpResponse.json(responseExamples["listPermissionCatalog"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/roles/permission-catalog", () => HttpResponse.json(responseExamples["listPermissionCatalog"]["403"], { status: 403 })),
  },
  "listPlanPermissionOptions": {
    "401": http.get("*/api/v1/platform/plans/permission-options", () => HttpResponse.json(responseExamples["listPlanPermissionOptions"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/plans/permission-options", () => HttpResponse.json(responseExamples["listPlanPermissionOptions"]["403"], { status: 403 })),
  },
  "listPlans": {
    "401": http.get("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["listPlans"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["listPlans"]["403"], { status: 403 })),
  },
  "listPlatformAdmins": {
    "401": http.get("*/api/v1/platform/admins", () => HttpResponse.json(responseExamples["listPlatformAdmins"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/admins", () => HttpResponse.json(responseExamples["listPlatformAdmins"]["403"], { status: 403 })),
  },
  "listPlatformAuditActions": {
    "401": http.get("*/api/v1/platform/audit-actions", () => HttpResponse.json(responseExamples["listPlatformAuditActions"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/audit-actions", () => HttpResponse.json(responseExamples["listPlatformAuditActions"]["403"], { status: 403 })),
  },
  "listPlatformAuditLogs": {
    "401": http.get("*/api/v1/platform/audit-logs", () => HttpResponse.json(responseExamples["listPlatformAuditLogs"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/audit-logs", () => HttpResponse.json(responseExamples["listPlatformAuditLogs"]["403"], { status: 403 })),
    "422": http.get("*/api/v1/platform/audit-logs", () => HttpResponse.json(responseExamples["listPlatformAuditLogs"]["422"], { status: 422 })),
  },
  "listPlatformTasks": {
    "401": http.get("*/api/v1/platform/tasks", () => HttpResponse.json(responseExamples["listPlatformTasks"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/tasks", () => HttpResponse.json(responseExamples["listPlatformTasks"]["403"], { status: 403 })),
  },
  "listRoles": {
    "401": http.get("*/api/v1/tenant/roles", () => HttpResponse.json(responseExamples["listRoles"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/roles", () => HttpResponse.json(responseExamples["listRoles"]["403"], { status: 403 })),
    "422": http.get("*/api/v1/tenant/roles", () => HttpResponse.json(responseExamples["listRoles"]["422"], { status: 422 })),
  },
  "listTenantAdminCandidates": {
    "401": http.get("*/api/v1/platform/tenants/admin-candidates", () => HttpResponse.json(responseExamples["listTenantAdminCandidates"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/tenants/admin-candidates", () => HttpResponse.json(responseExamples["listTenantAdminCandidates"]["403"], { status: 403 })),
    "422": http.get("*/api/v1/platform/tenants/admin-candidates", () => HttpResponse.json(responseExamples["listTenantAdminCandidates"]["422"], { status: 422 })),
  },
  "listTenantAuditActions": {
    "401": http.get("*/api/v1/tenant/audit-actions", () => HttpResponse.json(responseExamples["listTenantAuditActions"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/audit-actions", () => HttpResponse.json(responseExamples["listTenantAuditActions"]["403"], { status: 403 })),
  },
  "listTenantAuditEvents": {
    "401": http.get("*/api/v1/tenant/audit-events", () => HttpResponse.json(responseExamples["listTenantAuditEvents"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/audit-events", () => HttpResponse.json(responseExamples["listTenantAuditEvents"]["403"], { status: 403 })),
    "422": http.get("*/api/v1/tenant/audit-events", () => HttpResponse.json(responseExamples["listTenantAuditEvents"]["422"], { status: 422 })),
  },
  "listTenantFiles": {
    "401": http.get("*/api/v1/tenant/files", () => HttpResponse.json(responseExamples["listTenantFiles"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/files", () => HttpResponse.json(responseExamples["listTenantFiles"]["403"], { status: 403 })),
    "422": http.get("*/api/v1/tenant/files", () => HttpResponse.json(responseExamples["listTenantFiles"]["422"], { status: 422 })),
  },
  "listTenants": {
    "401": http.get("*/api/v1/platform/tenants", () => HttpResponse.json(responseExamples["listTenants"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/tenants", () => HttpResponse.json(responseExamples["listTenants"]["403"], { status: 403 })),
  },
  "listTenantTasks": {
    "401": http.get("*/api/v1/tenant/tasks", () => HttpResponse.json(responseExamples["listTenantTasks"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/tasks", () => HttpResponse.json(responseExamples["listTenantTasks"]["403"], { status: 403 })),
  },
  "login": {
    "401": http.post("*/api/v1/session/login", () => HttpResponse.json(responseExamples["login"]["401"], { status: 401 })),
    "422": http.post("*/api/v1/session/login", () => HttpResponse.json(responseExamples["login"]["422"], { status: 422 })),
    "429": http.post("*/api/v1/session/login", () => HttpResponse.json(responseExamples["login"]["429"], { status: 429 })),
  },
  "logout": {
    "401": http.post("*/api/v1/session/logout", () => HttpResponse.json(responseExamples["logout"]["401"], { status: 401 })),
  },
  "moveDepartment": {
    "401": http.post("*/api/v1/tenant/org/departments/:department_id/move", () => HttpResponse.json(responseExamples["moveDepartment"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/org/departments/:department_id/move", () => HttpResponse.json(responseExamples["moveDepartment"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/org/departments/:department_id/move", () => HttpResponse.json(responseExamples["moveDepartment"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/org/departments/:department_id/move", () => HttpResponse.json(responseExamples["moveDepartment"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/org/departments/:department_id/move", () => HttpResponse.json(responseExamples["moveDepartment"]["422"], { status: 422 })),
  },
  "openEventStream": {
    "401": http.get("*/api/v1/events/stream", () => HttpResponse.json(responseExamples["openEventStream"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/events/stream", () => HttpResponse.json(responseExamples["openEventStream"]["403"], { status: 403 })),
    "429": http.get("*/api/v1/events/stream", () => HttpResponse.json(responseExamples["openEventStream"]["429"], { status: 429 })),
    "503": http.get("*/api/v1/events/stream", () => HttpResponse.json(responseExamples["openEventStream"]["503"], { status: 503 })),
  },
  "previewEmployeeTransfer": {
    "401": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer/preview", () => HttpResponse.json(responseExamples["previewEmployeeTransfer"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer/preview", () => HttpResponse.json(responseExamples["previewEmployeeTransfer"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer/preview", () => HttpResponse.json(responseExamples["previewEmployeeTransfer"]["404"], { status: 404 })),
    "422": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer/preview", () => HttpResponse.json(responseExamples["previewEmployeeTransfer"]["422"], { status: 422 })),
  },
  "refreshSession": {
    "401": {
      "auth_required": http.post("*/api/v1/session/refresh", () => HttpResponse.json(namedResponseExamples["refreshSession"]["401"]["auth_required"], { status: 401 })),
      "auth_session_revoked": http.post("*/api/v1/session/refresh", () => HttpResponse.json(namedResponseExamples["refreshSession"]["401"]["auth_session_revoked"], { status: 401 })),
    },
  },
  "reorderDictionaryItems": {
    "403": http.put("*/api/v1/tenant/dictionaries/types/:type_id/items/order", () => HttpResponse.json(responseExamples["reorderDictionaryItems"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/tenant/dictionaries/types/:type_id/items/order", () => HttpResponse.json(responseExamples["reorderDictionaryItems"]["404"], { status: 404 })),
    "409": http.put("*/api/v1/tenant/dictionaries/types/:type_id/items/order", () => HttpResponse.json(responseExamples["reorderDictionaryItems"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/dictionaries/types/:type_id/items/order", () => HttpResponse.json(responseExamples["reorderDictionaryItems"]["422"], { status: 422 })),
  },
  "resetPlatformAdminPassword": {
    "401": http.post("*/api/v1/platform/admins/:account_id/reset-password", () => HttpResponse.json(responseExamples["resetPlatformAdminPassword"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/admins/:account_id/reset-password", () => HttpResponse.json(responseExamples["resetPlatformAdminPassword"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/admins/:account_id/reset-password", () => HttpResponse.json(responseExamples["resetPlatformAdminPassword"]["404"], { status: 404 })),
  },
  "retryEmployeeExport": {
    "401": http.post("*/api/v1/tenant/users/exports/:export_id/retry", () => HttpResponse.json(responseExamples["retryEmployeeExport"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/users/exports/:export_id/retry", () => HttpResponse.json(responseExamples["retryEmployeeExport"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/users/exports/:export_id/retry", () => HttpResponse.json(responseExamples["retryEmployeeExport"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/users/exports/:export_id/retry", () => HttpResponse.json(responseExamples["retryEmployeeExport"]["409"], { status: 409 })),
  },
  "retryTenantProvisioning": {
    "401": http.post("*/api/v1/platform/tenants/:tenant_id/provisioning/retry", () => HttpResponse.json(responseExamples["retryTenantProvisioning"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/tenants/:tenant_id/provisioning/retry", () => HttpResponse.json(responseExamples["retryTenantProvisioning"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/tenants/:tenant_id/provisioning/retry", () => HttpResponse.json(responseExamples["retryTenantProvisioning"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/platform/tenants/:tenant_id/provisioning/retry", () => HttpResponse.json(responseExamples["retryTenantProvisioning"]["409"], { status: 409 })),
  },
  "revokeMyOtherSessions": {
    "401": http.post("*/api/v1/profile/sessions/revoke-others", () => HttpResponse.json(responseExamples["revokeMyOtherSessions"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/profile/sessions/revoke-others", () => HttpResponse.json(responseExamples["revokeMyOtherSessions"]["403"], { status: 403 })),
  },
  "revokeMySession": {
    "401": http.post("*/api/v1/profile/sessions/:session_id/revoke", () => HttpResponse.json(responseExamples["revokeMySession"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/profile/sessions/:session_id/revoke", () => HttpResponse.json(responseExamples["revokeMySession"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/profile/sessions/:session_id/revoke", () => HttpResponse.json(responseExamples["revokeMySession"]["404"], { status: 404 })),
    "422": http.post("*/api/v1/profile/sessions/:session_id/revoke", () => HttpResponse.json(responseExamples["revokeMySession"]["422"], { status: 422 })),
  },
  "transferEmployee": {
    "401": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer", () => HttpResponse.json(responseExamples["transferEmployee"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer", () => HttpResponse.json(responseExamples["transferEmployee"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer", () => HttpResponse.json(responseExamples["transferEmployee"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer", () => HttpResponse.json(responseExamples["transferEmployee"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer", () => HttpResponse.json(responseExamples["transferEmployee"]["422"], { status: 422 })),
  },
  "updateDepartment": {
    "401": http.put("*/api/v1/tenant/org/departments/:department_id", () => HttpResponse.json(responseExamples["updateDepartment"]["401"], { status: 401 })),
    "403": http.put("*/api/v1/tenant/org/departments/:department_id", () => HttpResponse.json(responseExamples["updateDepartment"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/tenant/org/departments/:department_id", () => HttpResponse.json(responseExamples["updateDepartment"]["404"], { status: 404 })),
    "409": http.put("*/api/v1/tenant/org/departments/:department_id", () => HttpResponse.json(responseExamples["updateDepartment"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/org/departments/:department_id", () => HttpResponse.json(responseExamples["updateDepartment"]["422"], { status: 422 })),
  },
  "updateDictionaryItem": {
    "403": http.put("*/api/v1/tenant/dictionaries/items/:item_id", () => HttpResponse.json(responseExamples["updateDictionaryItem"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/tenant/dictionaries/items/:item_id", () => HttpResponse.json(responseExamples["updateDictionaryItem"]["404"], { status: 404 })),
    "409": http.put("*/api/v1/tenant/dictionaries/items/:item_id", () => HttpResponse.json(responseExamples["updateDictionaryItem"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/dictionaries/items/:item_id", () => HttpResponse.json(responseExamples["updateDictionaryItem"]["422"], { status: 422 })),
  },
  "updateDictionaryType": {
    "403": http.put("*/api/v1/tenant/dictionaries/types/:type_id", () => HttpResponse.json(responseExamples["updateDictionaryType"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/tenant/dictionaries/types/:type_id", () => HttpResponse.json(responseExamples["updateDictionaryType"]["404"], { status: 404 })),
    "409": http.put("*/api/v1/tenant/dictionaries/types/:type_id", () => HttpResponse.json(responseExamples["updateDictionaryType"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/dictionaries/types/:type_id", () => HttpResponse.json(responseExamples["updateDictionaryType"]["422"], { status: 422 })),
  },
  "updateDictionaryTypeStatus": {
    "403": http.post("*/api/v1/tenant/dictionaries/types/:type_id/status", () => HttpResponse.json(responseExamples["updateDictionaryTypeStatus"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/dictionaries/types/:type_id/status", () => HttpResponse.json(responseExamples["updateDictionaryTypeStatus"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/dictionaries/types/:type_id/status", () => HttpResponse.json(responseExamples["updateDictionaryTypeStatus"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/dictionaries/types/:type_id/status", () => HttpResponse.json(responseExamples["updateDictionaryTypeStatus"]["422"], { status: 422 })),
  },
  "updateEmployee": {
    "401": http.put("*/api/v1/tenant/users/employees/:employee_id", () => HttpResponse.json(responseExamples["updateEmployee"]["401"], { status: 401 })),
    "403": http.put("*/api/v1/tenant/users/employees/:employee_id", () => HttpResponse.json(responseExamples["updateEmployee"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/tenant/users/employees/:employee_id", () => HttpResponse.json(responseExamples["updateEmployee"]["404"], { status: 404 })),
    "409": http.put("*/api/v1/tenant/users/employees/:employee_id", () => HttpResponse.json(responseExamples["updateEmployee"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/users/employees/:employee_id", () => HttpResponse.json(responseExamples["updateEmployee"]["422"], { status: 422 })),
  },
  "updateMyProfile": {
    "401": http.put("*/api/v1/profile/me", () => HttpResponse.json(responseExamples["updateMyProfile"]["401"], { status: 401 })),
    "403": http.put("*/api/v1/profile/me", () => HttpResponse.json(responseExamples["updateMyProfile"]["403"], { status: 403 })),
    "422": http.put("*/api/v1/profile/me", () => HttpResponse.json(responseExamples["updateMyProfile"]["422"], { status: 422 })),
  },
  "updatePlan": {
    "401": http.put("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["updatePlan"]["401"], { status: 401 })),
    "403": http.put("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["updatePlan"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["updatePlan"]["404"], { status: 404 })),
    "409": http.put("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["updatePlan"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["updatePlan"]["422"], { status: 422 })),
  },
  "updatePlanStatus": {
    "401": http.put("*/api/v1/platform/plans/:plan_id/status", () => HttpResponse.json(responseExamples["updatePlanStatus"]["401"], { status: 401 })),
    "403": http.put("*/api/v1/platform/plans/:plan_id/status", () => HttpResponse.json(responseExamples["updatePlanStatus"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/platform/plans/:plan_id/status", () => HttpResponse.json(responseExamples["updatePlanStatus"]["404"], { status: 404 })),
  },
  "updatePlatformAdminStatus": {
    "401": http.put("*/api/v1/platform/admins/:account_id/status", () => HttpResponse.json(responseExamples["updatePlatformAdminStatus"]["401"], { status: 401 })),
    "403": http.put("*/api/v1/platform/admins/:account_id/status", () => HttpResponse.json(responseExamples["updatePlatformAdminStatus"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/platform/admins/:account_id/status", () => HttpResponse.json(responseExamples["updatePlatformAdminStatus"]["404"], { status: 404 })),
    "409": http.put("*/api/v1/platform/admins/:account_id/status", () => HttpResponse.json(responseExamples["updatePlatformAdminStatus"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/platform/admins/:account_id/status", () => HttpResponse.json(responseExamples["updatePlatformAdminStatus"]["422"], { status: 422 })),
  },
  "updatePlatformSettings": {
    "409": http.put("*/api/v1/platform/settings", () => HttpResponse.json(responseExamples["updatePlatformSettings"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/platform/settings", () => HttpResponse.json(responseExamples["updatePlatformSettings"]["422"], { status: 422 })),
  },
  "updateRole": {
    "401": http.put("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["updateRole"]["401"], { status: 401 })),
    "403": http.put("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["updateRole"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["updateRole"]["404"], { status: 404 })),
    "409": http.put("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["updateRole"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["updateRole"]["422"], { status: 422 })),
  },
  "updateTenantExpiry": {
    "401": http.put("*/api/v1/platform/tenants/:tenant_id/expiry", () => HttpResponse.json(responseExamples["updateTenantExpiry"]["401"], { status: 401 })),
    "403": http.put("*/api/v1/platform/tenants/:tenant_id/expiry", () => HttpResponse.json(responseExamples["updateTenantExpiry"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/platform/tenants/:tenant_id/expiry", () => HttpResponse.json(responseExamples["updateTenantExpiry"]["404"], { status: 404 })),
    "422": http.put("*/api/v1/platform/tenants/:tenant_id/expiry", () => HttpResponse.json(responseExamples["updateTenantExpiry"]["422"], { status: 422 })),
  },
  "updateTenantPlan": {
    "401": http.put("*/api/v1/platform/tenants/:tenant_id/plan", () => HttpResponse.json(responseExamples["updateTenantPlan"]["401"], { status: 401 })),
    "403": http.put("*/api/v1/platform/tenants/:tenant_id/plan", () => HttpResponse.json(responseExamples["updateTenantPlan"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/platform/tenants/:tenant_id/plan", () => HttpResponse.json(responseExamples["updateTenantPlan"]["404"], { status: 404 })),
    "422": http.put("*/api/v1/platform/tenants/:tenant_id/plan", () => HttpResponse.json(responseExamples["updateTenantPlan"]["422"], { status: 422 })),
  },
  "updateTenantSettings": {
    "409": http.put("*/api/v1/tenant/settings", () => HttpResponse.json(responseExamples["updateTenantSettings"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/settings", () => HttpResponse.json(responseExamples["updateTenantSettings"]["422"], { status: 422 })),
  },
} as const

export const handlers = [
  http.put("*/api/v1/tenant/dictionaries/types/:type_id/items/order", () => HttpResponse.json(responseExamples["reorderDictionaryItems"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/users/employees/:employee_id/transfer/preview", () => HttpResponse.json(responseExamples["previewEmployeeTransfer"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/dictionaries/types/:type_id/items", () => HttpResponse.json(responseExamples["createDictionaryItem"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/dictionaries/types/:type_id/status", () => HttpResponse.json(responseExamples["updateDictionaryTypeStatus"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/org/departments/:department_id/move", () => HttpResponse.json(responseExamples["moveDepartment"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/users/employees/:employee_id/disable", () => HttpResponse.json(responseExamples["disableEmployee"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/users/employees/:employee_id/enable", () => HttpResponse.json(responseExamples["enableEmployee"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/users/employees/:employee_id/transfer", () => HttpResponse.json(responseExamples["transferEmployee"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/users/exports/:export_id/file", () => new HttpResponse(Uint8Array.from(atob(responseExamples["downloadEmployeeExport"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" } })),
  http.post("*/api/v1/tenant/users/exports/:export_id/retry", () => HttpResponse.json(responseExamples["retryEmployeeExport"]["202"], { status: 202 })),
  http.delete("*/api/v1/tenant/dictionaries/items/:item_id", () => new HttpResponse(null, { status: 204 })),
  http.put("*/api/v1/tenant/dictionaries/items/:item_id", () => HttpResponse.json(responseExamples["updateDictionaryItem"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/dictionaries/types/:type_id", () => new HttpResponse(null, { status: 204 })),
  http.get("*/api/v1/tenant/dictionaries/types/:type_id", () => HttpResponse.json(responseExamples["getDictionaryType"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/dictionaries/types/:type_id", () => HttpResponse.json(responseExamples["updateDictionaryType"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/org/departments/:department_id", () => new HttpResponse(null, { status: 204 })),
  http.put("*/api/v1/tenant/org/departments/:department_id", () => HttpResponse.json(responseExamples["updateDepartment"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/roles/assignments/:assignment_id", () => new HttpResponse(null, { status: 204 })),
  http.get("*/api/v1/tenant/users/employees/:employee_id", () => HttpResponse.json(responseExamples["getEmployee"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/users/employees/:employee_id", () => HttpResponse.json(responseExamples["updateEmployee"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/users/exports/:export_id", () => HttpResponse.json(responseExamples["getEmployeeExport"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/audit-logs/exports", () => new HttpResponse(Uint8Array.from(atob(responseExamples["exportPlatformAuditLogs"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" } })),
  http.get("*/api/v1/platform/plans/permission-options", () => HttpResponse.json(responseExamples["listPlanPermissionOptions"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/tenants/admin-candidates", () => HttpResponse.json(responseExamples["listTenantAdminCandidates"]["200"], { status: 200 })),
  http.post("*/api/v1/profile/sessions/revoke-others", () => HttpResponse.json(responseExamples["revokeMyOtherSessions"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/audit-events/exports", () => new HttpResponse(Uint8Array.from(atob(responseExamples["exportTenantAuditEvents"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" } })),
  http.get("*/api/v1/tenant/dictionaries/types", () => HttpResponse.json(responseExamples["listDictionaryTypes"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/dictionaries/types", () => HttpResponse.json(responseExamples["createDictionaryType"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/files/usage", () => HttpResponse.json(responseExamples["getTenantStorageUsage"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/org/departments", () => HttpResponse.json(responseExamples["getDepartmentTree"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/org/departments", () => HttpResponse.json(responseExamples["createDepartment"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/roles/assignments", () => HttpResponse.json(responseExamples["createRoleAssignment"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/roles/field-catalog", () => HttpResponse.json(responseExamples["listFieldCatalog"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/roles/permission-catalog", () => HttpResponse.json(responseExamples["listPermissionCatalog"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/users/employees", () => HttpResponse.json(responseExamples["listEmployees"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/users/employees", () => HttpResponse.json(responseExamples["createEmployee"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/users/exports", () => HttpResponse.json(responseExamples["createEmployeeExport"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/users/filter-options", () => HttpResponse.json(responseExamples["listEmployeeFilterOptions"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/tenants/:tenant_id/provisioning/abandon", () => new HttpResponse(null, { status: 204 })),
  http.post("*/api/v1/platform/tenants/:tenant_id/provisioning/retry", () => HttpResponse.json(responseExamples["retryTenantProvisioning"]["202"], { status: 202 })),
  http.post("*/api/v1/platform/admins/:account_id/force-logout", () => new HttpResponse(null, { status: 204 })),
  http.post("*/api/v1/platform/admins/:account_id/reset-password", () => HttpResponse.json(responseExamples["resetPlatformAdminPassword"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/admins/:account_id/status", () => HttpResponse.json(responseExamples["updatePlatformAdminStatus"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/plans/:plan_id/status", () => HttpResponse.json(responseExamples["updatePlanStatus"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/tenants/:tenant_id/disable", () => HttpResponse.json(responseExamples["disableTenant"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/tenants/:tenant_id/enable", () => HttpResponse.json(responseExamples["enableTenant"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/tenants/:tenant_id/expiry", () => HttpResponse.json(responseExamples["updateTenantExpiry"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/tenants/:tenant_id/plan", () => HttpResponse.json(responseExamples["updateTenantPlan"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/tenants/:tenant_id/provisioning", () => HttpResponse.json(responseExamples["getTenantProvisioning"]["200"], { status: 200 })),
  http.post("*/api/v1/profile/sessions/:session_id/revoke", () => new HttpResponse(null, { status: 204 })),
  http.get("*/api/v1/me/tasks/:task_id", () => HttpResponse.json(responseExamples["getMyTask"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["getPlan"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["updatePlan"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/tenants/:tenant_id", () => HttpResponse.json(responseExamples["getTenant"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/roles/:role_id", () => new HttpResponse(null, { status: 204 })),
  http.get("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["getRole"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["updateRole"]["200"], { status: 200 })),
  http.get("*/api/v1/events/stream", () => new HttpResponse(responseExamples["openEventStream"]["200"], { status: 200, headers: { 'Content-Type': 'text/event-stream; charset=utf-8' } })),
  http.get("*/api/v1/me/tasks", () => HttpResponse.json(responseExamples["listMyTasks"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/admins", () => HttpResponse.json(responseExamples["listPlatformAdmins"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/audit-actions", () => HttpResponse.json(responseExamples["listPlatformAuditActions"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/audit-logs", () => HttpResponse.json(responseExamples["listPlatformAuditLogs"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["listPlans"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["createPlan"]["201"], { status: 201 })),
  http.get("*/api/v1/platform/settings", () => HttpResponse.json(responseExamples["getPlatformSettings"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/settings", () => HttpResponse.json(responseExamples["updatePlatformSettings"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/tasks", () => HttpResponse.json(responseExamples["listPlatformTasks"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/tenants", () => HttpResponse.json(responseExamples["listTenants"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/tenants", () => HttpResponse.json(responseExamples["createTenant"]["202"], { status: 202 })),
  http.get("*/api/v1/profile/me", () => HttpResponse.json(responseExamples["getMyProfile"]["200"], { status: 200 })),
  http.put("*/api/v1/profile/me", () => HttpResponse.json(responseExamples["updateMyProfile"]["200"], { status: 200 })),
  http.get("*/api/v1/profile/sessions", () => HttpResponse.json(responseExamples["listMySessions"]["200"], { status: 200 })),
  http.post("*/api/v1/session/login", () => HttpResponse.json(responseExamples["login"]["200"], { status: 200 })),
  http.post("*/api/v1/session/logout", () => new HttpResponse(null, { status: 204 })),
  http.get("*/api/v1/session/me", () => HttpResponse.json(responseExamples["getCurrentSession"]["200"], { status: 200 })),
  http.post("*/api/v1/session/password", () => HttpResponse.json(responseExamples["changePassword"]["200"], { status: 200 })),
  http.post("*/api/v1/session/platform", () => HttpResponse.json(responseExamples["enterPlatform"]["200"], { status: 200 })),
  http.post("*/api/v1/session/refresh", () => HttpResponse.json(responseExamples["refreshSession"]["200"], { status: 200 })),
  http.post("*/api/v1/session/tenant", () => HttpResponse.json(responseExamples["enterTenant"]["200"], { status: 200 })),
  http.get("*/api/v1/session/tenants", () => HttpResponse.json(responseExamples["listMyTenants"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/audit-actions", () => HttpResponse.json(responseExamples["listTenantAuditActions"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/audit-events", () => HttpResponse.json(responseExamples["listTenantAuditEvents"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/files", () => HttpResponse.json(responseExamples["listTenantFiles"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/roles", () => HttpResponse.json(responseExamples["listRoles"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/roles", () => HttpResponse.json(responseExamples["createRole"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/settings", () => HttpResponse.json(responseExamples["getTenantSettings"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/settings", () => HttpResponse.json(responseExamples["updateTenantSettings"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/tasks", () => HttpResponse.json(responseExamples["listTenantTasks"]["200"], { status: 200 })),
  http.get("*/api/v1/health", () => HttpResponse.json(responseExamples["getHealth"]["200"], { status: 200 })),
]
