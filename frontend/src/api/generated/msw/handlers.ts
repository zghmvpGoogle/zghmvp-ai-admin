// 由 scripts/gen-msw.ts 从 backend/openapi.json 的契约样例生成，禁止手改
import { http, HttpResponse } from 'msw'

export const responseExamples = {
  "changePassword": {
    "200": {
      "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJzdiI6Mn0.signature",
      "expires_in": 900,
      "next_step": "tenant_selection"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录"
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
      "message": "请先登录"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作"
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
  "enterPlatform": {
    "200": {
      "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJzdiI6M30.signature",
      "expires_in": 900
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号不具备可用的平台管理员身份"
    }
  },
  "forcePlatformAdminLogout": {
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录"
    },
    "403": {
      "code": "TENANT_SELECTION_REQUIRED",
      "message": "请先进入平台管理工作区"
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "未找到指定的平台管理员"
    },
    "409": {
      "code": "LAST_PLATFORM_ADMIN",
      "message": "至少需保留一名可用平台管理员，无法执行该操作"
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
      "menus": [],
      "permissions": []
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录"
    }
  },
  "getHealth": {
    "200": {
      "status": "ok"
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
      "message": "请先登录"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作"
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "功能套餐不存在"
    }
  },
  "listPlanPermissionOptions": {
    "200": [],
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作"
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
      "message": "请先登录"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作"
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
      "message": "请先登录"
    },
    "403": {
      "code": "TENANT_SELECTION_REQUIRED",
      "message": "请先进入平台管理工作区"
    }
  },
  "login": {
    "200": {
      "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEifQ.signature",
      "expires_in": 900,
      "next_step": "password_change"
    },
    "401": {
      "code": "AUTH_INVALID_CREDENTIALS",
      "message": "账号或密码错误"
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
      "message": "请先登录"
    }
  },
  "refreshSession": {
    "200": {
      "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJzdiI6MX0.signature",
      "expires_in": 900
    }
  },
  "resetPlatformAdminPassword": {
    "200": {
      "temporary_password": "Temp#Sample92Km!"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录"
    },
    "403": {
      "code": "TENANT_SELECTION_REQUIRED",
      "message": "请先进入平台管理工作区"
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "未找到指定的平台管理员"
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
      "message": "请先登录"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作"
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "功能套餐不存在"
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
      "message": "请先登录"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权执行此操作"
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "功能套餐不存在"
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
      "message": "请先登录"
    },
    "403": {
      "code": "TENANT_SELECTION_REQUIRED",
      "message": "请先进入平台管理工作区"
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "未找到指定的平台管理员"
    },
    "409": {
      "code": "LAST_PLATFORM_ADMIN",
      "message": "至少需保留一名可用平台管理员，无法执行该操作"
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
  }
} as const

export const namedResponseExamples = {
  "refreshSession": {
    "401": {
      "auth_required": {
        "code": "AUTH_REQUIRED",
        "message": "请先登录"
      },
      "auth_session_revoked": {
        "code": "AUTH_SESSION_REVOKED",
        "message": "当前会话已失效，请重新登录"
      }
    }
  }
} as const

export const errorHandlers = {
  "changePassword": {
    "401": http.post("*/api/v1/session/password", () => HttpResponse.json(responseExamples["changePassword"]["401"], { status: 401 })),
    "422": http.post("*/api/v1/session/password", () => HttpResponse.json(responseExamples["changePassword"]["422"], { status: 422 })),
  },
  "createPlan": {
    "401": http.post("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["createPlan"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["createPlan"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["createPlan"]["422"], { status: 422 })),
  },
  "enterPlatform": {
    "401": http.post("*/api/v1/session/platform", () => HttpResponse.json(responseExamples["enterPlatform"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/session/platform", () => HttpResponse.json(responseExamples["enterPlatform"]["403"], { status: 403 })),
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
  "getPlan": {
    "401": http.get("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["getPlan"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["getPlan"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["getPlan"]["404"], { status: 404 })),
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
  "login": {
    "401": http.post("*/api/v1/session/login", () => HttpResponse.json(responseExamples["login"]["401"], { status: 401 })),
    "422": http.post("*/api/v1/session/login", () => HttpResponse.json(responseExamples["login"]["422"], { status: 422 })),
    "429": http.post("*/api/v1/session/login", () => HttpResponse.json(responseExamples["login"]["429"], { status: 429 })),
  },
  "logout": {
    "401": http.post("*/api/v1/session/logout", () => HttpResponse.json(responseExamples["logout"]["401"], { status: 401 })),
  },
  "refreshSession": {
    "401": {
      "auth_required": http.post("*/api/v1/session/refresh", () => HttpResponse.json(namedResponseExamples["refreshSession"]["401"]["auth_required"], { status: 401 })),
      "auth_session_revoked": http.post("*/api/v1/session/refresh", () => HttpResponse.json(namedResponseExamples["refreshSession"]["401"]["auth_session_revoked"], { status: 401 })),
    },
  },
  "resetPlatformAdminPassword": {
    "401": http.post("*/api/v1/platform/admins/:account_id/reset-password", () => HttpResponse.json(responseExamples["resetPlatformAdminPassword"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/admins/:account_id/reset-password", () => HttpResponse.json(responseExamples["resetPlatformAdminPassword"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/admins/:account_id/reset-password", () => HttpResponse.json(responseExamples["resetPlatformAdminPassword"]["404"], { status: 404 })),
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
} as const

export const handlers = [
  http.get("*/api/v1/platform/plans/permission-options", () => HttpResponse.json(responseExamples["listPlanPermissionOptions"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/admins/:account_id/force-logout", () => new HttpResponse(null, { status: 204 })),
  http.post("*/api/v1/platform/admins/:account_id/reset-password", () => HttpResponse.json(responseExamples["resetPlatformAdminPassword"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/admins/:account_id/status", () => HttpResponse.json(responseExamples["updatePlatformAdminStatus"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/plans/:plan_id/status", () => HttpResponse.json(responseExamples["updatePlanStatus"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["getPlan"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["updatePlan"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/admins", () => HttpResponse.json(responseExamples["listPlatformAdmins"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["listPlans"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["createPlan"]["201"], { status: 201 })),
  http.post("*/api/v1/session/login", () => HttpResponse.json(responseExamples["login"]["200"], { status: 200 })),
  http.post("*/api/v1/session/logout", () => new HttpResponse(null, { status: 204 })),
  http.get("*/api/v1/session/me", () => HttpResponse.json(responseExamples["getCurrentSession"]["200"], { status: 200 })),
  http.post("*/api/v1/session/password", () => HttpResponse.json(responseExamples["changePassword"]["200"], { status: 200 })),
  http.post("*/api/v1/session/platform", () => HttpResponse.json(responseExamples["enterPlatform"]["200"], { status: 200 })),
  http.post("*/api/v1/session/refresh", () => HttpResponse.json(responseExamples["refreshSession"]["200"], { status: 200 })),
  http.get("*/api/v1/health", () => HttpResponse.json(responseExamples["getHealth"]["200"], { status: 200 })),
]
