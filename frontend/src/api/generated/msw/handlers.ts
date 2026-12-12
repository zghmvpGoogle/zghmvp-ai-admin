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
  "abortMultipartUpload": {
    "200": {
      "session_id": "00000000-0000-4000-8000-000000000702",
      "status": "aborted",
      "released_bytes": 10485760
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
      "message": "分片上传会话不存在或无权访问",
      "detail": null
    },
    "409": {
      "code": "MULTIPART_UPLOAD_STATE_CONFLICT",
      "message": "该分片上传会话已结束，无法继续操作",
      "detail": null
    }
  },
  "acknowledgeMyAnnouncement": {
    "200": {
      "version_id": "00000000-0000-4000-8000-000000000802",
      "acknowledged_at": "2026-12-06T08:00:00Z"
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
      "message": "公告不存在",
      "detail": null
    },
    "409": {
      "code": "ANNOUNCEMENT_MIN_READ_NOT_MET",
      "message": "请至少阅读满 5 秒后再确认（剩余 3 秒）",
      "detail": {
        "reason": "too_early",
        "ack_available_at": "2026-12-06T08:00:05+00:00",
        "remaining_seconds": 3
      }
    }
  },
  "acknowledgeMyNotification": {
    "200": {
      "notification_id": "00000000-0000-4000-8000-000000000501",
      "acknowledged_at": "2026-12-06T08:05:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "TENANT_SELECTION_REQUIRED",
      "message": "请先选择租户或进入平台管理后再继续操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "通知不存在",
      "detail": null
    }
  },
  "addUserGroupMembers": {
    "200": {
      "group_id": "00000000-0000-4000-8000-000000000501",
      "code": "east_sales_ops",
      "name": "华东销售运营组",
      "member_count": 1,
      "role_assignment_count": 1,
      "updated_at": "2026-12-05T10:00:00Z",
      "description": "负责华东大区日常数据维护",
      "version": 1,
      "members": [
        {
          "employee_id": "00000000-0000-4000-8000-000000000301",
          "display_name": "张明",
          "primary_department_name": "销售一部"
        }
      ],
      "hidden_member_count": 0,
      "role_assignments": [
        {
          "assignment_id": "00000000-0000-4000-8000-000000000502",
          "role": {
            "role_id": "00000000-0000-4000-8000-000000000402",
            "code": "dept_manager",
            "name": "部门经理"
          },
          "department": {
            "department_id": "00000000-0000-4000-8000-000000000203",
            "name": "华东大区"
          },
          "expires_at": null,
          "expired": false
        }
      ]
    },
    "403": {
      "code": "GRANT_EXCEEDS_OPERATOR",
      "message": "超出您本人的授权范围",
      "detail": {
        "permission_code": "user:employee:export",
        "department_id": "00000000-0000-4000-8000-000000000203"
      }
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "用户组不存在",
      "detail": null
    },
    "409": {
      "code": "SOD_CONFLICT",
      "message": "违反职责分离规则",
      "detail": {
        "rule_id": "00000000-0000-4000-8000-000000000501",
        "permission_codes": [
          "user:employee:edit",
          "user:employee:export"
        ]
      }
    }
  },
  "applyPermissionTemplate": {
    "200": {
      "created": {
        "role_assignments": 1,
        "group_memberships": 0,
        "direct_grants": 0,
        "deny_rules": 0
      },
      "skipped_existing": 0
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "GRANT_EXCEEDS_OPERATOR",
      "message": "拟授予权限超出操作人本人有效授权范围",
      "detail": {
        "permission_code": "user:employee:export",
        "department_id": "00000000-0000-4000-8000-000000000203"
      }
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "目标资源不存在",
      "detail": null
    },
    "409": {
      "code": "SOD_CONFLICT",
      "message": "违反职责分离规则，不能同时持有互斥权限",
      "detail": {
        "rule_id": "00000000-0000-4000-8000-000000000604",
        "permission_codes": [
          "user:employee:edit",
          "user:employee:export"
        ]
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
          }
        ]
      }
    }
  },
  "approvePlatformApproval": {
    "200": {
      "approval_id": "00000000-0000-4000-8000-000000000801",
      "scope": "platform",
      "action": "ban_platform_account",
      "mode": "platform_web_dual",
      "status": "pending",
      "tenant_id": null,
      "tenant_code": null,
      "tenant_name": null,
      "target_key": "account:00000000-0000-4000-8000-000000000002",
      "target_snapshot": {
        "account_id": "00000000-0000-4000-8000-000000000002",
        "username": "operator_a",
        "display_name": "运营人员",
        "email": "operator_a@example.com"
      },
      "initiator": {
        "account_id": "00000000-0000-4000-8000-000000000001",
        "username": "admin",
        "display_name": "平台管理员"
      },
      "created_at": "2026-12-05T10:00:00Z",
      "expires_at": "2026-12-06T10:00:00Z",
      "can_approve": false,
      "cannot_approve_reason": "不能审批本人发起的高危申请",
      "export_download": null,
      "reason": "账号存在异常操作，需封禁处理",
      "payload": {
        "account_id": "00000000-0000-4000-8000-000000000002"
      },
      "decided_by": null,
      "decided_at": null,
      "decision_channel": null,
      "decision_comment": null,
      "cli_operator": null,
      "cli_os_user": null,
      "cli_hostname": null,
      "executed_at": null,
      "execution_result": null,
      "failure_reason": null,
      "version": 1
    },
    "403": {
      "code": "APPROVAL_SELF_REVIEW",
      "message": "不能审批本人发起的高危申请",
      "detail": {
        "reason": "same_account"
      }
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "高危审批单不存在",
      "detail": null
    },
    "409": {
      "code": "APPROVAL_STATE_CONFLICT",
      "message": "该目标已有待处理的高危审批单",
      "detail": {
        "status": "pending",
        "reason": "duplicate_pending"
      }
    }
  },
  "approveTenantApproval": {
    "200": {
      "approval_id": "00000000-0000-4000-8000-000000000801",
      "scope": "tenant",
      "action": "grant_tenant_admin",
      "mode": "tenant_dual",
      "status": "pending",
      "tenant_id": "00000000-0000-4000-8000-000000000101",
      "tenant_code": "alpha",
      "tenant_name": "阿尔法集团",
      "target_key": "employee:00000000-0000-4000-8000-000000000002",
      "target_snapshot": {
        "employee_id": "00000000-0000-4000-8000-000000000002",
        "account_id": "00000000-0000-4000-8000-000000000001",
        "display_name": "李华",
        "employee_no": "E002"
      },
      "initiator": {
        "account_id": "00000000-0000-4000-8000-000000000001",
        "username": "zhangming",
        "display_name": "张明"
      },
      "created_at": "2026-12-05T10:00:00Z",
      "expires_at": "2026-12-06T10:00:00Z",
      "can_approve": true,
      "cannot_approve_reason": null,
      "export_download": null,
      "reason": "增补第二名租户管理员",
      "payload": {
        "employee_id": "00000000-0000-4000-8000-000000000002",
        "account_id": "00000000-0000-4000-8000-000000000001"
      },
      "decided_by": null,
      "decided_at": null,
      "decision_channel": null,
      "decision_comment": null,
      "cli_operator": null,
      "cli_os_user": null,
      "cli_hostname": null,
      "executed_at": null,
      "execution_result": null,
      "failure_reason": null,
      "version": 1
    },
    "403": {
      "code": "APPROVAL_SELF_REVIEW",
      "message": "不能审批本人发起的高危申请",
      "detail": {
        "reason": "same_account"
      }
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "高危审批单不存在",
      "detail": null
    },
    "409": {
      "code": "APPROVAL_STATE_CONFLICT",
      "message": "该目标已有待处理的高危审批单",
      "detail": {
        "status": "pending",
        "reason": "duplicate_pending"
      }
    }
  },
  "cancelAccessReviewCampaign": {
    "200": {
      "campaign_id": "00000000-0000-4000-8000-000000000901",
      "period_code": "2026-Q4",
      "title": "2026-Q4 季度权限复核",
      "trigger_mode": "manual",
      "status": "cancelled",
      "total_items": 4,
      "decided_items": 1,
      "pending_items": 3,
      "version": 2,
      "created_by_employee_id": "00000000-0000-4000-8000-000000000302",
      "created_by_display_name": "租户管理员",
      "completed_at": null,
      "created_at": "2026-12-09T10:00:00Z",
      "updated_at": "2026-12-09T10:00:00Z"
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
      "message": "权限复核批次不存在",
      "detail": null
    },
    "409": {
      "code": "ACCESS_REVIEW_STATE_CONFLICT",
      "message": "该权限复核批次已结束，无法继续操作",
      "detail": null
    }
  },
  "cancelPlatformApproval": {
    "200": {
      "approval_id": "00000000-0000-4000-8000-000000000801",
      "scope": "platform",
      "action": "ban_platform_account",
      "mode": "platform_web_dual",
      "status": "pending",
      "tenant_id": null,
      "tenant_code": null,
      "tenant_name": null,
      "target_key": "account:00000000-0000-4000-8000-000000000002",
      "target_snapshot": {
        "account_id": "00000000-0000-4000-8000-000000000002",
        "username": "operator_a",
        "display_name": "运营人员",
        "email": "operator_a@example.com"
      },
      "initiator": {
        "account_id": "00000000-0000-4000-8000-000000000001",
        "username": "admin",
        "display_name": "平台管理员"
      },
      "created_at": "2026-12-05T10:00:00Z",
      "expires_at": "2026-12-06T10:00:00Z",
      "can_approve": false,
      "cannot_approve_reason": "不能审批本人发起的高危申请",
      "export_download": null,
      "reason": "账号存在异常操作，需封禁处理",
      "payload": {
        "account_id": "00000000-0000-4000-8000-000000000002"
      },
      "decided_by": null,
      "decided_at": null,
      "decision_channel": null,
      "decision_comment": null,
      "cli_operator": null,
      "cli_os_user": null,
      "cli_hostname": null,
      "executed_at": null,
      "execution_result": null,
      "failure_reason": null,
      "version": 1
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "高危审批单不存在",
      "detail": null
    },
    "409": {
      "code": "APPROVAL_STATE_CONFLICT",
      "message": "该目标已有待处理的高危审批单",
      "detail": {
        "status": "pending",
        "reason": "duplicate_pending"
      }
    }
  },
  "cancelTenantApproval": {
    "200": {
      "approval_id": "00000000-0000-4000-8000-000000000801",
      "scope": "tenant",
      "action": "grant_tenant_admin",
      "mode": "tenant_dual",
      "status": "pending",
      "tenant_id": "00000000-0000-4000-8000-000000000101",
      "tenant_code": "alpha",
      "tenant_name": "阿尔法集团",
      "target_key": "employee:00000000-0000-4000-8000-000000000002",
      "target_snapshot": {
        "employee_id": "00000000-0000-4000-8000-000000000002",
        "account_id": "00000000-0000-4000-8000-000000000001",
        "display_name": "李华",
        "employee_no": "E002"
      },
      "initiator": {
        "account_id": "00000000-0000-4000-8000-000000000001",
        "username": "zhangming",
        "display_name": "张明"
      },
      "created_at": "2026-12-05T10:00:00Z",
      "expires_at": "2026-12-06T10:00:00Z",
      "can_approve": true,
      "cannot_approve_reason": null,
      "export_download": null,
      "reason": "增补第二名租户管理员",
      "payload": {
        "employee_id": "00000000-0000-4000-8000-000000000002",
        "account_id": "00000000-0000-4000-8000-000000000001"
      },
      "decided_by": null,
      "decided_at": null,
      "decision_channel": null,
      "decision_comment": null,
      "cli_operator": null,
      "cli_os_user": null,
      "cli_hostname": null,
      "executed_at": null,
      "execution_result": null,
      "failure_reason": null,
      "version": 1
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "高危审批单不存在",
      "detail": null
    },
    "409": {
      "code": "APPROVAL_STATE_CONFLICT",
      "message": "该目标已有待处理的高危审批单",
      "detail": {
        "status": "pending",
        "reason": "duplicate_pending"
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
      "support_grant_id": null,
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
  "completeMultipartUpload": {
    "200": {
      "session_id": "00000000-0000-4000-8000-000000000702",
      "file_id": "00000000-0000-4000-8000-000000000701",
      "category": "staged_upload",
      "status": "staged",
      "original_name": "2026年度考核方案.pdf",
      "extension": "pdf",
      "mime_type": "application/pdf",
      "size_bytes": 10485760,
      "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "created_at": "2026-12-05T10:00:00Z"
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
      "message": "分片上传会话不存在或无权访问",
      "detail": null
    },
    "409": {
      "code": "MULTIPART_UPLOAD_STATE_CONFLICT",
      "message": "该分片上传会话已结束，无法继续操作",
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
  "confirmAnalysisPython": {
    "200": {
      "version": 1,
      "id": "00000000-0000-0000-0000-000000000001"
    }
  },
  "confirmAssessmentFormulaMetrics": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000954",
      "scheme_id": "00000000-0000-4000-8000-000000000951",
      "effective_month": "2026-12",
      "version_no": 1,
      "status": "pending_confirmation",
      "source_file_id": null,
      "data_source_id": null,
      "formula_definition": null,
      "definition_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "confirmed_metric_codes": [],
      "metric_confirmations": [],
      "all_metrics_confirmed": false,
      "trial_passed": false,
      "trial_passed_hash": null,
      "trial_summary": null,
      "extraction_error": null,
      "published_at": null,
      "published_by_name": null,
      "published_approval_id": null,
      "pending_approval_id": null,
      "row_version": 1,
      "created_by_employee_id": "00000000-0000-4000-8000-000000000953",
      "created_at": "2026-12-11T10:00:00Z",
      "updated_at": "2026-12-11T10:00:00Z"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    },
    "409": {
      "code": "ASSESSMENT_STATE_CONFLICT",
      "message": "已发布的考核公式版本已永久锁定，不可修改；请新建修订版本",
      "detail": {
        "status": "published",
        "reason": "published_immutable"
      }
    }
  },
  "copyAnnouncement": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000801",
      "status": "draft",
      "version": 1,
      "title": "系统维护通知",
      "summary": "本周日晚间例行维护",
      "content": {
        "type": "doc",
        "content": [
          {
            "type": "paragraph"
          }
        ]
      },
      "level": "important",
      "enforced": false,
      "min_read_seconds": 0,
      "targets": {
        "all": true,
        "departments": [],
        "roles": [],
        "groups": [],
        "employees": []
      },
      "scheduled_at": null,
      "expires_at": null,
      "pinned": false,
      "current_version_no": 0,
      "owner_id": "00000000-0000-4000-8000-000000000804",
      "owner_name": "管理员",
      "can_edit": true,
      "can_manage_collaborators": true,
      "revoked_at": null,
      "revoke_reason": null,
      "created_at": "2026-12-06T08:00:00Z",
      "updated_at": "2026-12-06T08:00:00Z",
      "versions": [],
      "collaborators": []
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "copyEmployeePermissions": {
    "200": {
      "created": {
        "role_assignments": 1,
        "group_memberships": 0,
        "direct_grants": 0,
        "deny_rules": 0
      },
      "skipped_existing": 0
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "GRANT_EXCEEDS_OPERATOR",
      "message": "拟授予权限超出操作人本人有效授权范围",
      "detail": {
        "permission_code": "user:employee:export",
        "department_id": "00000000-0000-4000-8000-000000000203"
      }
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "目标资源不存在",
      "detail": null
    },
    "409": {
      "code": "SOD_CONFLICT",
      "message": "违反职责分离规则，不能同时持有互斥权限",
      "detail": {
        "rule_id": "00000000-0000-4000-8000-000000000604",
        "permission_codes": [
          "user:employee:edit",
          "user:employee:export"
        ]
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
          }
        ]
      }
    }
  },
  "copyPlatformAnnouncement": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000801",
      "status": "draft",
      "version": 1,
      "title": "系统维护通知",
      "summary": "本周日晚间例行维护",
      "content": {
        "type": "doc",
        "content": [
          {
            "type": "paragraph"
          }
        ]
      },
      "level": "important",
      "enforced": false,
      "min_read_seconds": 0,
      "targets": {
        "all": true,
        "departments": [],
        "roles": [],
        "groups": [],
        "employees": []
      },
      "scheduled_at": null,
      "expires_at": null,
      "pinned": false,
      "current_version_no": 0,
      "owner_id": "00000000-0000-4000-8000-000000000804",
      "owner_name": "管理员",
      "can_edit": true,
      "can_manage_collaborators": true,
      "revoked_at": null,
      "revoke_reason": null,
      "created_at": "2026-12-06T08:00:00Z",
      "updated_at": "2026-12-06T08:00:00Z",
      "versions": [],
      "collaborators": []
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "createAccessReviewCampaign": {
    "201": {
      "campaign_id": "00000000-0000-4000-8000-000000000901",
      "period_code": "2026-Q4",
      "title": "2026-Q4 季度权限复核",
      "trigger_mode": "manual",
      "status": "in_progress",
      "total_items": 4,
      "decided_items": 1,
      "pending_items": 3,
      "version": 1,
      "created_by_employee_id": "00000000-0000-4000-8000-000000000302",
      "created_by_display_name": "租户管理员",
      "completed_at": null,
      "created_at": "2026-12-09T10:00:00Z",
      "updated_at": "2026-12-09T10:00:00Z",
      "visible_total_items": 4,
      "visible_decided_items": 1,
      "visible_pending_items": 3,
      "visible_retained_items": 1,
      "visible_revoked_items": 0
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
  "createAiConversation": {
    "201": {
      "conversation_id": "00000000-0000-4000-8000-000000000603",
      "created_at": "2026-12-06T08:00:00Z"
    }
  },
  "createAnnouncementDraft": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000801",
      "status": "draft",
      "version": 1,
      "title": "系统维护通知",
      "summary": "本周日晚间例行维护",
      "content": {
        "type": "doc",
        "content": [
          {
            "type": "paragraph"
          }
        ]
      },
      "level": "important",
      "enforced": false,
      "min_read_seconds": 0,
      "targets": {
        "all": true,
        "departments": [],
        "roles": [],
        "groups": [],
        "employees": []
      },
      "scheduled_at": null,
      "expires_at": null,
      "pinned": false,
      "current_version_no": 0,
      "owner_id": "00000000-0000-4000-8000-000000000804",
      "owner_name": "管理员",
      "can_edit": true,
      "can_manage_collaborators": true,
      "revoked_at": null,
      "revoke_reason": null,
      "created_at": "2026-12-06T08:00:00Z",
      "updated_at": "2026-12-06T08:00:00Z",
      "versions": [],
      "collaborators": []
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
              "body",
              "title"
            ],
            "code": "title_required",
            "message": "发布公告前必须填写标题"
          }
        ]
      }
    }
  },
  "createAssessmentFormulaRevision": {
    "201": {
      "id": "00000000-0000-4000-8000-000000000954",
      "scheme_id": "00000000-0000-4000-8000-000000000951",
      "effective_month": "2026-12",
      "version_no": 1,
      "status": "pending_confirmation",
      "source_file_id": null,
      "data_source_id": null,
      "formula_definition": null,
      "definition_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "confirmed_metric_codes": [],
      "metric_confirmations": [],
      "all_metrics_confirmed": false,
      "trial_passed": false,
      "trial_passed_hash": null,
      "trial_summary": null,
      "extraction_error": null,
      "published_at": null,
      "published_by_name": null,
      "published_approval_id": null,
      "pending_approval_id": null,
      "row_version": 1,
      "created_by_employee_id": "00000000-0000-4000-8000-000000000953",
      "created_at": "2026-12-11T10:00:00Z",
      "updated_at": "2026-12-11T10:00:00Z"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    },
    "409": {
      "code": "ASSESSMENT_STATE_CONFLICT",
      "message": "已发布的考核公式版本已永久锁定，不可修改；请新建修订版本",
      "detail": {
        "status": "published",
        "reason": "published_immutable"
      }
    }
  },
  "createAssessmentFormulaVersion": {
    "201": {
      "id": "00000000-0000-4000-8000-000000000954",
      "scheme_id": "00000000-0000-4000-8000-000000000951",
      "effective_month": "2026-12",
      "version_no": 1,
      "status": "pending_confirmation",
      "source_file_id": null,
      "data_source_id": null,
      "formula_definition": null,
      "definition_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "confirmed_metric_codes": [],
      "metric_confirmations": [],
      "all_metrics_confirmed": false,
      "trial_passed": false,
      "trial_passed_hash": null,
      "trial_summary": null,
      "extraction_error": null,
      "published_at": null,
      "published_by_name": null,
      "published_approval_id": null,
      "pending_approval_id": null,
      "row_version": 1,
      "created_by_employee_id": "00000000-0000-4000-8000-000000000953",
      "created_at": "2026-12-11T10:00:00Z",
      "updated_at": "2026-12-11T10:00:00Z"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    }
  },
  "createAssessmentResultExport": {
    "201": {
      "export_id": "00000000-0000-4000-8000-000000000975",
      "scope": "all_filtered",
      "status": "ready",
      "row_count": 2,
      "file_name": "考核结果_20261211_180005.xlsx",
      "created_at": "2026-12-11T10:00:00Z",
      "finished_at": "2026-12-11T10:00:05Z",
      "expires_at": "2026-12-18T10:00:05Z",
      "error_message": null
    },
    "202": {
      "export_id": "00000000-0000-4000-8000-000000000975",
      "scope": "all_filtered",
      "status": "queued",
      "row_count": 2500,
      "file_name": null,
      "created_at": "2026-12-11T10:00:00Z",
      "finished_at": null,
      "expires_at": null,
      "error_message": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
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
  "createAssessmentScheme": {
    "201": {
      "id": "00000000-0000-4000-8000-000000000951",
      "code": "sales_monthly",
      "name": "销售部月度绩效考核方案",
      "description": "覆盖华东与华南销售团队月度销售额、回款占比与质量缺陷综合考核",
      "department_id": "00000000-0000-4000-8000-000000000952",
      "owner_employee_id": "00000000-0000-4000-8000-000000000953",
      "default_data_source_id": null,
      "status": "active",
      "version": 1,
      "can_edit": true,
      "created_at": "2026-12-11T10:00:00Z",
      "updated_at": "2026-12-11T10:00:00Z"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    }
  },
  "createDataSource": {
    "201": {
      "id": "00000000-0000-4000-8000-000000000901",
      "code": "sales_dw",
      "name": "销售业务数仓（只读）",
      "description": "用于月度业绩考核读取清洗后的订单与回款宽表",
      "db_kind": "postgresql",
      "host": "10.0.10.21",
      "port": 5432,
      "database_name": "sales_analytics",
      "schema_name": "public",
      "username": "assessment_ro",
      "password_masked": "••••••••9012",
      "password_last4": "9012",
      "ssl_mode": "prefer",
      "allowed_tables": [
        "monthly_sales_metrics",
        "employee_targets"
      ],
      "status": "enabled",
      "last_tested_at": "2026-12-10T10:00:00Z",
      "last_test_ok": true,
      "last_test_message": "只读连接测试成功（PostgreSQL 18.6）",
      "version": 1,
      "created_by_employee_id": "00000000-0000-4000-8000-000000000902",
      "created_at": "2026-12-10T10:00:00Z",
      "updated_at": "2026-12-10T10:00:00Z"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "禁止将系统内部平台库或租户库配置为业务数据源",
      "detail": null
    }
  },
  "createDenyRule": {
    "201": {
      "rule_id": "00000000-0000-4000-8000-000000000602",
      "employee_id": "00000000-0000-4000-8000-000000000301",
      "department": {
        "department_id": "00000000-0000-4000-8000-000000000203",
        "name": "华东大区"
      },
      "rule_type": "permission",
      "permission_code": "user:employee:export",
      "permission_title": "导出员工",
      "field_key": null,
      "field_title": null,
      "denied_level": null,
      "created_at": "2026-12-05T10:00:00Z"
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
      "message": "目标资源不存在",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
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
  "createDirectGrant": {
    "201": {
      "grant_id": "00000000-0000-4000-8000-000000000601",
      "employee_id": "00000000-0000-4000-8000-000000000301",
      "department": {
        "department_id": "00000000-0000-4000-8000-000000000203",
        "name": "华东大区"
      },
      "grant_type": "permission",
      "permission_code": "user:employee:export",
      "permission_title": "导出员工",
      "field_key": null,
      "field_title": null,
      "level": null,
      "expires_at": "2026-12-06T10:00:00Z",
      "expired": false,
      "created_by": {
        "employee_id": "00000000-0000-4000-8000-000000000301",
        "display_name": "王芳",
        "employee_no": "E002",
        "primary_department_name": "华东大区"
      },
      "created_at": "2026-12-05T10:00:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "GRANT_EXCEEDS_OPERATOR",
      "message": "拟授予权限超出操作人本人有效授权范围",
      "detail": {
        "permission_code": "user:employee:export",
        "department_id": "00000000-0000-4000-8000-000000000203"
      }
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "目标资源不存在",
      "detail": null
    },
    "409": {
      "code": "SOD_CONFLICT",
      "message": "违反职责分离规则，不能同时持有互斥权限",
      "detail": {
        "rule_id": "00000000-0000-4000-8000-000000000604",
        "permission_codes": [
          "user:employee:edit",
          "user:employee:export"
        ]
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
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
  "createGroupRoleAssignment": {
    "201": {
      "assignment_id": "00000000-0000-4000-8000-000000000502",
      "role": {
        "role_id": "00000000-0000-4000-8000-000000000402",
        "code": "dept_manager",
        "name": "部门经理"
      },
      "department": {
        "department_id": "00000000-0000-4000-8000-000000000203",
        "name": "华东大区"
      },
      "expires_at": null,
      "expired": false
    },
    "403": {
      "code": "GRANT_EXCEEDS_OPERATOR",
      "message": "超出您本人的授权范围",
      "detail": {
        "permission_code": "user:employee:export",
        "department_id": "00000000-0000-4000-8000-000000000203"
      }
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "用户组不存在",
      "detail": null
    },
    "409": {
      "code": "SOD_CONFLICT",
      "message": "违反职责分离规则",
      "detail": {
        "rule_id": "00000000-0000-4000-8000-000000000501",
        "permission_codes": [
          "user:employee:edit",
          "user:employee:export"
        ]
      }
    }
  },
  "createMyDelegation": {
    "201": {
      "delegation_id": "00000000-0000-4000-8000-000000000603",
      "delegator": {
        "employee_id": "00000000-0000-4000-8000-000000000301",
        "display_name": "王芳",
        "employee_no": "E002",
        "primary_department_name": "华东大区"
      },
      "delegatee": {
        "employee_id": "00000000-0000-4000-8000-000000000302",
        "display_name": "赵磊",
        "employee_no": "E004",
        "primary_department_name": "华南大区"
      },
      "permission_codes": [
        {
          "code": "user:employee:read",
          "title": "查看员工"
        }
      ],
      "departments": [
        {
          "department_id": "00000000-0000-4000-8000-000000000203",
          "name": "华东大区"
        }
      ],
      "starts_at": "2026-12-05T10:00:00Z",
      "ends_at": "2026-12-06T10:00:00Z",
      "status": "active",
      "reason": "出差代管华东大区",
      "revoked_at": null,
      "revoke_reason": null,
      "version": 1,
      "created_at": "2026-12-05T10:00:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "GRANT_EXCEEDS_OPERATOR",
      "message": "拟授予权限超出操作人本人有效授权范围",
      "detail": {
        "permission_code": "user:employee:export",
        "department_id": "00000000-0000-4000-8000-000000000203"
      }
    },
    "409": {
      "code": "SOD_CONFLICT",
      "message": "违反职责分离规则，不能同时持有互斥权限",
      "detail": {
        "rule_id": "00000000-0000-4000-8000-000000000604",
        "permission_codes": [
          "user:employee:edit",
          "user:employee:export"
        ]
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
          }
        ]
      }
    }
  },
  "createPermissionTemplate": {
    "201": {
      "template_id": "00000000-0000-4000-8000-000000000605",
      "code": "sales_starter",
      "name": "销售新员工模板",
      "item_count": 1,
      "updated_at": "2026-12-05T10:00:00Z",
      "description": "入职默认部门经理辅助角色",
      "version": 1,
      "items": [
        {
          "item_id": "00000000-0000-4000-8000-000000000606",
          "item_type": "role",
          "role": {
            "role_id": "00000000-0000-4000-8000-000000000402",
            "code": "dept_manager",
            "name": "部门经理"
          },
          "department_mode": "target_primary",
          "department": null,
          "group": null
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
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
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
  "createPlatformAiModel": {
    "201": {
      "model_id": "00000000-0000-4000-8000-000000000601",
      "provider_code": "deepseek",
      "model_name": "deepseek-chat",
      "display_name": "DeepSeek Chat",
      "input_price_per_million": "2.0000",
      "output_price_per_million": "8.0000",
      "enabled": true,
      "version": 1,
      "updated_at": "2026-12-06T08:00:00Z"
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
          }
        ]
      }
    }
  },
  "createPlatformAnnouncementDraft": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000801",
      "status": "draft",
      "version": 1,
      "title": "系统维护通知",
      "summary": "本周日晚间例行维护",
      "content": {
        "type": "doc",
        "content": [
          {
            "type": "paragraph"
          }
        ]
      },
      "level": "important",
      "enforced": false,
      "min_read_seconds": 0,
      "targets": {
        "all": true,
        "departments": [],
        "roles": [],
        "groups": [],
        "employees": []
      },
      "scheduled_at": null,
      "expires_at": null,
      "pinned": false,
      "current_version_no": 0,
      "owner_id": "00000000-0000-4000-8000-000000000804",
      "owner_name": "管理员",
      "can_edit": true,
      "can_manage_collaborators": true,
      "revoked_at": null,
      "revoke_reason": null,
      "created_at": "2026-12-06T08:00:00Z",
      "updated_at": "2026-12-06T08:00:00Z",
      "versions": [],
      "collaborators": []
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
              "body",
              "title"
            ],
            "code": "title_required",
            "message": "发布公告前必须填写标题"
          }
        ]
      }
    }
  },
  "createPlatformApproval": {
    "201": {
      "approval_id": "00000000-0000-4000-8000-000000000801",
      "scope": "platform",
      "action": "ban_platform_account",
      "mode": "platform_web_dual",
      "status": "pending",
      "tenant_id": null,
      "tenant_code": null,
      "tenant_name": null,
      "target_key": "account:00000000-0000-4000-8000-000000000002",
      "target_snapshot": {
        "account_id": "00000000-0000-4000-8000-000000000002",
        "username": "operator_a",
        "display_name": "运营人员",
        "email": "operator_a@example.com"
      },
      "initiator": {
        "account_id": "00000000-0000-4000-8000-000000000001",
        "username": "admin",
        "display_name": "平台管理员"
      },
      "created_at": "2026-12-05T10:00:00Z",
      "expires_at": "2026-12-06T10:00:00Z",
      "can_approve": false,
      "cannot_approve_reason": "不能审批本人发起的高危申请",
      "export_download": null,
      "reason": "账号存在异常操作，需封禁处理",
      "payload": {
        "account_id": "00000000-0000-4000-8000-000000000002"
      },
      "decided_by": null,
      "decided_at": null,
      "decision_channel": null,
      "decision_comment": null,
      "cli_operator": null,
      "cli_os_user": null,
      "cli_hostname": null,
      "executed_at": null,
      "execution_result": null,
      "failure_reason": null,
      "version": 1
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权发起该高危操作审批",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "高危审批单不存在",
      "detail": null
    },
    "409": {
      "code": "APPROVAL_STATE_CONFLICT",
      "message": "该目标已有待处理的高危审批单",
      "detail": {
        "status": "pending",
        "reason": "duplicate_pending"
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "请求参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "reason"
            ],
            "code": "string_too_short",
            "message": "请输入申请原因"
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
      "deny_rule_count": 0,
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
      "deny_permission_codes": [],
      "field_denies": [],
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
      "expires_at": null,
      "expired": false,
      "approval_id": null,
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
      "detail": {
        "action": "grant_tenant_admin",
        "employee_id": "00000000-0000-4000-8000-000000000301"
      }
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
  "createServiceAccount": {
    "201": {
      "id": "00000000-0000-4000-8000-000000000801",
      "employee_id": "00000000-0000-4000-8000-000000000802",
      "code": "bi_sync",
      "name": "BI 数据同步服务",
      "description": "供内部报表平台定时拉取脱敏组织员工数据",
      "primary_department_id": "00000000-0000-4000-8000-000000000201",
      "primary_department_name": "销售一部",
      "status": "enabled",
      "version": 1,
      "role_count": 1,
      "active_key_count": 1,
      "last_used_at": null,
      "role_assignments": [
        {
          "assignment_id": "00000000-0000-4000-8000-000000000402",
          "role_id": "00000000-0000-4000-8000-000000000401",
          "role_code": "sales_reader",
          "role_name": "销售数据只读",
          "department_id": "00000000-0000-4000-8000-000000000201",
          "department_name": "销售一部"
        }
      ],
      "created_at": "2026-12-08T10:00:00Z",
      "updated_at": "2026-12-08T10:00:00Z",
      "keys": [
        {
          "id": "00000000-0000-4000-8000-000000000803",
          "name": "BI 同步专用密钥",
          "key_prefix": "zghk_alpha.AbCdEf...",
          "allowed_cidrs": [
            "10.0.0.0/24"
          ],
          "expires_at": "2027-06-08T10:00:00Z",
          "expired": false,
          "status": "active",
          "last_used_at": null,
          "last_used_ip": null,
          "revoked_at": null,
          "created_at": "2026-12-08T10:00:00Z"
        }
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "服务账号禁止分配内置租户管理员角色",
      "detail": null
    }
  },
  "createServiceAccountKey": {
    "201": {
      "key": {
        "id": "00000000-0000-4000-8000-000000000803",
        "name": "BI 同步专用密钥",
        "key_prefix": "zghk_alpha.AbCdEf...",
        "allowed_cidrs": [
          "10.0.0.0/24"
        ],
        "expires_at": "2027-06-08T10:00:00Z",
        "expired": false,
        "status": "active",
        "last_used_at": null,
        "last_used_ip": null,
        "revoked_at": null,
        "created_at": "2026-12-08T10:00:00Z"
      },
      "raw_key": "zghk_alpha.example_one_time_secret_placeholder_1234"
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "服务账号不存在或无权访问",
      "detail": null
    }
  },
  "createSodRule": {
    "201": {
      "rule_id": "00000000-0000-4000-8000-000000000604",
      "name": "编辑与导出互斥",
      "permission_a": {
        "code": "user:employee:edit",
        "title": "编辑与调岗员工"
      },
      "permission_b": {
        "code": "user:employee:export",
        "title": "导出员工"
      },
      "description": "禁止同一员工同时编辑与导出员工清单",
      "version": 1,
      "updated_at": "2026-12-05T10:00:00Z"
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
    "409": {
      "code": "SOD_CONFLICT",
      "message": "违反职责分离规则，不能同时持有互斥权限",
      "detail": {
        "rule_id": "00000000-0000-4000-8000-000000000604",
        "permission_codes": [
          "user:employee:edit",
          "user:employee:export"
        ]
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
          }
        ]
      }
    }
  },
  "createSupportAccessGrant": {
    "201": {
      "grant_id": "00000000-0000-4000-8000-000000000901",
      "platform_admin": {
        "account_id": "00000000-0000-4000-8000-000000000001",
        "username": "admin",
        "display_name": "平台管理员"
      },
      "grantor": {
        "employee_id": "00000000-0000-4000-8000-000000000301",
        "display_name": "张明"
      },
      "permission_codes": [
        {
          "code": "user:employee:read",
          "title": "查看员工"
        }
      ],
      "departments": [
        {
          "department_id": "00000000-0000-4000-8000-000000000201",
          "name": "阿尔法集团"
        }
      ],
      "max_field_level": "mask",
      "created_at": "2026-12-05T10:00:00Z",
      "expires_at": "2026-12-05T14:00:00Z",
      "status": "active",
      "reason": "排查销售一部员工权限异常",
      "last_used_at": null
    },
    "403": {
      "code": "GRANT_EXCEEDS_OPERATOR",
      "message": "超出您本人的授权范围",
      "detail": {
        "permission_code": "user:employee:read",
        "department_id": "00000000-0000-4000-8000-000000000201"
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "排障授权仅允许授出非授权管理类的只读权限码（:read）",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_codes"
            ],
            "code": "permission_not_support_readable",
            "message": "排障授权仅允许授出非授权管理类的只读权限码（:read）"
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
  "createTenantApproval": {
    "201": {
      "approval_id": "00000000-0000-4000-8000-000000000801",
      "scope": "tenant",
      "action": "grant_tenant_admin",
      "mode": "tenant_dual",
      "status": "pending",
      "tenant_id": "00000000-0000-4000-8000-000000000101",
      "tenant_code": "alpha",
      "tenant_name": "阿尔法集团",
      "target_key": "employee:00000000-0000-4000-8000-000000000002",
      "target_snapshot": {
        "employee_id": "00000000-0000-4000-8000-000000000002",
        "account_id": "00000000-0000-4000-8000-000000000001",
        "display_name": "李华",
        "employee_no": "E002"
      },
      "initiator": {
        "account_id": "00000000-0000-4000-8000-000000000001",
        "username": "zhangming",
        "display_name": "张明"
      },
      "created_at": "2026-12-05T10:00:00Z",
      "expires_at": "2026-12-06T10:00:00Z",
      "can_approve": true,
      "cannot_approve_reason": null,
      "export_download": null,
      "reason": "增补第二名租户管理员",
      "payload": {
        "employee_id": "00000000-0000-4000-8000-000000000002",
        "account_id": "00000000-0000-4000-8000-000000000001"
      },
      "decided_by": null,
      "decided_at": null,
      "decision_channel": null,
      "decision_comment": null,
      "cli_operator": null,
      "cli_os_user": null,
      "cli_hostname": null,
      "executed_at": null,
      "execution_result": null,
      "failure_reason": null,
      "version": 1
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "无权发起该高危操作审批",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "高危审批单不存在",
      "detail": null
    },
    "409": {
      "code": "APPROVAL_NO_SECOND_APPROVER",
      "message": "当前租户仅有一名可用租户管理员，请先补位第二名租户管理员后再发起此申请",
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
              "reason"
            ],
            "code": "string_too_short",
            "message": "请输入申请原因"
          }
        ]
      }
    }
  },
  "createUserGroup": {
    "201": {
      "group_id": "00000000-0000-4000-8000-000000000501",
      "code": "east_sales_ops",
      "name": "华东销售运营组",
      "member_count": 1,
      "role_assignment_count": 1,
      "updated_at": "2026-12-05T10:00:00Z",
      "description": "负责华东大区日常数据维护",
      "version": 1,
      "members": [
        {
          "employee_id": "00000000-0000-4000-8000-000000000301",
          "display_name": "张明",
          "primary_department_name": "销售一部"
        }
      ],
      "hidden_member_count": 0,
      "role_assignments": [
        {
          "assignment_id": "00000000-0000-4000-8000-000000000502",
          "role": {
            "role_id": "00000000-0000-4000-8000-000000000402",
            "code": "dept_manager",
            "name": "部门经理"
          },
          "department": {
            "department_id": "00000000-0000-4000-8000-000000000203",
            "name": "华东大区"
          },
          "expires_at": null,
          "expired": false
        }
      ]
    }
  },
  "decideAccessReviewItem": {
    "200": {
      "item": {
        "item_id": "00000000-0000-4000-8000-000000000902",
        "campaign_id": "00000000-0000-4000-8000-000000000901",
        "subject_employee_id": "00000000-0000-4000-8000-000000000301",
        "subject_display_name": "员工甲一",
        "subject_type": "member",
        "subject_employee_no": "E001",
        "department_id": "00000000-0000-4000-8000-000000000201",
        "department_name": "销售一部",
        "grant_kind": "role_assignment",
        "grant_ref_id": "00000000-0000-4000-8000-000000000401",
        "grant_label": "角色：部门经理（dept_manager）",
        "decision": "retain",
        "decided_by_employee_id": "00000000-0000-4000-8000-000000000302",
        "decided_by_display_name": "租户管理员",
        "decision_note": "仍在岗且业务需要",
        "decided_at": "2026-12-09T10:00:00Z",
        "revoke_applied": false,
        "can_decide": false,
        "created_at": "2026-12-09T10:00:00Z"
      },
      "campaign": {
        "campaign_id": "00000000-0000-4000-8000-000000000901",
        "period_code": "2026-Q4",
        "title": "2026-Q4 季度权限复核",
        "trigger_mode": "manual",
        "status": "in_progress",
        "total_items": 4,
        "decided_items": 2,
        "pending_items": 2,
        "version": 2,
        "created_by_employee_id": "00000000-0000-4000-8000-000000000302",
        "created_by_display_name": "租户管理员",
        "completed_at": null,
        "created_at": "2026-12-09T10:00:00Z",
        "updated_at": "2026-12-09T10:00:00Z"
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
      "message": "权限复核批次不存在",
      "detail": null
    },
    "409": {
      "code": "LAST_TENANT_ADMIN",
      "message": "操作会导致本租户没有可用租户管理员，请至少保留一名可用租户管理员",
      "detail": null
    }
  },
  "deleteAiConversation": {
    "404": {
      "code": "NOT_FOUND",
      "message": "资源不存在",
      "detail": null
    },
    "409": {
      "code": "AI_CONVERSATION_BUSY",
      "message": "该会话已有回复正在进行中",
      "detail": null
    }
  },
  "deleteAnalysisCanvas": {
    "200": {
      "version": 1,
      "id": "00000000-0000-0000-0000-000000000001"
    }
  },
  "deleteAnalysisDataset": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000001"
    }
  },
  "deleteAnnouncementDraft": {
    "200": {
      "deleted_id": "00000000-0000-4000-8000-000000000801"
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
      "message": "公告不存在",
      "detail": null
    },
    "409": {
      "code": "ANNOUNCEMENT_STATE_CONFLICT",
      "message": "当前公告状态不允许执行该操作",
      "detail": {
        "status": "revoked",
        "reason": "already_revoked"
      }
    }
  },
  "deleteDenyRule": {
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "GRANT_EXCEEDS_OPERATOR",
      "message": "拟授予权限超出操作人本人有效授权范围",
      "detail": {
        "permission_code": "user:employee:export",
        "department_id": "00000000-0000-4000-8000-000000000203"
      }
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "目标资源不存在",
      "detail": null
    },
    "409": {
      "code": "SOD_CONFLICT",
      "message": "违反职责分离规则，不能同时持有互斥权限",
      "detail": {
        "rule_id": "00000000-0000-4000-8000-000000000604",
        "permission_codes": [
          "user:employee:edit",
          "user:employee:export"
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
  "deleteDirectGrant": {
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
      "message": "目标资源不存在",
      "detail": null
    }
  },
  "deleteGroupRoleAssignment": {},
  "deletePermissionTemplate": {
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
      "message": "目标资源不存在",
      "detail": null
    }
  },
  "deletePlatformAnnouncementDraft": {
    "200": {
      "deleted_id": "00000000-0000-4000-8000-000000000801"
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
      "message": "公告不存在",
      "detail": null
    },
    "409": {
      "code": "ANNOUNCEMENT_STATE_CONFLICT",
      "message": "当前公告状态不允许执行该操作",
      "detail": {
        "status": "revoked",
        "reason": "already_revoked"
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
          "child_roles": 1,
          "group_role_assignments": 0,
          "permission_templates": 0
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
  "deleteSodRule": {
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
      "message": "目标资源不存在",
      "detail": null
    }
  },
  "deleteTenantAiKey": {
    "404": {
      "code": "NOT_FOUND",
      "message": "资源不存在",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
          }
        ]
      }
    }
  },
  "deleteUserGroup": {},
  "deriveAnalysisSchema": {
    "200": {
      "nodes": []
    }
  },
  "diffAssessmentFormulaVersion": {
    "200": {
      "formula_version_id": "00000000-0000-4000-8000-000000000954",
      "effective_month": "2026-12",
      "baseline_version_id": null,
      "baseline_effective_month": null,
      "baseline_version_no": null,
      "added_count": 1,
      "removed_count": 0,
      "modified_count": 0,
      "unchanged_count": 0,
      "items": [
        {
          "metric_code": "sales_achievement",
          "metric_name": "销售业绩达成率",
          "change_type": "added",
          "changed_fields": []
        }
      ]
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    },
    "409": {
      "code": "ASSESSMENT_STATE_CONFLICT",
      "message": "已发布的考核公式版本已永久锁定，不可修改；请新建修订版本",
      "detail": {
        "status": "published",
        "reason": "published_immutable"
      }
    }
  },
  "disableDataSource": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000901",
      "code": "sales_dw",
      "name": "销售业务数仓（只读）",
      "description": "用于月度业绩考核读取清洗后的订单与回款宽表",
      "db_kind": "postgresql",
      "host": "10.0.10.21",
      "port": 5432,
      "database_name": "sales_analytics",
      "schema_name": "public",
      "username": "assessment_ro",
      "password_masked": "••••••••9012",
      "password_last4": "9012",
      "ssl_mode": "prefer",
      "allowed_tables": [
        "monthly_sales_metrics",
        "employee_targets"
      ],
      "status": "enabled",
      "last_tested_at": "2026-12-10T10:00:00Z",
      "last_test_ok": true,
      "last_test_message": "只读连接测试成功（PostgreSQL 18.6）",
      "version": 1,
      "created_by_employee_id": "00000000-0000-4000-8000-000000000902",
      "created_at": "2026-12-10T10:00:00Z",
      "updated_at": "2026-12-10T10:00:00Z"
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "业务数据源不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "业务数据源已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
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
  "disableServiceAccount": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000801",
      "employee_id": "00000000-0000-4000-8000-000000000802",
      "code": "bi_sync",
      "name": "BI 数据同步服务",
      "description": "供内部报表平台定时拉取脱敏组织员工数据",
      "primary_department_id": "00000000-0000-4000-8000-000000000201",
      "primary_department_name": "销售一部",
      "status": "enabled",
      "version": 1,
      "role_count": 1,
      "active_key_count": 1,
      "last_used_at": null,
      "role_assignments": [
        {
          "assignment_id": "00000000-0000-4000-8000-000000000402",
          "role_id": "00000000-0000-4000-8000-000000000401",
          "role_code": "sales_reader",
          "role_name": "销售数据只读",
          "department_id": "00000000-0000-4000-8000-000000000201",
          "department_name": "销售一部"
        }
      ],
      "created_at": "2026-12-08T10:00:00Z",
      "updated_at": "2026-12-08T10:00:00Z",
      "keys": [
        {
          "id": "00000000-0000-4000-8000-000000000803",
          "name": "BI 同步专用密钥",
          "key_prefix": "zghk_alpha.AbCdEf...",
          "allowed_cidrs": [
            "10.0.0.0/24"
          ],
          "expires_at": "2027-06-08T10:00:00Z",
          "expired": false,
          "status": "active",
          "last_used_at": null,
          "last_used_ip": null,
          "revoked_at": null,
          "created_at": "2026-12-08T10:00:00Z"
        }
      ]
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "服务账号不存在或无权访问",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "服务账号已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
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
  "dismissMyAnnouncementBanner": {
    "200": {
      "version_id": "00000000-0000-4000-8000-000000000802",
      "dismissed_at": "2026-12-06T08:00:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "ANNOUNCEMENT_ACK_REQUIRED",
      "message": "您有必须阅读并确认的紧急公告，请确认后再继续操作",
      "detail": {
        "pending_count": 1
      }
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "公告不存在",
      "detail": null
    },
    "409": {
      "code": "ANNOUNCEMENT_STATE_CONFLICT",
      "message": "当前公告状态不允许执行该操作",
      "detail": {
        "status": "revoked",
        "reason": "already_revoked"
      }
    }
  },
  "dismissMyNotificationBanner": {
    "200": {
      "notification_id": "00000000-0000-4000-8000-000000000501",
      "dismissed_at": "2026-12-06T08:05:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "TENANT_SELECTION_REQUIRED",
      "message": "请先选择租户或进入平台管理后再继续操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "通知不存在",
      "detail": null
    }
  },
  "downloadAnnouncementAsset": {
    "200": "iVBORw0KGgo=",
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "downloadAnnouncementStagedAsset": {
    "200": "iVBORw0KGgo=",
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "downloadAssessmentResultExport": {
    "200": "UEsDBBQAAAAIAAAAIQAAAAAAAAAAAAAAAAAJAAAAdGVzdC54bHN4UEsFBgAAAAABAAEAOwAAADcAAAAAAA==",
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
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
  "downloadMyAnnouncementAsset": {
    "200": "iVBORw0KGgo=",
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "downloadPlatformAnnouncementAsset": {
    "200": "iVBORw0KGgo=",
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "downloadPlatformAnnouncementStagedAsset": {
    "200": "iVBORw0KGgo=",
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "enableDataSource": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000901",
      "code": "sales_dw",
      "name": "销售业务数仓（只读）",
      "description": "用于月度业绩考核读取清洗后的订单与回款宽表",
      "db_kind": "postgresql",
      "host": "10.0.10.21",
      "port": 5432,
      "database_name": "sales_analytics",
      "schema_name": "public",
      "username": "assessment_ro",
      "password_masked": "••••••••9012",
      "password_last4": "9012",
      "ssl_mode": "prefer",
      "allowed_tables": [
        "monthly_sales_metrics",
        "employee_targets"
      ],
      "status": "enabled",
      "last_tested_at": "2026-12-10T10:00:00Z",
      "last_test_ok": true,
      "last_test_message": "只读连接测试成功（PostgreSQL 18.6）",
      "version": 1,
      "created_by_employee_id": "00000000-0000-4000-8000-000000000902",
      "created_at": "2026-12-10T10:00:00Z",
      "updated_at": "2026-12-10T10:00:00Z"
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "业务数据源不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "业务数据源已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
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
  "enableServiceAccount": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000801",
      "employee_id": "00000000-0000-4000-8000-000000000802",
      "code": "bi_sync",
      "name": "BI 数据同步服务",
      "description": "供内部报表平台定时拉取脱敏组织员工数据",
      "primary_department_id": "00000000-0000-4000-8000-000000000201",
      "primary_department_name": "销售一部",
      "status": "enabled",
      "version": 1,
      "role_count": 1,
      "active_key_count": 1,
      "last_used_at": null,
      "role_assignments": [
        {
          "assignment_id": "00000000-0000-4000-8000-000000000402",
          "role_id": "00000000-0000-4000-8000-000000000401",
          "role_code": "sales_reader",
          "role_name": "销售数据只读",
          "department_id": "00000000-0000-4000-8000-000000000201",
          "department_name": "销售一部"
        }
      ],
      "created_at": "2026-12-08T10:00:00Z",
      "updated_at": "2026-12-08T10:00:00Z",
      "keys": [
        {
          "id": "00000000-0000-4000-8000-000000000803",
          "name": "BI 同步专用密钥",
          "key_prefix": "zghk_alpha.AbCdEf...",
          "allowed_cidrs": [
            "10.0.0.0/24"
          ],
          "expires_at": "2027-06-08T10:00:00Z",
          "expired": false,
          "status": "active",
          "last_used_at": null,
          "last_used_ip": null,
          "revoked_at": null,
          "created_at": "2026-12-08T10:00:00Z"
        }
      ]
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "服务账号不存在或无权访问",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "服务账号已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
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
      "tenant_id": null,
      "support_grant_id": null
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
  "enterSupportSession": {
    "200": {
      "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJzdiI6NX0.signature",
      "expires_in": 900,
      "session_type": "tenant",
      "session_version": 5,
      "tenant_id": "00000000-0000-4000-8000-000000000101",
      "support_grant_id": "00000000-0000-4000-8000-000000000901"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "排障授权不存在",
      "detail": null
    },
    "503": {
      "code": "TENANT_MAINTENANCE",
      "message": "租户正在维护中，请稍后再试",
      "detail": null
    }
  },
  "enterTenant": {
    "200": {
      "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJzdiI6NH0.signature",
      "expires_in": 900,
      "session_type": "tenant",
      "session_version": 4,
      "tenant_id": "00000000-0000-4000-8000-000000000101",
      "support_grant_id": null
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
  "estimateAnnouncementRecipients": {
    "200": {
      "estimated_count": 42,
      "target_tenant_count": null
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "estimatePlatformAnnouncementRecipients": {
    "200": {
      "estimated_count": 128,
      "target_tenant_count": 3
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "executeAnalysisCanvas": {
    "200": {
      "nodes": []
    }
  },
  "exportAnnouncementVersionRecipients": {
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
    "404": {
      "code": "NOT_FOUND",
      "message": "公告不存在",
      "detail": null
    },
    "422": {
      "code": "EXPORT_ROW_LIMIT_EXCEEDED",
      "message": "阅读名单导出行数超过上限，请缩小筛选范围",
      "detail": {
        "row_count": 50001,
        "max_rows": 50000
      }
    }
  },
  "exportPlatformAnnouncementVersionRecipients": {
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
    "404": {
      "code": "NOT_FOUND",
      "message": "公告不存在",
      "detail": null
    },
    "422": {
      "code": "EXPORT_ROW_LIMIT_EXCEEDED",
      "message": "阅读名单导出行数超过上限，请缩小筛选范围",
      "detail": {
        "row_count": 50001,
        "max_rows": 50000
      }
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
  "getAccessReviewCampaign": {
    "200": {
      "campaign_id": "00000000-0000-4000-8000-000000000901",
      "period_code": "2026-Q4",
      "title": "2026-Q4 季度权限复核",
      "trigger_mode": "manual",
      "status": "in_progress",
      "total_items": 4,
      "decided_items": 1,
      "pending_items": 3,
      "version": 1,
      "created_by_employee_id": "00000000-0000-4000-8000-000000000302",
      "created_by_display_name": "租户管理员",
      "completed_at": null,
      "created_at": "2026-12-09T10:00:00Z",
      "updated_at": "2026-12-09T10:00:00Z",
      "visible_total_items": 4,
      "visible_decided_items": 1,
      "visible_pending_items": 3,
      "visible_retained_items": 1,
      "visible_revoked_items": 0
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
      "message": "权限复核批次不存在",
      "detail": null
    }
  },
  "getAiConversation": {
    "200": {
      "conversation_id": "00000000-0000-4000-8000-000000000603",
      "title": "查询华东大区在职员工",
      "created_at": "2026-12-06T08:00:00Z",
      "last_message_at": "2026-12-06T08:00:00Z",
      "has_pending_confirmation": false,
      "messages": [],
      "pending_confirmations": []
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "资源不存在",
      "detail": null
    }
  },
  "getAnalysisCanvas": {
    "200": {
      "name": "部门分析",
      "definition": {
        "positions": {},
        "schema_version": 1,
        "nodes": [
          {
            "id": "root",
            "type": "dataset",
            "dataset_id": "00000000-0000-0000-0000-000000000002",
            "scheme_id": null
          }
        ],
        "edges": []
      },
      "is_recipe": false,
      "parameters": [],
      "id": "00000000-0000-0000-0000-000000000001",
      "version": 1,
      "updated_at": "2026-12-12T00:00:00Z",
      "confirmations": {},
      "grants": [],
      "can_edit": true,
      "is_owner": true
    }
  },
  "getAnnouncement": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000801",
      "status": "draft",
      "version": 1,
      "title": "系统维护通知",
      "summary": "本周日晚间例行维护",
      "content": {
        "type": "doc",
        "content": [
          {
            "type": "paragraph"
          }
        ]
      },
      "level": "important",
      "enforced": false,
      "min_read_seconds": 0,
      "targets": {
        "all": true,
        "departments": [],
        "roles": [],
        "groups": [],
        "employees": []
      },
      "scheduled_at": null,
      "expires_at": null,
      "pinned": false,
      "current_version_no": 0,
      "owner_id": "00000000-0000-4000-8000-000000000804",
      "owner_name": "管理员",
      "can_edit": true,
      "can_manage_collaborators": true,
      "revoked_at": null,
      "revoke_reason": null,
      "created_at": "2026-12-06T08:00:00Z",
      "updated_at": "2026-12-06T08:00:00Z",
      "versions": [],
      "collaborators": []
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "getAnnouncementVersion": {
    "200": {
      "version_id": "00000000-0000-4000-8000-000000000802",
      "version_no": 1,
      "title": "系统维护通知",
      "level": "important",
      "enforced": false,
      "min_read_seconds": 0,
      "status": "active",
      "recipient_count": 25,
      "scheduled_at": null,
      "expires_at": null,
      "publish_requested_at": "2026-12-06T08:00:00Z",
      "activated_at": "2026-12-06T08:00:00Z",
      "superseded_at": null,
      "revoked_at": null,
      "announcement_id": "00000000-0000-4000-8000-000000000801",
      "summary": "本周日晚间例行维护",
      "content": {
        "type": "doc",
        "content": [
          {
            "type": "paragraph"
          }
        ]
      },
      "targets": {
        "all": true
      },
      "pinned": false,
      "file_ids": []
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "getAnnouncementVersionStats": {
    "200": {
      "announcement_id": "00000000-0000-4000-8000-000000000801",
      "version_id": "00000000-0000-4000-8000-000000000802",
      "version_no": 1,
      "status": "active",
      "level": "urgent",
      "enforced": true,
      "total_recipients": 20,
      "viewed_count": 15,
      "unviewed_count": 5,
      "acknowledged_count": 12,
      "unacknowledged_count": 8,
      "dismissed_count": 0,
      "view_rate": 0.75,
      "ack_rate": 0.6,
      "last_reminded_at": null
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "getAssessmentDashboard": {
    "200": {
      "suppressed": false,
      "protected_months": [],
      "protected_sections": [
        "distribution"
      ],
      "has_data": true,
      "scheme_id": "00000000-0000-4000-8000-000000000951",
      "scheme_code": "sales_monthly",
      "scheme_name": "销售部月度绩效考核方案",
      "assessment_month": "2026-12",
      "batch": {
        "id": "00000000-0000-4000-8000-000000000960",
        "scheme_id": "00000000-0000-4000-8000-000000000951",
        "scheme_code": "sales_monthly",
        "scheme_name": "销售部月度绩效考核方案",
        "assessment_month": "2026-12",
        "formula_version_id": "00000000-0000-4000-8000-000000000954",
        "formula_effective_month": "2026-12",
        "formula_version_no": 1,
        "is_current": true,
        "completed_at": "2026-12-11T10:00:00Z",
        "created_at": "2026-12-11T10:00:00Z"
      },
      "kpi": {
        "participant_count": 24,
        "avg_score": 86.45,
        "median_score": 87.2,
        "max_score": 109,
        "min_score": 58.5,
        "previous_month": "2026-11",
        "previous_participant_count": 22,
        "participant_count_delta": 2,
        "previous_avg_score": 83.1,
        "avg_score_delta": 3.35,
        "previous_median_score": 84,
        "median_score_delta": 3.2,
        "previous_max_score": 104,
        "max_score_delta": 5,
        "previous_min_score": 56,
        "min_score_delta": 2.5
      },
      "score_distribution": [],
      "department_averages": [
        {
          "department_id": "00000000-0000-4000-8000-000000000952",
          "department_name": "销售一部",
          "participant_count": 24,
          "avg_score": 86.45,
          "max_score": 109,
          "min_score": 58.5
        }
      ],
      "monthly_trend": [
        {
          "assessment_month": "2026-11",
          "avg_score": 83.1,
          "median_score": 84,
          "participant_count": 22
        },
        {
          "assessment_month": "2026-12",
          "avg_score": 86.45,
          "median_score": 87.2,
          "participant_count": 24
        }
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    }
  },
  "getAssessmentFormulaVersion": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000954",
      "scheme_id": "00000000-0000-4000-8000-000000000951",
      "effective_month": "2026-12",
      "version_no": 1,
      "status": "pending_confirmation",
      "source_file_id": null,
      "data_source_id": null,
      "formula_definition": null,
      "definition_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "confirmed_metric_codes": [],
      "metric_confirmations": [],
      "all_metrics_confirmed": false,
      "trial_passed": false,
      "trial_passed_hash": null,
      "trial_summary": null,
      "extraction_error": null,
      "published_at": null,
      "published_by_name": null,
      "published_approval_id": null,
      "pending_approval_id": null,
      "row_version": 1,
      "created_by_employee_id": "00000000-0000-4000-8000-000000000953",
      "created_at": "2026-12-11T10:00:00Z",
      "updated_at": "2026-12-11T10:00:00Z"
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    }
  },
  "getAssessmentResultDetail": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000962",
      "batch_id": "00000000-0000-4000-8000-000000000960",
      "is_current_batch": true,
      "scheme_id": "00000000-0000-4000-8000-000000000951",
      "scheme_code": "sales_monthly",
      "scheme_name": "销售部月度绩效考核方案",
      "assessment_month": "2026-12",
      "employee_id": "00000000-0000-4000-8000-000000000953",
      "employee_no": "E101",
      "employee_name": "张敏",
      "employee_phone": "138****8001",
      "employee_phone_level": "mask",
      "department_id": "00000000-0000-4000-8000-000000000952",
      "department_name": "销售一部",
      "total_score": 109,
      "rank": 1,
      "department_rank": 1,
      "calculated_at": "2026-12-11T10:00:00Z",
      "batch_completed_at": "2026-12-11T10:00:00Z",
      "formula_version": {
        "formula_version_id": "00000000-0000-4000-8000-000000000954",
        "version_no": 1,
        "effective_month": "2026-12",
        "published_at": "2026-12-11T10:00:00Z",
        "formula_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "formula_name": "销售部月度绩效考核公式",
        "precision_scale": 2,
        "normalize_weights": false,
        "min_total_score": 0,
        "max_total_score": 120
      },
      "input_snapshot": {
        "input_snapshot_storage_key": "tenants/00000000-0000-4000-8000-000000000958/business_attachment/2026/12/00000000-0000-4000-8000-000000000961",
        "input_snapshot_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "input_row_count": 36
      },
      "metrics": [
        {
          "metric_code": "sales_achievement",
          "metric_name": "销售业绩达成",
          "raw_values": {
            "sales_actual": 125000,
            "sales_target": 100000,
            "bonus_points": 5
          },
          "raw_inputs": [
            {
              "column_name": "sales_actual",
              "label": "实际销售额",
              "value": 125000
            },
            {
              "column_name": "sales_target",
              "label": "目标销售额",
              "value": 100000
            },
            {
              "column_name": "bonus_points",
              "label": "奖惩加减分",
              "value": 5
            }
          ],
          "achievement_rate": 1.25,
          "unclamped_score": 115,
          "final_metric_score": 115,
          "weight": 0.6,
          "weighted_score": 69,
          "source_excerpt": "按实际销售额与目标销售额之比线性插值打分，叠加奖惩加减分后保底 0 分、封顶 120 分，权重 60%。",
          "calculation_steps": [
            {
              "step_no": 1,
              "op": "achievement_rate",
              "op_label": "达成率计算",
              "description": "正向指标达成率：实际销售额（125,000）÷ 目标销售额（100,000）= 1.25（125%）",
              "input_value": null,
              "output_value": 1.25
            },
            {
              "step_no": 2,
              "op": "piecewise_score",
              "op_label": "分段线性插值",
              "description": "命中分段区间 [1, 1.5]（线性插值 100–120 分），输入值 1.25 插值计算得 110 分",
              "input_value": 1.25,
              "output_value": 110
            },
            {
              "step_no": 3,
              "op": "adjustment",
              "op_label": "加减分调整",
              "description": "在当前得分 110 基础上叠加「奖惩加减分」（+5），调整后得 115 分",
              "input_value": 110,
              "output_value": 115
            },
            {
              "step_no": 4,
              "op": "cap_floor",
              "op_label": "封顶保底裁剪",
              "description": "应用封顶保底规则（保底 0 分、封顶 120 分）：当前得分 115 在允许范围内，保持 115 分不变",
              "input_value": 115,
              "output_value": 115
            }
          ]
        }
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核结果不存在",
      "detail": null
    }
  },
  "getAssessmentResultExport": {
    "200": {
      "export_id": "00000000-0000-4000-8000-000000000975",
      "scope": "all_filtered",
      "status": "ready",
      "row_count": 2,
      "file_name": "考核结果_20261211_180005.xlsx",
      "created_at": "2026-12-11T10:00:00Z",
      "finished_at": "2026-12-11T10:00:05Z",
      "expires_at": "2026-12-18T10:00:05Z",
      "error_message": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "导出任务不存在",
      "detail": null
    }
  },
  "getAssessmentRun": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000960",
      "scheme_id": "00000000-0000-4000-8000-000000000951",
      "scheme_code": "sales_monthly",
      "scheme_name": "销售部月度绩效考核方案",
      "assessment_month": "2026-12",
      "formula_version_id": "00000000-0000-4000-8000-000000000954",
      "formula_effective_month": "2026-10",
      "formula_version_no": 1,
      "status": "succeeded",
      "is_current": false,
      "input_row_count": 36,
      "input_snapshot_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "issue_count": 0,
      "error_message": null,
      "stage_timings_ms": {
        "fetching": 120,
        "validating": 45,
        "calculating": 38,
        "total": 203
      },
      "initiated_by_employee_id": "00000000-0000-4000-8000-000000000953",
      "initiator_name": "张敏",
      "task_business_op_id": "00000000-0000-4000-8000-000000000955",
      "progress_current": 4,
      "progress_total": 4,
      "stage_label": "计算完成",
      "started_at": "2026-12-11T10:00:00Z",
      "completed_at": "2026-12-11T10:00:00Z",
      "created_at": "2026-12-11T10:00:00Z",
      "updated_at": "2026-12-11T10:00:00Z",
      "fetch_config_snapshot": {
        "data_source_id": "00000000-0000-4000-8000-000000000959",
        "data_source_code": "sales_dw",
        "data_source_name": "销售业绩只读库",
        "fetch_sql": "SELECT employee_no, department_code, sales_actual, sales_target FROM monthly_sales WHERE effective_month = $effective_month ORDER BY employee_no ASC",
        "fetch_sql_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      },
      "input_snapshot_storage_key": "tenants/00000000-0000-4000-8000-000000000958/business_attachment/2026/12/00000000-0000-4000-8000-000000000961",
      "validation_issues": []
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    }
  },
  "getAssessmentScheme": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000951",
      "code": "sales_monthly",
      "name": "销售部月度绩效考核方案",
      "description": "覆盖华东与华南销售团队月度销售额、回款占比与质量缺陷综合考核",
      "department_id": "00000000-0000-4000-8000-000000000952",
      "owner_employee_id": "00000000-0000-4000-8000-000000000953",
      "default_data_source_id": null,
      "status": "active",
      "version": 1,
      "can_edit": true,
      "created_at": "2026-12-11T10:00:00Z",
      "updated_at": "2026-12-11T10:00:00Z"
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    }
  },
  "getAssessmentSchemeFetchConfig": {
    "200": {
      "scheme_id": "00000000-0000-4000-8000-000000000951",
      "configured": true,
      "data_source_id": "00000000-0000-4000-8000-000000000959",
      "effective_data_source_id": "00000000-0000-4000-8000-000000000959",
      "data_source_code": "sales_dw",
      "data_source_name": "销售业绩只读库",
      "fetch_sql": "SELECT employee_no, department_code, sales_actual, sales_target FROM monthly_sales WHERE effective_month = $effective_month ORDER BY employee_no ASC",
      "month_parameter_name": "$effective_month",
      "scheme_version": 2,
      "can_edit": true,
      "updated_at": "2026-12-11T10:00:00Z",
      "updated_by_employee_id": "00000000-0000-4000-8000-000000000953",
      "latest_published_formula_version_id": "00000000-0000-4000-8000-000000000954",
      "latest_published_effective_month": "2026-10",
      "latest_published_version_no": 1,
      "key_column": "employee_no",
      "required_columns": [
        {
          "column_name": "employee_no",
          "label": "员工工号",
          "data_type": "string",
          "is_key_column": true
        },
        {
          "column_name": "sales_actual",
          "label": "实际销售额",
          "data_type": "float",
          "is_key_column": false
        }
      ]
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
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
      "support": null,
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
  "getDataSource": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000901",
      "code": "sales_dw",
      "name": "销售业务数仓（只读）",
      "description": "用于月度业绩考核读取清洗后的订单与回款宽表",
      "db_kind": "postgresql",
      "host": "10.0.10.21",
      "port": 5432,
      "database_name": "sales_analytics",
      "schema_name": "public",
      "username": "assessment_ro",
      "password_masked": "••••••••9012",
      "password_last4": "9012",
      "ssl_mode": "prefer",
      "allowed_tables": [
        "monthly_sales_metrics",
        "employee_targets"
      ],
      "status": "enabled",
      "last_tested_at": "2026-12-10T10:00:00Z",
      "last_test_ok": true,
      "last_test_message": "只读连接测试成功（PostgreSQL 18.6）",
      "version": 1,
      "created_by_employee_id": "00000000-0000-4000-8000-000000000902",
      "created_at": "2026-12-10T10:00:00Z",
      "updated_at": "2026-12-10T10:00:00Z"
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "业务数据源不存在",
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
          },
          "expires_at": null,
          "expired": false,
          "approval_id": null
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
  "getEmployeeEffectivePermissions": {
    "200": {
      "employee": {
        "employee_id": "00000000-0000-4000-8000-000000000301",
        "display_name": "王芳",
        "employee_no": "E002",
        "primary_department_name": "华东大区"
      },
      "evaluated_at": "2026-12-05T10:00:00Z",
      "policy_version": 3,
      "valid_until": "2026-12-06T10:00:00Z",
      "domains": [
        {
          "department": {
            "department_id": "00000000-0000-4000-8000-000000000203",
            "name": "华东大区"
          },
          "permissions": [
            {
              "code": "user:employee:read",
              "title": "查看员工",
              "effective": true,
              "sources": [
                {
                  "source_type": "role",
                  "source_id": "00000000-0000-4000-8000-000000000601",
                  "role": {
                    "role_id": "00000000-0000-4000-8000-000000000402",
                    "code": "dept_manager",
                    "name": "部门经理"
                  },
                  "group": null,
                  "delegator": null,
                  "expires_at": null
                }
              ],
              "suppressed_by": []
            }
          ],
          "fields": [
            {
              "field_key": "user.employee.phone",
              "title": "手机号",
              "level": "plain",
              "sources": [
                {
                  "source_type": "role",
                  "source_id": "00000000-0000-4000-8000-000000000601",
                  "role": {
                    "role_id": "00000000-0000-4000-8000-000000000402",
                    "code": "dept_manager",
                    "name": "部门经理"
                  },
                  "group": null,
                  "delegator": null,
                  "expires_at": null
                }
              ],
              "capped_by": []
            }
          ]
        }
      ],
      "self_domain": {
        "department": null,
        "permissions": [],
        "fields": []
      },
      "unavailable_delegations": []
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
      "message": "目标资源不存在",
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
  "getHealthReady": {
    "200": {
      "status": "ok"
    },
    "503": {
      "status": "unavailable"
    }
  },
  "getMultipartUploadSession": {
    "200": {
      "session_id": "00000000-0000-4000-8000-000000000702",
      "category": "staged_upload",
      "original_name": "2026年度考核方案.pdf",
      "extension": "pdf",
      "declared_mime_type": "application/pdf",
      "total_size_bytes": 10485760,
      "part_size_bytes": 5242880,
      "total_parts": 2,
      "expected_sha256": null,
      "status": "initiated",
      "result_file_id": null,
      "expires_at": "2026-12-12T10:00:00Z",
      "created_at": "2026-12-05T10:00:00Z",
      "uploaded_parts": [
        {
          "part_number": 1,
          "size_bytes": 5242880,
          "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
          "uploaded_at": "2026-12-05T10:00:00Z"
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
      "message": "分片上传会话不存在或无权访问",
      "detail": null
    }
  },
  "getMyAnnouncement": {
    "200": {
      "source": "tenant",
      "announcement_id": "00000000-0000-4000-8000-000000000801",
      "version_id": "00000000-0000-4000-8000-000000000802",
      "version_no": 1,
      "title": "紧急安全公告",
      "summary": "请务必在 5 秒阅读后点击确认",
      "level": "urgent",
      "enforced": true,
      "min_read_seconds": 5,
      "pinned": true,
      "status": "active",
      "activated_at": "2026-12-06T08:00:00Z",
      "expires_at": null,
      "first_viewed_at": null,
      "acknowledged_at": null,
      "dismissed_at": null,
      "ack_available_at": null,
      "content": {
        "type": "doc",
        "content": [
          {
            "type": "paragraph"
          }
        ]
      },
      "server_now": "2026-12-06T08:00:00Z"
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "getMyNotificationPreferences": {
    "200": {
      "items": [
        {
          "level": "normal",
          "channel": "in_app",
          "enabled": true
        },
        {
          "level": "silent",
          "channel": "in_app",
          "enabled": true
        }
      ]
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "TENANT_SELECTION_REQUIRED",
      "message": "请先选择租户或进入平台管理后再继续操作",
      "detail": null
    }
  },
  "getMyNotificationSummary": {
    "200": {
      "unread_count": 1,
      "urgent_pending": [],
      "important_unread": [],
      "active_banners": []
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "TENANT_SELECTION_REQUIRED",
      "message": "请先选择租户或进入平台管理后再继续操作",
      "detail": null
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
    "403": {
      "code": "TENANT_UNAVAILABLE",
      "message": "您在该租户的成员资格已停用",
      "detail": {
        "reason": "membership_disabled"
      }
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "任务不存在",
      "detail": null
    }
  },
  "getPermissionTemplate": {
    "200": {
      "template_id": "00000000-0000-4000-8000-000000000605",
      "code": "sales_starter",
      "name": "销售新员工模板",
      "item_count": 1,
      "updated_at": "2026-12-05T10:00:00Z",
      "description": "入职默认部门经理辅助角色",
      "version": 1,
      "items": [
        {
          "item_id": "00000000-0000-4000-8000-000000000606",
          "item_type": "role",
          "role": {
            "role_id": "00000000-0000-4000-8000-000000000402",
            "code": "dept_manager",
            "name": "部门经理"
          },
          "department_mode": "target_primary",
          "department": null,
          "group": null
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
      "message": "目标资源不存在",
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
  "getPlatformAiUsage": {
    "200": {
      "month": "2026-12",
      "total_used_tokens": 1800,
      "total_reserved_tokens": 0,
      "total_cost_cny": "0.007200",
      "total_calls": 3,
      "total_fallbacks": 0,
      "tenants": [
        {
          "tenant_id": "00000000-0000-4000-8000-000000000602",
          "tenant_code": "alpha",
          "tenant_name": "开发租户 Alpha",
          "quota_tokens": 5000000,
          "used_tokens": 1800,
          "reserved_tokens": 0,
          "used_cost_cny": "0.007200",
          "call_count": 3,
          "fallback_count": 0,
          "tenant_key_tokens": 0
        }
      ],
      "by_provider": [
        {
          "provider_code": "deepseek",
          "total_tokens": 1800,
          "cost_cny": "0.007200",
          "call_count": 3,
          "fallback_count": 0,
          "failed_count": 0
        }
      ],
      "by_model": [
        {
          "provider_code": "deepseek",
          "model_name": "deepseek-chat",
          "total_tokens": 1800,
          "cost_cny": "0.007200",
          "call_count": 3,
          "fallback_count": 0,
          "failed_count": 0
        }
      ],
      "by_scene": [
        {
          "scene": "assistant_chat",
          "total_tokens": 1800,
          "cost_cny": "0.007200",
          "call_count": 3,
          "fallback_count": 0,
          "failed_count": 0
        }
      ]
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
          }
        ]
      }
    }
  },
  "getPlatformAnnouncement": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000801",
      "status": "draft",
      "version": 1,
      "title": "系统维护通知",
      "summary": "本周日晚间例行维护",
      "content": {
        "type": "doc",
        "content": [
          {
            "type": "paragraph"
          }
        ]
      },
      "level": "important",
      "enforced": false,
      "min_read_seconds": 0,
      "targets": {
        "all": true,
        "departments": [],
        "roles": [],
        "groups": [],
        "employees": []
      },
      "scheduled_at": null,
      "expires_at": null,
      "pinned": false,
      "current_version_no": 0,
      "owner_id": "00000000-0000-4000-8000-000000000804",
      "owner_name": "管理员",
      "can_edit": true,
      "can_manage_collaborators": true,
      "revoked_at": null,
      "revoke_reason": null,
      "created_at": "2026-12-06T08:00:00Z",
      "updated_at": "2026-12-06T08:00:00Z",
      "versions": [],
      "collaborators": []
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "getPlatformAnnouncementVersion": {
    "200": {
      "version_id": "00000000-0000-4000-8000-000000000802",
      "version_no": 1,
      "title": "系统维护通知",
      "level": "important",
      "enforced": false,
      "min_read_seconds": 0,
      "status": "active",
      "recipient_count": 25,
      "scheduled_at": null,
      "expires_at": null,
      "publish_requested_at": "2026-12-06T08:00:00Z",
      "activated_at": "2026-12-06T08:00:00Z",
      "superseded_at": null,
      "revoked_at": null,
      "announcement_id": "00000000-0000-4000-8000-000000000801",
      "summary": "本周日晚间例行维护",
      "content": {
        "type": "doc",
        "content": [
          {
            "type": "paragraph"
          }
        ]
      },
      "targets": {
        "all": true
      },
      "pinned": false,
      "file_ids": []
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "getPlatformAnnouncementVersionStats": {
    "200": {
      "announcement_id": "00000000-0000-4000-8000-000000000801",
      "version_id": "00000000-0000-4000-8000-000000000802",
      "version_no": 1,
      "status": "active",
      "level": "urgent",
      "enforced": true,
      "total_recipients": 50,
      "viewed_count": 40,
      "unviewed_count": 10,
      "acknowledged_count": 35,
      "unacknowledged_count": 15,
      "dismissed_count": 0,
      "view_rate": 0.8,
      "ack_rate": 0.7,
      "last_reminded_at": null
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "getPlatformApproval": {
    "200": {
      "approval_id": "00000000-0000-4000-8000-000000000801",
      "scope": "platform",
      "action": "ban_platform_account",
      "mode": "platform_web_dual",
      "status": "pending",
      "tenant_id": null,
      "tenant_code": null,
      "tenant_name": null,
      "target_key": "account:00000000-0000-4000-8000-000000000002",
      "target_snapshot": {
        "account_id": "00000000-0000-4000-8000-000000000002",
        "username": "operator_a",
        "display_name": "运营人员",
        "email": "operator_a@example.com"
      },
      "initiator": {
        "account_id": "00000000-0000-4000-8000-000000000001",
        "username": "admin",
        "display_name": "平台管理员"
      },
      "created_at": "2026-12-05T10:00:00Z",
      "expires_at": "2026-12-06T10:00:00Z",
      "can_approve": false,
      "cannot_approve_reason": "不能审批本人发起的高危申请",
      "export_download": null,
      "reason": "账号存在异常操作，需封禁处理",
      "payload": {
        "account_id": "00000000-0000-4000-8000-000000000002"
      },
      "decided_by": null,
      "decided_at": null,
      "decision_channel": null,
      "decision_comment": null,
      "cli_operator": null,
      "cli_os_user": null,
      "cli_hostname": null,
      "executed_at": null,
      "execution_result": null,
      "failure_reason": null,
      "version": 1
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "高危审批单不存在",
      "detail": null
    }
  },
  "getPlatformOpsHealth": {
    "200": {
      "checked_at": "2026-12-06T08:00:00Z",
      "overall": "ok",
      "components": [
        {
          "key": "platform_db",
          "label": "平台数据库",
          "status": "ok",
          "summary": "平台数据库连接正常，迁移版本与代码一致",
          "metrics": {
            "connected": true
          }
        }
      ],
      "open_alerts": []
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
      "deny_rule_count": 0,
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
      "deny_permission_codes": [],
      "field_denies": [],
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
  "getServiceAccount": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000801",
      "employee_id": "00000000-0000-4000-8000-000000000802",
      "code": "bi_sync",
      "name": "BI 数据同步服务",
      "description": "供内部报表平台定时拉取脱敏组织员工数据",
      "primary_department_id": "00000000-0000-4000-8000-000000000201",
      "primary_department_name": "销售一部",
      "status": "enabled",
      "version": 1,
      "role_count": 1,
      "active_key_count": 1,
      "last_used_at": null,
      "role_assignments": [
        {
          "assignment_id": "00000000-0000-4000-8000-000000000402",
          "role_id": "00000000-0000-4000-8000-000000000401",
          "role_code": "sales_reader",
          "role_name": "销售数据只读",
          "department_id": "00000000-0000-4000-8000-000000000201",
          "department_name": "销售一部"
        }
      ],
      "created_at": "2026-12-08T10:00:00Z",
      "updated_at": "2026-12-08T10:00:00Z",
      "keys": [
        {
          "id": "00000000-0000-4000-8000-000000000803",
          "name": "BI 同步专用密钥",
          "key_prefix": "zghk_alpha.AbCdEf...",
          "allowed_cidrs": [
            "10.0.0.0/24"
          ],
          "expires_at": "2027-06-08T10:00:00Z",
          "expired": false,
          "status": "active",
          "last_used_at": null,
          "last_used_ip": null,
          "revoked_at": null,
          "created_at": "2026-12-08T10:00:00Z"
        }
      ]
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "服务账号不存在或无权访问",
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
  "getTenantAiSettings": {
    "200": {
      "available_models": [
        {
          "model_id": "00000000-0000-4000-8000-000000000601",
          "provider_code": "deepseek",
          "provider_name": "DeepSeek（官方）",
          "model_name": "deepseek-chat",
          "display_name": "DeepSeek Chat",
          "input_price_per_million": "2.0000",
          "output_price_per_million": "8.0000",
          "allows_tenant_key": true
        }
      ],
      "keys": [
        {
          "provider_code": "deepseek",
          "provider_name": "DeepSeek（官方）",
          "configured": true,
          "last4": "5678",
          "version": 1,
          "updated_at": "2026-12-06T08:00:00Z"
        }
      ],
      "scene_routes": [
        {
          "scene": "assistant_chat",
          "source": "platform",
          "configured": true,
          "key_source": "platform",
          "primary_model_id": "00000000-0000-4000-8000-000000000601",
          "primary_model_name": "DeepSeek Chat",
          "primary_provider_code": "deepseek",
          "backup_model_id": null,
          "backup_model_name": null,
          "backup_provider_code": null,
          "prompt_version": "v1",
          "version": 0,
          "updated_at": null
        }
      ],
      "prompt_versions": [
        {
          "scene": "assistant_chat",
          "version": "v1",
          "title": "全局 AI 助手（v1）",
          "released_at": "2026-12-06",
          "instructions": "你是企业数据分析后台的 AI 助手。",
          "is_default": true
        }
      ]
    }
  },
  "getTenantAiUsage": {
    "200": {
      "month": "2026-12",
      "quota_tokens": 5000000,
      "used_tokens": 1800,
      "reserved_tokens": 0,
      "remaining_tokens": 4998200,
      "used_cost_cny": "0.007200",
      "platform_key": {
        "input_tokens": 1200,
        "output_tokens": 600,
        "total_tokens": 1800,
        "cost_cny": "0.007200",
        "call_count": 3,
        "fallback_count": 0,
        "failed_count": 0
      },
      "tenant_key": {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cost_cny": "0",
        "call_count": 0,
        "fallback_count": 0,
        "failed_count": 0
      },
      "by_scene": [
        {
          "scene": "assistant_chat",
          "total_tokens": 1800,
          "cost_cny": "0.007200",
          "call_count": 3,
          "fallback_count": 0,
          "failed_count": 0
        }
      ],
      "by_model": [
        {
          "provider_code": "deepseek",
          "model_name": "deepseek-chat",
          "total_tokens": 1800,
          "cost_cny": "0.007200",
          "call_count": 3,
          "fallback_count": 0,
          "failed_count": 0
        }
      ],
      "by_day": [
        {
          "day": "2026-12-06",
          "key_source": "platform",
          "total_tokens": 1800,
          "cost_cny": "0.007200",
          "call_count": 3,
          "fallback_count": 0,
          "failed_count": 0
        }
      ]
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
          }
        ]
      }
    }
  },
  "getTenantApproval": {
    "200": {
      "approval_id": "00000000-0000-4000-8000-000000000801",
      "scope": "tenant",
      "action": "grant_tenant_admin",
      "mode": "tenant_dual",
      "status": "pending",
      "tenant_id": "00000000-0000-4000-8000-000000000101",
      "tenant_code": "alpha",
      "tenant_name": "阿尔法集团",
      "target_key": "employee:00000000-0000-4000-8000-000000000002",
      "target_snapshot": {
        "employee_id": "00000000-0000-4000-8000-000000000002",
        "account_id": "00000000-0000-4000-8000-000000000001",
        "display_name": "李华",
        "employee_no": "E002"
      },
      "initiator": {
        "account_id": "00000000-0000-4000-8000-000000000001",
        "username": "zhangming",
        "display_name": "张明"
      },
      "created_at": "2026-12-05T10:00:00Z",
      "expires_at": "2026-12-06T10:00:00Z",
      "can_approve": true,
      "cannot_approve_reason": null,
      "export_download": null,
      "reason": "增补第二名租户管理员",
      "payload": {
        "employee_id": "00000000-0000-4000-8000-000000000002",
        "account_id": "00000000-0000-4000-8000-000000000001"
      },
      "decided_by": null,
      "decided_at": null,
      "decision_channel": null,
      "decision_comment": null,
      "cli_operator": null,
      "cli_os_user": null,
      "cli_hostname": null,
      "executed_at": null,
      "execution_result": null,
      "failure_reason": null,
      "version": 1
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "高危审批单不存在",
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
  "getUserGroup": {
    "200": {
      "group_id": "00000000-0000-4000-8000-000000000501",
      "code": "east_sales_ops",
      "name": "华东销售运营组",
      "member_count": 1,
      "role_assignment_count": 1,
      "updated_at": "2026-12-05T10:00:00Z",
      "description": "负责华东大区日常数据维护",
      "version": 1,
      "members": [
        {
          "employee_id": "00000000-0000-4000-8000-000000000301",
          "display_name": "张明",
          "primary_department_name": "销售一部"
        }
      ],
      "hidden_member_count": 0,
      "role_assignments": [
        {
          "assignment_id": "00000000-0000-4000-8000-000000000502",
          "role": {
            "role_id": "00000000-0000-4000-8000-000000000402",
            "code": "dept_manager",
            "name": "部门经理"
          },
          "department": {
            "department_id": "00000000-0000-4000-8000-000000000203",
            "name": "华东大区"
          },
          "expires_at": null,
          "expired": false
        }
      ]
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "用户组不存在",
      "detail": null
    }
  },
  "grantAnalysisCanvas": {
    "200": {
      "version": 1,
      "id": "00000000-0000-0000-0000-000000000001"
    }
  },
  "initMultipartUpload": {
    "201": {
      "session_id": "00000000-0000-4000-8000-000000000702",
      "category": "staged_upload",
      "original_name": "2026年度考核方案.pdf",
      "extension": "pdf",
      "total_size_bytes": 10485760,
      "part_size_bytes": 5242880,
      "total_parts": 2,
      "status": "initiated",
      "expires_at": "2026-12-12T10:00:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PLAN_LIMIT_EXCEEDED",
      "message": "本租户存储空间已达到套餐上限，请清理历史文件或联系平台管理员升级套餐",
      "detail": {
        "quota": "storage"
      }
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
  "inspectDataSourceTables": {
    "200": {
      "data_source_id": "00000000-0000-4000-8000-000000000901",
      "schema_name": "public",
      "allowed_tables": [
        "monthly_sales_metrics"
      ],
      "tables": [
        {
          "table_name": "monthly_sales_metrics",
          "exists_in_schema": true,
          "columns": [
            {
              "column_name": "employee_no",
              "data_type": "character varying",
              "udt_name": "varchar",
              "is_nullable": false,
              "ordinal_position": 1
            },
            {
              "column_name": "sales_amount",
              "data_type": "numeric",
              "udt_name": "numeric",
              "is_nullable": false,
              "ordinal_position": 2
            }
          ]
        }
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "禁止将系统内部平台库或租户库配置为业务数据源",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "业务数据源不存在",
      "detail": null
    }
  },
  "launchAssessmentRun": {
    "202": {
      "id": "00000000-0000-4000-8000-000000000960",
      "scheme_id": "00000000-0000-4000-8000-000000000951",
      "scheme_code": "sales_monthly",
      "scheme_name": "销售部月度绩效考核方案",
      "assessment_month": "2026-12",
      "formula_version_id": "00000000-0000-4000-8000-000000000954",
      "formula_effective_month": "2026-10",
      "formula_version_no": 1,
      "status": "succeeded",
      "is_current": false,
      "input_row_count": 36,
      "input_snapshot_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "issue_count": 0,
      "error_message": null,
      "stage_timings_ms": {
        "fetching": 120,
        "validating": 45,
        "calculating": 38,
        "total": 203
      },
      "initiated_by_employee_id": "00000000-0000-4000-8000-000000000953",
      "initiator_name": "张敏",
      "task_business_op_id": "00000000-0000-4000-8000-000000000955",
      "progress_current": 4,
      "progress_total": 4,
      "stage_label": "计算完成",
      "started_at": "2026-12-11T10:00:00Z",
      "completed_at": "2026-12-11T10:00:00Z",
      "created_at": "2026-12-11T10:00:00Z",
      "updated_at": "2026-12-11T10:00:00Z",
      "fetch_config_snapshot": {
        "data_source_id": "00000000-0000-4000-8000-000000000959",
        "data_source_code": "sales_dw",
        "data_source_name": "销售业绩只读库",
        "fetch_sql": "SELECT employee_no, department_code, sales_actual, sales_target FROM monthly_sales WHERE effective_month = $effective_month ORDER BY employee_no ASC",
        "fetch_sql_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      },
      "input_snapshot_storage_key": "tenants/00000000-0000-4000-8000-000000000958/business_attachment/2026/12/00000000-0000-4000-8000-000000000961",
      "validation_issues": []
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    },
    "409": {
      "code": "ASSESSMENT_STATE_CONFLICT",
      "message": "方案「销售部月度绩效考核方案」在 2026-12 已有进行中的计算批次，请等待当前批次完成后再试",
      "detail": {
        "reason": "run_already_in_progress",
        "existing_batch_id": "00000000-0000-4000-8000-000000000960"
      }
    }
  },
  "listAccessReviewCampaigns": {
    "200": {
      "items": [
        {
          "campaign_id": "00000000-0000-4000-8000-000000000901",
          "period_code": "2026-Q4",
          "title": "2026-Q4 季度权限复核",
          "trigger_mode": "manual",
          "status": "in_progress",
          "total_items": 4,
          "decided_items": 1,
          "pending_items": 3,
          "version": 1,
          "created_by_employee_id": "00000000-0000-4000-8000-000000000302",
          "created_by_display_name": "租户管理员",
          "completed_at": null,
          "created_at": "2026-12-09T10:00:00Z",
          "updated_at": "2026-12-09T10:00:00Z"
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
  "listAccessReviewItems": {
    "200": {
      "items": [
        {
          "item_id": "00000000-0000-4000-8000-000000000902",
          "campaign_id": "00000000-0000-4000-8000-000000000901",
          "subject_employee_id": "00000000-0000-4000-8000-000000000301",
          "subject_display_name": "员工甲一",
          "subject_type": "member",
          "subject_employee_no": "E001",
          "department_id": "00000000-0000-4000-8000-000000000201",
          "department_name": "销售一部",
          "grant_kind": "role_assignment",
          "grant_ref_id": "00000000-0000-4000-8000-000000000401",
          "grant_label": "角色：部门经理（dept_manager）",
          "decision": "pending",
          "decided_by_employee_id": null,
          "decided_by_display_name": null,
          "decision_note": null,
          "decided_at": null,
          "revoke_applied": false,
          "can_decide": true,
          "created_at": "2026-12-09T10:00:00Z"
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
    "404": {
      "code": "NOT_FOUND",
      "message": "权限复核批次不存在",
      "detail": null
    }
  },
  "listAiConversations": {
    "200": {
      "items": [
        {
          "conversation_id": "00000000-0000-4000-8000-000000000603",
          "title": "查询华东大区在职员工",
          "created_at": "2026-12-06T08:00:00Z",
          "last_message_at": "2026-12-06T08:00:00Z",
          "has_pending_confirmation": false
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    }
  },
  "listAnalysisCanvases": {
    "200": {
      "items": []
    }
  },
  "listAnalysisDatasets": {
    "200": {
      "items": [],
      "can_manage": true
    }
  },
  "listAnnouncements": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000801",
          "status": "published",
          "version": 2,
          "title": "系统维护通知",
          "summary": "本周日晚间例行维护",
          "level": "important",
          "enforced": false,
          "min_read_seconds": 0,
          "pinned": false,
          "current_version_no": 1,
          "current_version_id": "00000000-0000-4000-8000-000000000802",
          "current_version_status": "active",
          "recipient_count": 25,
          "viewed_count": 18,
          "acknowledged_count": 0,
          "scheduled_at": null,
          "activated_at": "2026-12-06T08:00:00Z",
          "expires_at": null,
          "owner_name": "管理员",
          "updated_at": "2026-12-06T08:00:00Z",
          "created_at": "2026-12-06T08:00:00Z"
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
  "listAnnouncementTargetOptions": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000804",
          "name": "研发部",
          "subtitle": null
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
  "listAnnouncementVersionRecipients": {
    "200": {
      "items": [
        {
          "recipient_id": "00000000-0000-4000-8000-000000000804",
          "display_name": "张三",
          "employee_no": "E001",
          "username": null,
          "department_name": "研发部",
          "first_viewed_at": "2026-12-06T08:00:00Z",
          "acknowledged_at": "2026-12-06T08:00:00Z",
          "dismissed_at": null,
          "remind_count": 0,
          "last_reminded_at": null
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
    "404": {
      "code": "NOT_FOUND",
      "message": "公告不存在",
      "detail": null
    }
  },
  "listAssessmentDashboardOptions": {
    "200": {
      "schemes": [
        {
          "id": "00000000-0000-4000-8000-000000000951",
          "code": "sales_monthly",
          "name": "销售部月度绩效考核方案"
        }
      ],
      "months": [
        "2026-12",
        "2026-11"
      ],
      "default_scheme_id": "00000000-0000-4000-8000-000000000951",
      "default_month": "2026-12"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    }
  },
  "listAssessmentFormulaVersions": {
    "200": {
      "scheme_id": "00000000-0000-4000-8000-000000000951",
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000954",
          "scheme_id": "00000000-0000-4000-8000-000000000951",
          "effective_month": "2026-12",
          "version_no": 1,
          "status": "pending_confirmation",
          "source_file_id": null,
          "data_source_id": null,
          "formula_definition": null,
          "definition_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
          "confirmed_metric_codes": [],
          "metric_confirmations": [],
          "all_metrics_confirmed": false,
          "trial_passed": false,
          "trial_passed_hash": null,
          "trial_summary": null,
          "extraction_error": null,
          "published_at": null,
          "published_by_name": null,
          "published_approval_id": null,
          "pending_approval_id": null,
          "row_version": 1,
          "created_by_employee_id": "00000000-0000-4000-8000-000000000953",
          "created_at": "2026-12-11T10:00:00Z",
          "updated_at": "2026-12-11T10:00:00Z"
        }
      ],
      "total": 1
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    }
  },
  "listAssessmentResultOptions": {
    "200": {
      "schemes": [
        {
          "id": "00000000-0000-4000-8000-000000000951",
          "code": "sales_monthly",
          "name": "销售部月度绩效考核方案"
        }
      ],
      "months": [
        "2026-12"
      ],
      "batches": [
        {
          "id": "00000000-0000-4000-8000-000000000960",
          "scheme_id": "00000000-0000-4000-8000-000000000951",
          "scheme_code": "sales_monthly",
          "scheme_name": "销售部月度绩效考核方案",
          "assessment_month": "2026-12",
          "formula_version_id": "00000000-0000-4000-8000-000000000954",
          "formula_effective_month": "2026-12",
          "formula_version_no": 1,
          "is_current": true,
          "visible_row_count": 1,
          "completed_at": "2026-12-11T10:00:00Z",
          "created_at": "2026-12-11T10:00:00Z"
        }
      ],
      "departments": [
        {
          "department_id": "00000000-0000-4000-8000-000000000952",
          "department_name": "销售一部"
        }
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    }
  },
  "listAssessmentResults": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000962",
          "batch_id": "00000000-0000-4000-8000-000000000960",
          "is_current_batch": true,
          "scheme_id": "00000000-0000-4000-8000-000000000951",
          "scheme_code": "sales_monthly",
          "scheme_name": "销售部月度绩效考核方案",
          "assessment_month": "2026-12",
          "formula_version_id": "00000000-0000-4000-8000-000000000954",
          "formula_effective_month": "2026-12",
          "formula_version_no": 1,
          "employee_id": "00000000-0000-4000-8000-000000000953",
          "employee_no": "E101",
          "employee_name": "张敏",
          "employee_phone": "138****8001",
          "employee_phone_level": "mask",
          "department_id": "00000000-0000-4000-8000-000000000952",
          "department_name": "销售一部",
          "total_score": 109,
          "rank": 1,
          "department_rank": 1,
          "metric_count": 2,
          "metric_summaries": [
            {
              "metric_code": "sales_achievement",
              "metric_name": "销售业绩达成",
              "final_metric_score": 115,
              "weight": 0.6,
              "weighted_score": 69
            },
            {
              "metric_code": "collection_ratio",
              "metric_name": "回款占比得分",
              "final_metric_score": 100,
              "weight": 0.4,
              "weighted_score": 40
            }
          ],
          "recent_trend": [
            {
              "assessment_month": "2026-07",
              "total_score": 94.5
            },
            {
              "assessment_month": "2026-08",
              "total_score": 97
            },
            {
              "assessment_month": "2026-09",
              "total_score": 99.2
            },
            {
              "assessment_month": "2026-10",
              "total_score": 102.5
            },
            {
              "assessment_month": "2026-11",
              "total_score": 105
            },
            {
              "assessment_month": "2026-12",
              "total_score": 109
            }
          ],
          "calculated_at": "2026-12-11T10:00:00Z"
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20,
      "active_batch": {
        "id": "00000000-0000-4000-8000-000000000960",
        "scheme_id": "00000000-0000-4000-8000-000000000951",
        "scheme_code": "sales_monthly",
        "scheme_name": "销售部月度绩效考核方案",
        "assessment_month": "2026-12",
        "formula_version_id": "00000000-0000-4000-8000-000000000954",
        "formula_effective_month": "2026-12",
        "formula_version_no": 1,
        "is_current": true,
        "completed_at": "2026-12-11T10:00:00Z",
        "created_at": "2026-12-11T10:00:00Z"
      }
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "最低分不能大于最高分",
      "detail": {
        "fields": [
          {
            "loc": [
              "query",
              "min_score"
            ],
            "code": "invalid_score_range",
            "message": "最低分不能大于最高分"
          }
        ]
      }
    }
  },
  "listAssessmentRuns": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000960",
          "scheme_id": "00000000-0000-4000-8000-000000000951",
          "scheme_code": "sales_monthly",
          "scheme_name": "销售部月度绩效考核方案",
          "assessment_month": "2026-12",
          "formula_version_id": "00000000-0000-4000-8000-000000000954",
          "formula_effective_month": "2026-10",
          "formula_version_no": 1,
          "status": "succeeded",
          "is_current": false,
          "input_row_count": 36,
          "input_snapshot_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
          "issue_count": 0,
          "error_message": null,
          "stage_timings_ms": {
            "fetching": 120,
            "validating": 45,
            "calculating": 38,
            "total": 203
          },
          "initiated_by_employee_id": "00000000-0000-4000-8000-000000000953",
          "initiator_name": "张敏",
          "task_business_op_id": "00000000-0000-4000-8000-000000000955",
          "progress_current": 4,
          "progress_total": 4,
          "stage_label": "计算完成",
          "started_at": "2026-12-11T10:00:00Z",
          "completed_at": "2026-12-11T10:00:00Z",
          "created_at": "2026-12-11T10:00:00Z",
          "updated_at": "2026-12-11T10:00:00Z"
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    }
  },
  "listAssessmentRunSchemeOptions": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000951",
          "code": "sales_monthly",
          "name": "销售部月度绩效考核方案",
          "status": "active",
          "fetch_configured": true,
          "latest_published_effective_month": "2026-10",
          "latest_published_version_no": 1
        }
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    }
  },
  "listAssessmentSchemeCollaborators": {
    "200": {
      "scheme_id": "00000000-0000-4000-8000-000000000951",
      "collaborators_version": 2,
      "grants": [
        {
          "id": "00000000-0000-4000-8000-000000000956",
          "grantee_type": "employee",
          "grantee_id": "00000000-0000-4000-8000-000000000953",
          "grantee_name": "张敏",
          "include_descendants": false,
          "access_level": "edit",
          "granted_by_employee_id": "00000000-0000-4000-8000-000000000953",
          "granted_at": "2026-12-11T10:00:00Z"
        }
      ]
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    }
  },
  "listAssessmentSchemes": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000951",
          "code": "sales_monthly",
          "name": "销售部月度绩效考核方案",
          "description": "覆盖华东与华南销售团队月度销售额、回款占比与质量缺陷综合考核",
          "department_id": "00000000-0000-4000-8000-000000000952",
          "owner_employee_id": "00000000-0000-4000-8000-000000000953",
          "default_data_source_id": null,
          "status": "active",
          "version": 1,
          "can_edit": true,
          "created_at": "2026-12-11T10:00:00Z",
          "updated_at": "2026-12-11T10:00:00Z"
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    }
  },
  "listDataSources": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000901",
          "code": "sales_dw",
          "name": "销售业务数仓（只读）",
          "description": "用于月度业绩考核读取清洗后的订单与回款宽表",
          "db_kind": "postgresql",
          "host": "10.0.10.21",
          "port": 5432,
          "database_name": "sales_analytics",
          "schema_name": "public",
          "username": "assessment_ro",
          "password_masked": "••••••••9012",
          "password_last4": "9012",
          "ssl_mode": "prefer",
          "allowed_tables": [
            "monthly_sales_metrics",
            "employee_targets"
          ],
          "status": "enabled",
          "last_tested_at": "2026-12-10T10:00:00Z",
          "last_test_ok": true,
          "last_test_message": "只读连接测试成功（PostgreSQL 18.6）",
          "version": 1,
          "created_by_employee_id": "00000000-0000-4000-8000-000000000902",
          "created_at": "2026-12-10T10:00:00Z",
          "updated_at": "2026-12-10T10:00:00Z"
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    }
  },
  "listDelegatablePermissions": {
    "200": [
      {
        "module": "users",
        "module_title": "用户管理",
        "permissions": [
          {
            "code": "user:employee:read",
            "title": "查看员工",
            "departments": [
              {
                "department_id": "00000000-0000-4000-8000-000000000203",
                "name": "华东大区"
              }
            ]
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
  "listDelegations": {
    "200": {
      "items": [
        {
          "delegation_id": "00000000-0000-4000-8000-000000000603",
          "delegator": {
            "employee_id": "00000000-0000-4000-8000-000000000301",
            "display_name": "王芳",
            "employee_no": "E002",
            "primary_department_name": "华东大区"
          },
          "delegatee": {
            "employee_id": "00000000-0000-4000-8000-000000000302",
            "display_name": "赵磊",
            "employee_no": "E004",
            "primary_department_name": "华南大区"
          },
          "permission_codes": [
            {
              "code": "user:employee:read",
              "title": "查看员工"
            }
          ],
          "departments": [
            {
              "department_id": "00000000-0000-4000-8000-000000000203",
              "name": "华东大区"
            }
          ],
          "starts_at": "2026-12-05T10:00:00Z",
          "ends_at": "2026-12-06T10:00:00Z",
          "status": "active",
          "reason": "出差代管华东大区",
          "revoked_at": null,
          "revoke_reason": null,
          "version": 1,
          "created_at": "2026-12-05T10:00:00Z"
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
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
          }
        ]
      }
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
  "listEmployeeGrantRules": {
    "200": {
      "direct_grants": [
        {
          "grant_id": "00000000-0000-4000-8000-000000000601",
          "employee_id": "00000000-0000-4000-8000-000000000301",
          "department": {
            "department_id": "00000000-0000-4000-8000-000000000203",
            "name": "华东大区"
          },
          "grant_type": "permission",
          "permission_code": "user:employee:export",
          "permission_title": "导出员工",
          "field_key": null,
          "field_title": null,
          "level": null,
          "expires_at": "2026-12-06T10:00:00Z",
          "expired": false,
          "created_by": {
            "employee_id": "00000000-0000-4000-8000-000000000301",
            "display_name": "王芳",
            "employee_no": "E002",
            "primary_department_name": "华东大区"
          },
          "created_at": "2026-12-05T10:00:00Z"
        }
      ],
      "deny_rules": [
        {
          "rule_id": "00000000-0000-4000-8000-000000000602",
          "employee_id": "00000000-0000-4000-8000-000000000301",
          "department": {
            "department_id": "00000000-0000-4000-8000-000000000203",
            "name": "华东大区"
          },
          "rule_type": "permission",
          "permission_code": "user:employee:export",
          "permission_title": "导出员工",
          "field_key": null,
          "field_title": null,
          "denied_level": null,
          "created_at": "2026-12-05T10:00:00Z"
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
      "message": "目标资源不存在",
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
  "listMyAnnouncements": {
    "200": {
      "items": [
        {
          "source": "tenant",
          "announcement_id": "00000000-0000-4000-8000-000000000801",
          "version_id": "00000000-0000-4000-8000-000000000802",
          "version_no": 1,
          "title": "紧急安全公告",
          "summary": "请务必在 5 秒阅读后点击确认",
          "level": "urgent",
          "enforced": true,
          "min_read_seconds": 5,
          "pinned": true,
          "status": "active",
          "activated_at": "2026-12-06T08:00:00Z",
          "expires_at": null,
          "first_viewed_at": null,
          "acknowledged_at": null,
          "dismissed_at": null,
          "ack_available_at": null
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
      "code": "ANNOUNCEMENT_ACK_REQUIRED",
      "message": "您有必须阅读并确认的紧急公告，请确认后再继续操作",
      "detail": {
        "pending_count": 1
      }
    }
  },
  "listMyDelegations": {
    "200": {
      "items": [
        {
          "delegation_id": "00000000-0000-4000-8000-000000000603",
          "delegator": {
            "employee_id": "00000000-0000-4000-8000-000000000301",
            "display_name": "王芳",
            "employee_no": "E002",
            "primary_department_name": "华东大区"
          },
          "delegatee": {
            "employee_id": "00000000-0000-4000-8000-000000000302",
            "display_name": "赵磊",
            "employee_no": "E004",
            "primary_department_name": "华南大区"
          },
          "permission_codes": [
            {
              "code": "user:employee:read",
              "title": "查看员工"
            }
          ],
          "departments": [
            {
              "department_id": "00000000-0000-4000-8000-000000000203",
              "name": "华东大区"
            }
          ],
          "starts_at": "2026-12-05T10:00:00Z",
          "ends_at": "2026-12-06T10:00:00Z",
          "status": "active",
          "reason": "出差代管华东大区",
          "revoked_at": null,
          "revoke_reason": null,
          "version": 1,
          "created_at": "2026-12-05T10:00:00Z"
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
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
          }
        ]
      }
    }
  },
  "listMyNotifications": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000501",
          "level": "normal",
          "template_code": "task.succeeded",
          "title": "任务已完成：导出员工名单",
          "body": "您发起的任务「导出员工名单」已执行完成，可前往任务中心查看结果。",
          "link": null,
          "created_at": "2026-12-06T08:00:00Z",
          "read_at": null,
          "acknowledged_at": null,
          "dismissed_at": null,
          "expires_at": null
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
      "message": "请先选择租户或进入平台管理后再继续操作",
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
  "listMySupportAccessGrants": {
    "200": {
      "items": [
        {
          "grant_id": "00000000-0000-4000-8000-000000000901",
          "tenant_id": "00000000-0000-4000-8000-000000000101",
          "tenant_code": "alpha",
          "tenant_name": "阿尔法集团",
          "grantor_display_name": "张明",
          "permission_count": 1,
          "max_field_level": "mask",
          "expires_at": "2026-12-05T14:00:00Z",
          "reason": "排查销售一部员工权限异常"
        }
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "仅可用平台管理员可查看排障授权列表",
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
    },
    "403": {
      "code": "TENANT_UNAVAILABLE",
      "message": "您在该租户的成员资格已停用",
      "detail": {
        "reason": "membership_disabled"
      }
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
  "listPendingAnnouncements": {
    "200": {
      "server_now": "2026-12-06T08:00:00Z",
      "urgent_pending": [],
      "important_unread": [],
      "active_banners": []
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
  "listPermissionHolders": {
    "200": {
      "items": [
        {
          "employee": {
            "employee_id": "00000000-0000-4000-8000-000000000301",
            "display_name": "王芳",
            "employee_no": "E002",
            "primary_department_name": "华东大区"
          },
          "domains": [
            {
              "department_id": "00000000-0000-4000-8000-000000000203",
              "name": "华东大区"
            }
          ],
          "source_types": [
            "role"
          ],
          "expires_at": null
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
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
          }
        ]
      }
    }
  },
  "listPermissionTemplates": {
    "200": {
      "items": [
        {
          "template_id": "00000000-0000-4000-8000-000000000605",
          "code": "sales_starter",
          "name": "销售新员工模板",
          "item_count": 1,
          "updated_at": "2026-12-05T10:00:00Z"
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
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
          }
        ]
      }
    }
  },
  "listPlanPermissionOptions": {
    "200": [
      {
        "module": "access_reviews",
        "module_title": "权限复核",
        "permissions": [
          {
            "code": "auth:access_review:decide",
            "title": "确认保留或收回权限复核条目"
          },
          {
            "code": "auth:access_review:manage",
            "title": "发起或取消权限复核批次"
          },
          {
            "code": "auth:access_review:read",
            "title": "查看权限复核批次与明细"
          }
        ]
      },
      {
        "module": "ai",
        "module_title": "AI 助手",
        "permissions": [
          {
            "code": "ai:assistant:use",
            "title": "使用 AI 助手与页面 AI"
          },
          {
            "code": "ai:setting:edit",
            "title": "管理租户 AI 密钥与路由"
          },
          {
            "code": "ai:setting:read",
            "title": "查看租户 AI 配置"
          },
          {
            "code": "ai:usage:read",
            "title": "查看租户 AI 用量与额度"
          }
        ]
      },
      {
        "module": "analysis",
        "module_title": "数据分析",
        "permissions": [
          {
            "code": "analysis:canvas:execute",
            "title": "运行分析画布"
          },
          {
            "code": "analysis:canvas:manage",
            "title": "管理分析画布"
          },
          {
            "code": "analysis:canvas:read",
            "title": "查看分析画布"
          },
          {
            "code": "analysis:dataset:manage",
            "title": "管理数据集"
          },
          {
            "code": "analysis:dataset:read",
            "title": "查看数据集"
          },
          {
            "code": "analysis:python:author",
            "title": "分析开发"
          }
        ]
      },
      {
        "module": "announcements",
        "module_title": "公告管理",
        "permissions": [
          {
            "code": "announcement:draft:edit",
            "title": "编辑公告草稿"
          },
          {
            "code": "announcement:item:export",
            "title": "导出公告阅读名单"
          },
          {
            "code": "announcement:item:manage",
            "title": "全量管理公告"
          },
          {
            "code": "announcement:item:publish",
            "title": "发布公告"
          },
          {
            "code": "announcement:item:publish_forced",
            "title": "发布强制公告"
          },
          {
            "code": "announcement:item:publish_urgent",
            "title": "发布紧急公告"
          },
          {
            "code": "announcement:item:read",
            "title": "查看公告与统计"
          },
          {
            "code": "announcement:item:revoke",
            "title": "撤回公告"
          }
        ]
      },
      {
        "module": "approvals",
        "module_title": "高危审批",
        "permissions": [
          {
            "code": "approval:request:read",
            "title": "查看与处理高危审批"
          }
        ]
      },
      {
        "module": "assessments",
        "module_title": "考核方案与公式",
        "permissions": [
          {
            "code": "assessment:dashboard:read",
            "title": "查看考核看板"
          },
          {
            "code": "assessment:formula:edit",
            "title": "编辑与确认考核公式及试算"
          },
          {
            "code": "assessment:formula:publish_request",
            "title": "发起考核公式发布高危审批申请"
          },
          {
            "code": "assessment:result:export",
            "title": "导出考核结果"
          },
          {
            "code": "assessment:result:read",
            "title": "查看考核结果与下钻明细"
          },
          {
            "code": "assessment:run:execute",
            "title": "发起月度考核计算与查看批次"
          },
          {
            "code": "assessment:scheme:manage",
            "title": "管理考核方案与对象级协作者授权"
          },
          {
            "code": "assessment:scheme:read",
            "title": "查看考核方案与公式版本"
          }
        ]
      },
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
        "module": "data_sources",
        "module_title": "数据源管理",
        "permissions": [
          {
            "code": "assessment:data_source:manage",
            "title": "管理业务数据源与测试连接"
          },
          {
            "code": "assessment:data_source:read",
            "title": "查看业务数据源与白名单表结构"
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
          },
          {
            "code": "file:item:upload",
            "title": "分片上传文件"
          }
        ]
      },
      {
        "module": "grants",
        "module_title": "授权治理",
        "permissions": [
          {
            "code": "grant:delegation:read",
            "title": "查看全部委托"
          },
          {
            "code": "grant:delegation:revoke",
            "title": "撤销他人委托"
          },
          {
            "code": "grant:effective:read",
            "title": "查看有效权限与权限反查"
          },
          {
            "code": "grant:rule:read",
            "title": "查看直接授权、拒绝与临时授权"
          },
          {
            "code": "grant:rule:update",
            "title": "管理直接授权、拒绝与临时授权"
          },
          {
            "code": "grant:sod:read",
            "title": "查看职责分离规则"
          },
          {
            "code": "grant:sod:update",
            "title": "管理职责分离规则"
          },
          {
            "code": "grant:template:apply",
            "title": "套用模板与复制权限"
          },
          {
            "code": "grant:template:read",
            "title": "查看权限模板"
          },
          {
            "code": "grant:template:update",
            "title": "管理权限模板"
          }
        ]
      },
      {
        "module": "groups",
        "module_title": "用户组",
        "permissions": [
          {
            "code": "group:group:create",
            "title": "新增用户组"
          },
          {
            "code": "group:group:delete",
            "title": "删除用户组"
          },
          {
            "code": "group:group:read",
            "title": "查看用户组"
          },
          {
            "code": "group:group:update",
            "title": "编辑用户组与成员"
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
        "module": "service_accounts",
        "module_title": "服务账号",
        "permissions": [
          {
            "code": "system:service_account:create",
            "title": "创建服务账号"
          },
          {
            "code": "system:service_account:key_manage",
            "title": "签发与吊销服务账号 API 密钥"
          },
          {
            "code": "system:service_account:read",
            "title": "查看服务账号与密钥列表"
          },
          {
            "code": "system:service_account:update",
            "title": "编辑服务账号、角色授权与启用停用"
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
        "module": "support",
        "module_title": "排障授权",
        "permissions": [
          {
            "code": "support:access:manage",
            "title": "管理排障授权"
          },
          {
            "code": "support:access:read",
            "title": "查看排障授权"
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
  "listPlatformAccounts": {
    "200": {
      "items": [
        {
          "account_id": "00000000-0000-4000-8000-000000000001",
          "username": "admin",
          "display_name": "平台管理员",
          "email": "admin@example.com",
          "status": "active",
          "is_platform_admin": true,
          "tenant_count": 1,
          "banned_at": null,
          "pending_ban_approval_id": null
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
  "listPlatformAiPromptVersions": {
    "200": {
      "items": [
        {
          "scene": "assistant_chat",
          "version": "v1",
          "title": "全局 AI 助手（v1）",
          "released_at": "2026-12-06",
          "instructions": "你是企业数据分析后台的 AI 助手。",
          "is_default": true
        }
      ]
    }
  },
  "listPlatformAiProviders": {
    "200": {
      "items": [
        {
          "provider_code": "deepseek",
          "name": "DeepSeek（官方）",
          "fixed_base_url": "https://api.deepseek.com",
          "dev_only": false,
          "enabled": true,
          "key": {
            "configured": true,
            "last4": "1234"
          },
          "dev_base_url": null,
          "version": 1,
          "updated_at": "2026-12-06T08:00:00Z",
          "models": [
            {
              "model_id": "00000000-0000-4000-8000-000000000601",
              "provider_code": "deepseek",
              "model_name": "deepseek-chat",
              "display_name": "DeepSeek Chat",
              "input_price_per_million": "2.0000",
              "output_price_per_million": "8.0000",
              "enabled": true,
              "version": 1,
              "updated_at": "2026-12-06T08:00:00Z"
            }
          ]
        }
      ]
    }
  },
  "listPlatformAiSceneRoutes": {
    "200": {
      "items": [
        {
          "scene": "assistant_chat",
          "configured": true,
          "primary_model_id": "00000000-0000-4000-8000-000000000601",
          "primary_model_name": "DeepSeek Chat",
          "primary_provider_code": "deepseek",
          "backup_model_id": null,
          "backup_model_name": null,
          "backup_provider_code": null,
          "prompt_version": "v1",
          "version": 1,
          "updated_at": "2026-12-06T08:00:00Z"
        }
      ]
    }
  },
  "listPlatformAnnouncements": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000801",
          "status": "published",
          "version": 2,
          "title": "系统维护通知",
          "summary": "本周日晚间例行维护",
          "level": "important",
          "enforced": false,
          "min_read_seconds": 0,
          "pinned": false,
          "current_version_no": 1,
          "current_version_id": "00000000-0000-4000-8000-000000000802",
          "current_version_status": "active",
          "recipient_count": 25,
          "viewed_count": 18,
          "acknowledged_count": 0,
          "scheduled_at": null,
          "activated_at": "2026-12-06T08:00:00Z",
          "expires_at": null,
          "owner_name": "管理员",
          "updated_at": "2026-12-06T08:00:00Z",
          "created_at": "2026-12-06T08:00:00Z"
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
  "listPlatformAnnouncementTargetOptions": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000804",
          "name": "示例企业",
          "subtitle": "acme"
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
  "listPlatformAnnouncementVersionRecipients": {
    "200": {
      "items": [
        {
          "recipient_id": "00000000-0000-4000-8000-000000000804",
          "display_name": "李四",
          "employee_no": null,
          "username": "lisi",
          "department_name": null,
          "first_viewed_at": "2026-12-06T08:00:00Z",
          "acknowledged_at": "2026-12-06T08:00:00Z",
          "dismissed_at": null,
          "remind_count": 0,
          "last_reminded_at": null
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
    "404": {
      "code": "NOT_FOUND",
      "message": "公告不存在",
      "detail": null
    }
  },
  "listPlatformApprovals": {
    "200": {
      "items": [
        {
          "approval_id": "00000000-0000-4000-8000-000000000801",
          "scope": "platform",
          "action": "ban_platform_account",
          "mode": "platform_web_dual",
          "status": "pending",
          "tenant_id": null,
          "tenant_code": null,
          "tenant_name": null,
          "target_key": "account:00000000-0000-4000-8000-000000000002",
          "target_snapshot": {
            "account_id": "00000000-0000-4000-8000-000000000002",
            "username": "operator_a",
            "display_name": "运营人员",
            "email": "operator_a@example.com"
          },
          "initiator": {
            "account_id": "00000000-0000-4000-8000-000000000001",
            "username": "admin",
            "display_name": "平台管理员"
          },
          "created_at": "2026-12-05T10:00:00Z",
          "expires_at": "2026-12-06T10:00:00Z",
          "can_approve": false,
          "cannot_approve_reason": "不能审批本人发起的高危申请",
          "export_download": null
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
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
          "deny_rule_count": 0,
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
          "deny_rule_count": 0,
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
  "listServiceAccountOptions": {
    "200": {
      "departments": [
        {
          "department_id": "00000000-0000-4000-8000-000000000201",
          "name": "销售一部",
          "selectable": true,
          "children": []
        }
      ],
      "roles": [
        {
          "role_id": "00000000-0000-4000-8000-000000000401",
          "code": "sales_reader",
          "name": "销售数据只读",
          "data_scope_type": "department_and_below"
        }
      ]
    }
  },
  "listServiceAccounts": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000801",
          "employee_id": "00000000-0000-4000-8000-000000000802",
          "code": "bi_sync",
          "name": "BI 数据同步服务",
          "description": "供内部报表平台定时拉取脱敏组织员工数据",
          "primary_department_id": "00000000-0000-4000-8000-000000000201",
          "primary_department_name": "销售一部",
          "status": "enabled",
          "version": 1,
          "role_count": 1,
          "active_key_count": 1,
          "last_used_at": null,
          "role_assignments": [
            {
              "assignment_id": "00000000-0000-4000-8000-000000000402",
              "role_id": "00000000-0000-4000-8000-000000000401",
              "role_code": "sales_reader",
              "role_name": "销售数据只读",
              "department_id": "00000000-0000-4000-8000-000000000201",
              "department_name": "销售一部"
            }
          ],
          "created_at": "2026-12-08T10:00:00Z",
          "updated_at": "2026-12-08T10:00:00Z"
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    }
  },
  "listSodRules": {
    "200": {
      "items": [
        {
          "rule_id": "00000000-0000-4000-8000-000000000604",
          "name": "编辑与导出互斥",
          "permission_a": {
            "code": "user:employee:edit",
            "title": "编辑与调岗员工"
          },
          "permission_b": {
            "code": "user:employee:export",
            "title": "导出员工"
          },
          "description": "禁止同一员工同时编辑与导出员工清单",
          "version": 1,
          "updated_at": "2026-12-05T10:00:00Z"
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
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
          }
        ]
      }
    }
  },
  "listSupportAccessCandidates": {
    "200": {
      "items": [
        {
          "account_id": "00000000-0000-4000-8000-000000000001",
          "username": "admin",
          "display_name": "平台管理员"
        }
      ]
    }
  },
  "listSupportAccessGrants": {
    "200": {
      "items": [
        {
          "grant_id": "00000000-0000-4000-8000-000000000901",
          "platform_admin": {
            "account_id": "00000000-0000-4000-8000-000000000001",
            "username": "admin",
            "display_name": "平台管理员"
          },
          "grantor": {
            "employee_id": "00000000-0000-4000-8000-000000000301",
            "display_name": "张明"
          },
          "permission_codes": [
            {
              "code": "user:employee:read",
              "title": "查看员工"
            }
          ],
          "departments": [
            {
              "department_id": "00000000-0000-4000-8000-000000000201",
              "name": "阿尔法集团"
            }
          ],
          "max_field_level": "mask",
          "created_at": "2026-12-05T10:00:00Z",
          "expires_at": "2026-12-05T14:00:00Z",
          "status": "active",
          "reason": "排查销售一部员工权限异常",
          "last_used_at": null
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    }
  },
  "listTemporaryGrants": {
    "200": {
      "items": [
        {
          "source_type": "direct_grant",
          "source_id": "00000000-0000-4000-8000-000000000601",
          "target_employee": {
            "employee_id": "00000000-0000-4000-8000-000000000301",
            "display_name": "王芳",
            "employee_no": "E002",
            "primary_department_name": "华东大区"
          },
          "target_group": null,
          "role": null,
          "permission_code": "user:employee:export",
          "permission_title": "导出员工",
          "field_key": null,
          "field_title": null,
          "field_level": null,
          "department": {
            "department_id": "00000000-0000-4000-8000-000000000203",
            "name": "华东大区"
          },
          "expires_at": "2026-12-06T10:00:00Z",
          "status": "expiring"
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
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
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
  "listTenantApprovals": {
    "200": {
      "items": [
        {
          "approval_id": "00000000-0000-4000-8000-000000000801",
          "scope": "tenant",
          "action": "grant_tenant_admin",
          "mode": "tenant_dual",
          "status": "pending",
          "tenant_id": "00000000-0000-4000-8000-000000000101",
          "tenant_code": "alpha",
          "tenant_name": "阿尔法集团",
          "target_key": "employee:00000000-0000-4000-8000-000000000002",
          "target_snapshot": {
            "employee_id": "00000000-0000-4000-8000-000000000002",
            "account_id": "00000000-0000-4000-8000-000000000001",
            "display_name": "李华",
            "employee_no": "E002"
          },
          "initiator": {
            "account_id": "00000000-0000-4000-8000-000000000001",
            "username": "zhangming",
            "display_name": "张明"
          },
          "created_at": "2026-12-05T10:00:00Z",
          "expires_at": "2026-12-06T10:00:00Z",
          "can_approve": true,
          "cannot_approve_reason": null,
          "export_download": null
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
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
  "listUserGroups": {
    "200": {
      "items": [
        {
          "group_id": "00000000-0000-4000-8000-000000000501",
          "code": "east_sales_ops",
          "name": "华东销售运营组",
          "member_count": 5,
          "role_assignment_count": 1,
          "updated_at": "2026-12-05T10:00:00Z"
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20
    }
  },
  "login": {
    "200": {
      "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEifQ.signature",
      "expires_in": 900,
      "session_type": "pending_tenant",
      "session_version": 1,
      "tenant_id": null,
      "support_grant_id": null,
      "next_step": "password_change"
    },
    "401": {
      "code": "AUTH_INVALID_CREDENTIALS",
      "message": "账号或密码错误",
      "detail": null
    },
    "403": {
      "code": "AUTH_ACCOUNT_BANNED",
      "message": "该账号已被封禁，请联系平台管理员",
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
  "markMyNotificationsRead": {
    "200": {
      "updated_count": 1,
      "read_at": "2026-12-06T08:05:00Z"
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "TENANT_SELECTION_REQUIRED",
      "message": "请先选择租户或进入平台管理后再继续操作",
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
      "message": "请先选择租户或进入平台管理后再继续操作",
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
  "previewAssessmentSchemeFetch": {
    "200": {
      "scheme_id": "00000000-0000-4000-8000-000000000951",
      "data_source_id": "00000000-0000-4000-8000-000000000959",
      "effective_month": "2026-10",
      "columns": [
        {
          "name": "employee_no",
          "data_type": "String"
        },
        {
          "name": "department_code",
          "data_type": "String"
        },
        {
          "name": "sales_actual",
          "data_type": "Float64"
        },
        {
          "name": "sales_target",
          "data_type": "Float64"
        }
      ],
      "rows": [
        {
          "employee_no": "E101",
          "department_code": "SALES_NORTH",
          "sales_actual": 125000,
          "sales_target": 100000
        }
      ],
      "returned_row_count": 1,
      "limit": 50,
      "truncated": false,
      "elapsed_ms": 28,
      "key_column": "employee_no",
      "checked_formula_version_id": "00000000-0000-4000-8000-000000000954",
      "checked_formula_effective_month": "2026-10",
      "checked_formula_version_no": 1,
      "required_columns": [
        "employee_no",
        "department_code",
        "sales_actual",
        "sales_target"
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "取数结果缺少必填列（依据已发布公式 2026-10 v1）：「回款金额（collected_amount）」",
      "detail": {
        "reason": "missing_required_columns",
        "key_column": "employee_no",
        "missing_key_column": false,
        "missing_columns": [
          "collected_amount"
        ],
        "returned_columns": [
          "employee_no",
          "department_code",
          "sales_actual",
          "sales_target"
        ],
        "formula_version_id": "00000000-0000-4000-8000-000000000954",
        "fields": [
          {
            "loc": [
              "body",
              "fetch_sql"
            ],
            "code": "missing_required_columns",
            "message": "取数结果缺少必填列（依据已发布公式 2026-10 v1）：「回款金额（collected_amount）」"
          }
        ]
      }
    }
  },
  "previewDataSourceConnection": {
    "200": {
      "ok": true,
      "latency_ms": 18,
      "server_version": "18.6",
      "message": "只读连接测试成功（PostgreSQL 18.6）",
      "tested_at": "2026-12-10T10:00:00Z"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "禁止将系统内部平台库或租户库配置为业务数据源",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "业务数据源不存在",
      "detail": null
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
          },
          "expires_at": null,
          "expired": false,
          "approval_id": null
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
  "publishAnnouncement": {
    "200": {
      "announcement_id": "00000000-0000-4000-8000-000000000801",
      "version_id": "00000000-0000-4000-8000-000000000802",
      "version_no": 1,
      "status": "publishing",
      "scheduled_at": null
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
      "message": "公告不存在",
      "detail": null
    },
    "409": {
      "code": "ANNOUNCEMENT_STATE_CONFLICT",
      "message": "当前公告状态不允许执行该操作",
      "detail": {
        "status": "revoked",
        "reason": "already_revoked"
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "请求参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "title"
            ],
            "code": "title_required",
            "message": "发布公告前必须填写标题"
          }
        ]
      }
    }
  },
  "publishPlatformAnnouncement": {
    "200": {
      "announcement_id": "00000000-0000-4000-8000-000000000801",
      "version_id": "00000000-0000-4000-8000-000000000802",
      "version_no": 1,
      "status": "publishing",
      "scheduled_at": null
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
      "message": "公告不存在",
      "detail": null
    },
    "409": {
      "code": "ANNOUNCEMENT_STATE_CONFLICT",
      "message": "当前公告状态不允许执行该操作",
      "detail": {
        "status": "revoked",
        "reason": "already_revoked"
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "请求参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "title"
            ],
            "code": "title_required",
            "message": "发布公告前必须填写标题"
          }
        ]
      }
    }
  },
  "recordMyAnnouncementView": {
    "200": {
      "version_id": "00000000-0000-4000-8000-000000000802",
      "first_viewed_at": "2026-12-06T08:00:00Z",
      "ack_available_at": "2026-12-06T08:00:00Z",
      "server_now": "2026-12-06T08:00:00Z"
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
      "message": "公告不存在",
      "detail": null
    }
  },
  "refreshSession": {
    "200": {
      "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJzdiI6MX0.signature",
      "expires_in": 900,
      "session_type": "pending_tenant",
      "session_version": 1,
      "tenant_id": null,
      "support_grant_id": null
    }
  },
  "rejectPlatformApproval": {
    "200": {
      "approval_id": "00000000-0000-4000-8000-000000000801",
      "scope": "platform",
      "action": "ban_platform_account",
      "mode": "platform_web_dual",
      "status": "pending",
      "tenant_id": null,
      "tenant_code": null,
      "tenant_name": null,
      "target_key": "account:00000000-0000-4000-8000-000000000002",
      "target_snapshot": {
        "account_id": "00000000-0000-4000-8000-000000000002",
        "username": "operator_a",
        "display_name": "运营人员",
        "email": "operator_a@example.com"
      },
      "initiator": {
        "account_id": "00000000-0000-4000-8000-000000000001",
        "username": "admin",
        "display_name": "平台管理员"
      },
      "created_at": "2026-12-05T10:00:00Z",
      "expires_at": "2026-12-06T10:00:00Z",
      "can_approve": false,
      "cannot_approve_reason": "不能审批本人发起的高危申请",
      "export_download": null,
      "reason": "账号存在异常操作，需封禁处理",
      "payload": {
        "account_id": "00000000-0000-4000-8000-000000000002"
      },
      "decided_by": null,
      "decided_at": null,
      "decision_channel": null,
      "decision_comment": null,
      "cli_operator": null,
      "cli_os_user": null,
      "cli_hostname": null,
      "executed_at": null,
      "execution_result": null,
      "failure_reason": null,
      "version": 1
    },
    "403": {
      "code": "APPROVAL_SELF_REVIEW",
      "message": "不能审批本人发起的高危申请",
      "detail": {
        "reason": "same_account"
      }
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "高危审批单不存在",
      "detail": null
    },
    "409": {
      "code": "APPROVAL_STATE_CONFLICT",
      "message": "该目标已有待处理的高危审批单",
      "detail": {
        "status": "pending",
        "reason": "duplicate_pending"
      }
    }
  },
  "rejectTenantApproval": {
    "200": {
      "approval_id": "00000000-0000-4000-8000-000000000801",
      "scope": "tenant",
      "action": "grant_tenant_admin",
      "mode": "tenant_dual",
      "status": "pending",
      "tenant_id": "00000000-0000-4000-8000-000000000101",
      "tenant_code": "alpha",
      "tenant_name": "阿尔法集团",
      "target_key": "employee:00000000-0000-4000-8000-000000000002",
      "target_snapshot": {
        "employee_id": "00000000-0000-4000-8000-000000000002",
        "account_id": "00000000-0000-4000-8000-000000000001",
        "display_name": "李华",
        "employee_no": "E002"
      },
      "initiator": {
        "account_id": "00000000-0000-4000-8000-000000000001",
        "username": "zhangming",
        "display_name": "张明"
      },
      "created_at": "2026-12-05T10:00:00Z",
      "expires_at": "2026-12-06T10:00:00Z",
      "can_approve": true,
      "cannot_approve_reason": null,
      "export_download": null,
      "reason": "增补第二名租户管理员",
      "payload": {
        "employee_id": "00000000-0000-4000-8000-000000000002",
        "account_id": "00000000-0000-4000-8000-000000000001"
      },
      "decided_by": null,
      "decided_at": null,
      "decision_channel": null,
      "decision_comment": null,
      "cli_operator": null,
      "cli_os_user": null,
      "cli_hostname": null,
      "executed_at": null,
      "execution_result": null,
      "failure_reason": null,
      "version": 1
    },
    "403": {
      "code": "APPROVAL_SELF_REVIEW",
      "message": "不能审批本人发起的高危申请",
      "detail": {
        "reason": "same_account"
      }
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "高危审批单不存在",
      "detail": null
    },
    "409": {
      "code": "APPROVAL_STATE_CONFLICT",
      "message": "该目标已有待处理的高危审批单",
      "detail": {
        "status": "pending",
        "reason": "duplicate_pending"
      }
    }
  },
  "remindAnnouncementUnviewed": {
    "200": {
      "announcement_id": "00000000-0000-4000-8000-000000000801",
      "version_id": "00000000-0000-4000-8000-000000000802",
      "reminded_count": 5,
      "reminded_at": "2026-12-06T08:00:00Z"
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
      "message": "公告不存在",
      "detail": null
    },
    "409": {
      "code": "ANNOUNCEMENT_STATE_CONFLICT",
      "message": "当前公告状态不允许执行该操作",
      "detail": {
        "status": "revoked",
        "reason": "already_revoked"
      }
    },
    "429": {
      "code": "RATE_LIMITED",
      "message": "同一版本两次提醒间隔不得少于 60 分钟，请稍后再试",
      "detail": {
        "retry_after_seconds": 1800
      }
    }
  },
  "remindPlatformAnnouncementUnviewed": {
    "200": {
      "announcement_id": "00000000-0000-4000-8000-000000000801",
      "version_id": "00000000-0000-4000-8000-000000000802",
      "reminded_count": 10,
      "reminded_at": "2026-12-06T08:00:00Z"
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
      "message": "公告不存在",
      "detail": null
    },
    "409": {
      "code": "ANNOUNCEMENT_STATE_CONFLICT",
      "message": "当前公告状态不允许执行该操作",
      "detail": {
        "status": "revoked",
        "reason": "already_revoked"
      }
    },
    "429": {
      "code": "RATE_LIMITED",
      "message": "同一版本两次提醒间隔不得少于 60 分钟，请稍后再试",
      "detail": {
        "retry_after_seconds": 1800
      }
    }
  },
  "removeUserGroupMember": {},
  "renameAnalysisDataset": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000001"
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
  "requestAssessmentFormulaPublish": {
    "201": {
      "approval_id": "00000000-0000-4000-8000-000000000957",
      "scope": "tenant",
      "action": "publish_assessment_formula",
      "mode": "tenant_dual",
      "status": "pending",
      "tenant_id": "00000000-0000-4000-8000-000000000958",
      "tenant_code": "acme",
      "tenant_name": "示例租户",
      "target_key": "00000000-0000-4000-8000-000000000958:00000000-0000-4000-8000-000000000954",
      "target_snapshot": {
        "formula_version_id": "00000000-0000-4000-8000-000000000954",
        "scheme_code": "sales_monthly",
        "scheme_name": "销售部月度绩效考核方案",
        "effective_month": "2026-12",
        "version_no": 1,
        "definition_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      },
      "initiator": {
        "account_id": "00000000-0000-4000-8000-000000000953",
        "username": "admin1",
        "display_name": "张敏"
      },
      "created_at": "2026-12-11T10:00:00Z",
      "expires_at": "2026-12-11T10:00:00Z",
      "can_approve": false,
      "cannot_approve_reason": "same_account",
      "export_download": null,
      "reason": "12 月考核公式已逐条确认并通过标准答案样本试算，申请双人审批发布",
      "payload": {
        "formula_version_id": "00000000-0000-4000-8000-000000000954",
        "scheme_id": "00000000-0000-4000-8000-000000000951",
        "expected_definition_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      },
      "decided_by": null,
      "decided_at": null,
      "decision_channel": null,
      "decision_comment": null,
      "cli_operator": null,
      "cli_os_user": null,
      "cli_hostname": null,
      "executed_at": null,
      "execution_result": null,
      "failure_reason": null,
      "version": 1
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    },
    "409": {
      "code": "ASSESSMENT_STATE_CONFLICT",
      "message": "已发布的考核公式版本已永久锁定，不可修改；请新建修订版本",
      "detail": {
        "status": "published",
        "reason": "published_immutable"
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
  "resetTenantAiSceneRoute": {},
  "retryAssessmentResultExport": {
    "202": {
      "export_id": "00000000-0000-4000-8000-000000000975",
      "scope": "all_filtered",
      "status": "queued",
      "row_count": 2500,
      "file_name": null,
      "created_at": "2026-12-11T10:00:00Z",
      "finished_at": null,
      "expires_at": null,
      "error_message": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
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
  "revokeAnnouncement": {
    "200": {
      "announcement_id": "00000000-0000-4000-8000-000000000801",
      "status": "revoked",
      "revoked_at": "2026-12-06T08:00:00Z",
      "revoke_reason": "内容需修正",
      "revoked_version_count": 1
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
      "message": "公告不存在",
      "detail": null
    },
    "409": {
      "code": "ANNOUNCEMENT_STATE_CONFLICT",
      "message": "当前公告状态不允许执行该操作",
      "detail": {
        "status": "revoked",
        "reason": "already_revoked"
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "请求参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "title"
            ],
            "code": "title_required",
            "message": "发布公告前必须填写标题"
          }
        ]
      }
    }
  },
  "revokeDelegation": {
    "200": {
      "delegation_id": "00000000-0000-4000-8000-000000000603",
      "delegator": {
        "employee_id": "00000000-0000-4000-8000-000000000301",
        "display_name": "王芳",
        "employee_no": "E002",
        "primary_department_name": "华东大区"
      },
      "delegatee": {
        "employee_id": "00000000-0000-4000-8000-000000000302",
        "display_name": "赵磊",
        "employee_no": "E004",
        "primary_department_name": "华南大区"
      },
      "permission_codes": [
        {
          "code": "user:employee:read",
          "title": "查看员工"
        }
      ],
      "departments": [
        {
          "department_id": "00000000-0000-4000-8000-000000000203",
          "name": "华东大区"
        }
      ],
      "starts_at": "2026-12-05T10:00:00Z",
      "ends_at": "2026-12-06T10:00:00Z",
      "status": "active",
      "reason": "出差代管华东大区",
      "revoked_at": null,
      "revoke_reason": null,
      "version": 1,
      "created_at": "2026-12-05T10:00:00Z"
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
      "message": "目标资源不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "对象已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
          }
        ]
      }
    }
  },
  "revokeMyDelegation": {
    "200": {
      "delegation_id": "00000000-0000-4000-8000-000000000603",
      "delegator": {
        "employee_id": "00000000-0000-4000-8000-000000000301",
        "display_name": "王芳",
        "employee_no": "E002",
        "primary_department_name": "华东大区"
      },
      "delegatee": {
        "employee_id": "00000000-0000-4000-8000-000000000302",
        "display_name": "赵磊",
        "employee_no": "E004",
        "primary_department_name": "华南大区"
      },
      "permission_codes": [
        {
          "code": "user:employee:read",
          "title": "查看员工"
        }
      ],
      "departments": [
        {
          "department_id": "00000000-0000-4000-8000-000000000203",
          "name": "华东大区"
        }
      ],
      "starts_at": "2026-12-05T10:00:00Z",
      "ends_at": "2026-12-06T10:00:00Z",
      "status": "active",
      "reason": "出差代管华东大区",
      "revoked_at": null,
      "revoke_reason": null,
      "version": 1,
      "created_at": "2026-12-05T10:00:00Z"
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
      "message": "目标资源不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "对象已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
          }
        ]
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
  "revokePlatformAnnouncement": {
    "200": {
      "announcement_id": "00000000-0000-4000-8000-000000000801",
      "status": "revoked",
      "revoked_at": "2026-12-06T08:00:00Z",
      "revoke_reason": "内容需修正",
      "revoked_version_count": 1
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
      "message": "公告不存在",
      "detail": null
    },
    "409": {
      "code": "ANNOUNCEMENT_STATE_CONFLICT",
      "message": "当前公告状态不允许执行该操作",
      "detail": {
        "status": "revoked",
        "reason": "already_revoked"
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "请求参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "title"
            ],
            "code": "title_required",
            "message": "发布公告前必须填写标题"
          }
        ]
      }
    }
  },
  "revokeServiceAccountKey": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000803",
      "name": "BI 同步专用密钥",
      "key_prefix": "zghk_alpha.AbCdEf...",
      "allowed_cidrs": [
        "10.0.0.0/24"
      ],
      "expires_at": "2027-06-08T10:00:00Z",
      "expired": false,
      "status": "revoked",
      "last_used_at": null,
      "last_used_ip": null,
      "revoked_at": "2026-12-08T10:00:00Z",
      "created_at": "2026-12-08T10:00:00Z"
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "服务账号不存在或无权访问",
      "detail": null
    }
  },
  "revokeSupportAccessGrant": {
    "200": {
      "grant_id": "00000000-0000-4000-8000-000000000901",
      "platform_admin": {
        "account_id": "00000000-0000-4000-8000-000000000001",
        "username": "admin",
        "display_name": "平台管理员"
      },
      "grantor": {
        "employee_id": "00000000-0000-4000-8000-000000000301",
        "display_name": "张明"
      },
      "permission_codes": [
        {
          "code": "user:employee:read",
          "title": "查看员工"
        }
      ],
      "departments": [
        {
          "department_id": "00000000-0000-4000-8000-000000000201",
          "name": "阿尔法集团"
        }
      ],
      "max_field_level": "mask",
      "created_at": "2026-12-05T10:00:00Z",
      "expires_at": "2026-12-05T14:00:00Z",
      "status": "active",
      "reason": "排查销售一部员工权限异常",
      "last_used_at": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "排障授权记录不存在",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "排障授权仅允许授出非授权管理类的只读权限码（:read）",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_codes"
            ],
            "code": "permission_not_support_readable",
            "message": "排障授权仅允许授出非授权管理类的只读权限码（:read）"
          }
        ]
      }
    }
  },
  "revokeTemporaryGrant": {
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
      "message": "目标资源不存在",
      "detail": null
    }
  },
  "runAiFormFill": {
    "200": {
      "values": {
        "title": "关于周五系统维护的通知",
        "level": "important",
        "pinned": false
      },
      "unresolved": []
    },
    "403": {
      "code": "PLAN_LIMIT_EXCEEDED",
      "message": "本月平台 AI 额度已用尽",
      "detail": {
        "quota": "ai_monthly_tokens",
        "limit": 5000000,
        "used": 5000000
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
          }
        ]
      }
    },
    "429": {
      "code": "RATE_LIMITED",
      "message": "请求过于频繁，请稍后重试",
      "detail": {
        "retry_after_seconds": 30
      }
    },
    "503": {
      "code": "AI_UNAVAILABLE",
      "message": "AI 服务暂时不可用，请稍后重试",
      "detail": {
        "reason": "route_not_configured"
      }
    }
  },
  "runAiListFilter": {
    "200": {
      "filter": {
        "member_status": "active"
      },
      "explanation": "已筛选正常在职员工",
      "unresolved": []
    },
    "403": {
      "code": "PLAN_LIMIT_EXCEEDED",
      "message": "本月平台 AI 额度已用尽",
      "detail": {
        "quota": "ai_monthly_tokens",
        "limit": 5000000,
        "used": 5000000
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
          }
        ]
      }
    },
    "429": {
      "code": "RATE_LIMITED",
      "message": "请求过于频繁，请稍后重试",
      "detail": {
        "retry_after_seconds": 30
      }
    },
    "503": {
      "code": "AI_UNAVAILABLE",
      "message": "AI 服务暂时不可用，请稍后重试",
      "detail": {
        "reason": "route_not_configured"
      }
    }
  },
  "runAiRecordSummary": {
    "200": {
      "suppressed": false,
      "summary_markdown": "### 概览\n当前筛选范围内共 3 名正常在职员工。",
      "record_count": 3
    },
    "403": {
      "code": "PLAN_LIMIT_EXCEEDED",
      "message": "本月平台 AI 额度已用尽",
      "detail": {
        "quota": "ai_monthly_tokens",
        "limit": 5000000,
        "used": 5000000
      }
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "资源不存在",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
          }
        ]
      }
    },
    "429": {
      "code": "RATE_LIMITED",
      "message": "请求过于频繁，请稍后重试",
      "detail": {
        "retry_after_seconds": 30
      }
    },
    "503": {
      "code": "AI_UNAVAILABLE",
      "message": "AI 服务暂时不可用，请稍后重试",
      "detail": {
        "reason": "route_not_configured"
      }
    }
  },
  "runAiWritingAssist": {
    "200": {
      "content": {
        "type": "doc",
        "content": [
          {
            "type": "paragraph",
            "content": [
              {
                "type": "text",
                "text": "各位同事好。"
              }
            ]
          }
        ]
      },
      "content_markdown": "各位同事好。",
      "title_suggestion": "关于系统维护的公告",
      "summary_suggestion": "本周五晚间进行例行维护。"
    },
    "403": {
      "code": "PLAN_LIMIT_EXCEEDED",
      "message": "本月平台 AI 额度已用尽",
      "detail": {
        "quota": "ai_monthly_tokens",
        "limit": 5000000,
        "used": 5000000
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
          }
        ]
      }
    },
    "429": {
      "code": "RATE_LIMITED",
      "message": "请求过于频繁，请稍后重试",
      "detail": {
        "retry_after_seconds": 30
      }
    },
    "503": {
      "code": "AI_UNAVAILABLE",
      "message": "AI 服务暂时不可用，请稍后重试",
      "detail": {
        "reason": "route_not_configured"
      }
    }
  },
  "saveAiConfirmationDecision": {
    "200": {
      "confirmation_id": "00000000-0000-4000-8000-000000000604",
      "decision": "approved",
      "void_reason": null,
      "batch_complete": true
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "资源不存在",
      "detail": null
    },
    "409": {
      "code": "AI_CONFIRMATION_INVALID",
      "message": "确认凭证已失效",
      "detail": {
        "reason": "batch_incomplete"
      }
    }
  },
  "saveAnalysisCanvas": {
    "200": {
      "version": 1,
      "id": "00000000-0000-0000-0000-000000000001"
    }
  },
  "saveAnalysisDataset": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000001"
    }
  },
  "streamAiChat": {
    "200": "data: {\"type\":\"start\",\"messageId\":\"00000000-0000-4000-8000-000000000601\"}\n\ndata: {\"type\":\"data-ai-context\",\"data\":{\"route_name\":\"tenant.users\",\"route_label\":\"用户管理\",\"selected_count\":0,\"redacted\":true}}\n\ndata: {\"type\":\"text-start\",\"id\":\"text-1\"}\n\ndata: {\"type\":\"text-delta\",\"id\":\"text-1\",\"delta\":\"已为您查询到 2 名在职员工。\"}\n\ndata: {\"type\":\"text-end\",\"id\":\"text-1\"}\n\ndata: {\"type\":\"finish\",\"finishReason\":\"stop\"}\n\ndata: [DONE]\n\n",
    "403": {
      "code": "PLAN_LIMIT_EXCEEDED",
      "message": "本月平台 AI 额度已用尽",
      "detail": {
        "quota": "ai_monthly_tokens",
        "limit": 5000000,
        "used": 5000000
      }
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "资源不存在",
      "detail": null
    },
    "409": {
      "code": "AI_CONFIRMATION_INVALID",
      "message": "确认凭证已失效",
      "detail": {
        "reason": "batch_incomplete"
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
          }
        ]
      }
    },
    "429": {
      "code": "RATE_LIMITED",
      "message": "请求过于频繁，请稍后重试",
      "detail": {
        "retry_after_seconds": 30
      }
    },
    "503": {
      "code": "AI_UNAVAILABLE",
      "message": "AI 服务暂时不可用，请稍后重试",
      "detail": {
        "reason": "route_not_configured"
      }
    }
  },
  "testDataSourceConnection": {
    "200": {
      "ok": true,
      "latency_ms": 18,
      "server_version": "18.6",
      "message": "只读连接测试成功（PostgreSQL 18.6）",
      "tested_at": "2026-12-10T10:00:00Z"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "禁止将系统内部平台库或租户库配置为业务数据源",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "业务数据源不存在",
      "detail": null
    }
  },
  "testPlatformAiProvider": {
    "200": {
      "ok": true,
      "result_kind": "ok",
      "latency_ms": 128
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "资源不存在",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
          }
        ]
      }
    },
    "429": {
      "code": "RATE_LIMITED",
      "message": "请求过于频繁，请稍后重试",
      "detail": {
        "retry_after_seconds": 30
      }
    }
  },
  "testTenantAiKey": {
    "200": {
      "ok": true,
      "result_kind": "ok",
      "latency_ms": 128
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "资源不存在",
      "detail": null
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
          }
        ]
      }
    },
    "429": {
      "code": "RATE_LIMITED",
      "message": "请求过于频繁，请稍后重试",
      "detail": {
        "retry_after_seconds": 30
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
  "trialRunAssessmentFormula": {
    "200": {
      "formula_version_id": "00000000-0000-4000-8000-000000000954",
      "definition_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "all_metrics_confirmed": true,
      "all_expectations_passed": true,
      "trial_passed": true,
      "status": "ready_for_approval",
      "row_version": 3,
      "tolerance": 0.01,
      "comparisons": [
        {
          "employee_no": "E001",
          "department_code": "SALES",
          "expected_total_score": 100,
          "actual_total_score": 100,
          "total_passed": true,
          "total_delta": 0,
          "metrics": [
            {
              "metric_code": "sales_achievement",
              "metric_name": "销售业绩达成率",
              "expected_final_score": 100,
              "actual_final_score": 100,
              "passed": true,
              "delta": 0
            }
          ],
          "passed": true
        }
      ],
      "run_result": {
        "formula_code": "sales_monthly",
        "formula_version": 1,
        "effective_month": "2026-12",
        "snapshot_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "row_count": 1,
        "records": [
          {
            "employee_no": "E001",
            "department_code": "SALES",
            "total_score": 100,
            "overall_rank": 1,
            "department_rank": 1,
            "metrics": [
              {
                "metric_code": "sales_achievement",
                "metric_name": "销售业绩达成率",
                "raw_values": {
                  "sales_actual": 100,
                  "sales_target": 100
                },
                "achievement_rate": 1,
                "unclamped_score": 100,
                "final_metric_score": 100,
                "weight": 1,
                "weighted_score": 100
              }
            ]
          }
        ]
      }
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    },
    "409": {
      "code": "ASSESSMENT_STATE_CONFLICT",
      "message": "已发布的考核公式版本已永久锁定，不可修改；请新建修订版本",
      "detail": {
        "status": "published",
        "reason": "published_immutable"
      }
    }
  },
  "triggerAssessmentFormulaExtraction": {
    "202": {
      "formula_version_id": "00000000-0000-4000-8000-000000000954",
      "status": "extracting",
      "task_business_op_id": "00000000-0000-4000-8000-000000000955",
      "row_version": 2
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    },
    "409": {
      "code": "ASSESSMENT_STATE_CONFLICT",
      "message": "已发布的考核公式版本已永久锁定，不可修改；请新建修订版本",
      "detail": {
        "status": "published",
        "reason": "published_immutable"
      }
    }
  },
  "unbanPlatformAccount": {
    "200": {
      "account_id": "00000000-0000-4000-8000-000000000001",
      "username": "admin",
      "display_name": "平台管理员",
      "email": "admin@example.com",
      "status": "active",
      "is_platform_admin": true,
      "tenant_count": 1,
      "banned_at": null,
      "pending_ban_approval_id": null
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
  "updateAnnouncementCollaborators": {
    "200": {
      "announcement_id": "00000000-0000-4000-8000-000000000801",
      "collaborators": []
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
      "message": "公告不存在",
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
              "title"
            ],
            "code": "title_required",
            "message": "发布公告前必须填写标题"
          }
        ]
      }
    }
  },
  "updateAnnouncementDraft": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000801",
      "status": "draft",
      "version": 1,
      "title": "系统维护通知",
      "summary": "本周日晚间例行维护",
      "content": {
        "type": "doc",
        "content": [
          {
            "type": "paragraph"
          }
        ]
      },
      "level": "important",
      "enforced": false,
      "min_read_seconds": 0,
      "targets": {
        "all": true,
        "departments": [],
        "roles": [],
        "groups": [],
        "employees": []
      },
      "scheduled_at": null,
      "expires_at": null,
      "pinned": false,
      "current_version_no": 0,
      "owner_id": "00000000-0000-4000-8000-000000000804",
      "owner_name": "管理员",
      "can_edit": true,
      "can_manage_collaborators": true,
      "revoked_at": null,
      "revoke_reason": null,
      "created_at": "2026-12-06T08:00:00Z",
      "updated_at": "2026-12-06T08:00:00Z",
      "versions": [],
      "collaborators": []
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
      "message": "公告不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "公告草稿已被他人更新，请重新加载后再保存",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "请求参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "title"
            ],
            "code": "title_required",
            "message": "发布公告前必须填写标题"
          }
        ]
      }
    }
  },
  "updateAssessmentFormulaDraft": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000954",
      "scheme_id": "00000000-0000-4000-8000-000000000951",
      "effective_month": "2026-12",
      "version_no": 1,
      "status": "pending_confirmation",
      "source_file_id": null,
      "data_source_id": null,
      "formula_definition": null,
      "definition_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "confirmed_metric_codes": [],
      "metric_confirmations": [],
      "all_metrics_confirmed": false,
      "trial_passed": false,
      "trial_passed_hash": null,
      "trial_summary": null,
      "extraction_error": null,
      "published_at": null,
      "published_by_name": null,
      "published_approval_id": null,
      "pending_approval_id": null,
      "row_version": 1,
      "created_by_employee_id": "00000000-0000-4000-8000-000000000953",
      "created_at": "2026-12-11T10:00:00Z",
      "updated_at": "2026-12-11T10:00:00Z"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    },
    "409": {
      "code": "ASSESSMENT_STATE_CONFLICT",
      "message": "已发布的考核公式版本已永久锁定，不可修改；请新建修订版本",
      "detail": {
        "status": "published",
        "reason": "published_immutable"
      }
    }
  },
  "updateAssessmentScheme": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000951",
      "code": "sales_monthly",
      "name": "销售部月度绩效考核方案",
      "description": "覆盖华东与华南销售团队月度销售额、回款占比与质量缺陷综合考核",
      "department_id": "00000000-0000-4000-8000-000000000952",
      "owner_employee_id": "00000000-0000-4000-8000-000000000953",
      "default_data_source_id": null,
      "status": "active",
      "version": 1,
      "can_edit": true,
      "created_at": "2026-12-11T10:00:00Z",
      "updated_at": "2026-12-11T10:00:00Z"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    },
    "409": {
      "code": "ASSESSMENT_STATE_CONFLICT",
      "message": "已发布的考核公式版本已永久锁定，不可修改；请新建修订版本",
      "detail": {
        "status": "published",
        "reason": "published_immutable"
      }
    }
  },
  "updateAssessmentSchemeCollaborators": {
    "200": {
      "scheme_id": "00000000-0000-4000-8000-000000000951",
      "collaborators_version": 2,
      "grants": [
        {
          "id": "00000000-0000-4000-8000-000000000956",
          "grantee_type": "employee",
          "grantee_id": "00000000-0000-4000-8000-000000000953",
          "grantee_name": "张敏",
          "include_descendants": false,
          "access_level": "edit",
          "granted_by_employee_id": "00000000-0000-4000-8000-000000000953",
          "granted_at": "2026-12-11T10:00:00Z"
        }
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "协作者清单已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 3
      }
    }
  },
  "updateAssessmentSchemeFetchConfig": {
    "200": {
      "scheme_id": "00000000-0000-4000-8000-000000000951",
      "configured": true,
      "data_source_id": "00000000-0000-4000-8000-000000000959",
      "effective_data_source_id": "00000000-0000-4000-8000-000000000959",
      "data_source_code": "sales_dw",
      "data_source_name": "销售业绩只读库",
      "fetch_sql": "SELECT employee_no, department_code, sales_actual, sales_target FROM monthly_sales WHERE effective_month = $effective_month ORDER BY employee_no ASC",
      "month_parameter_name": "$effective_month",
      "scheme_version": 2,
      "can_edit": true,
      "updated_at": "2026-12-11T10:00:00Z",
      "updated_by_employee_id": "00000000-0000-4000-8000-000000000953",
      "latest_published_formula_version_id": "00000000-0000-4000-8000-000000000954",
      "latest_published_effective_month": "2026-10",
      "latest_published_version_no": 1,
      "key_column": "employee_no",
      "required_columns": [
        {
          "column_name": "employee_no",
          "label": "员工工号",
          "data_type": "string",
          "is_key_column": true
        },
        {
          "column_name": "sales_actual",
          "label": "实际销售额",
          "data_type": "float",
          "is_key_column": false
        }
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "当前账号无权执行该考核方案或公式操作",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "考核方案或公式版本不存在",
      "detail": null
    },
    "409": {
      "code": "ASSESSMENT_STATE_CONFLICT",
      "message": "已发布的考核公式版本已永久锁定，不可修改；请新建修订版本",
      "detail": {
        "status": "published",
        "reason": "published_immutable"
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "取数结果缺少必填列（依据已发布公式 2026-10 v1）：「回款金额（collected_amount）」",
      "detail": {
        "reason": "missing_required_columns",
        "key_column": "employee_no",
        "missing_key_column": false,
        "missing_columns": [
          "collected_amount"
        ],
        "returned_columns": [
          "employee_no",
          "department_code",
          "sales_actual",
          "sales_target"
        ],
        "formula_version_id": "00000000-0000-4000-8000-000000000954",
        "fields": [
          {
            "loc": [
              "body",
              "fetch_sql"
            ],
            "code": "missing_required_columns",
            "message": "取数结果缺少必填列（依据已发布公式 2026-10 v1）：「回款金额（collected_amount）」"
          }
        ]
      }
    }
  },
  "updateDataSource": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000901",
      "code": "sales_dw",
      "name": "销售业务数仓（只读）",
      "description": "用于月度业绩考核读取清洗后的订单与回款宽表",
      "db_kind": "postgresql",
      "host": "10.0.10.21",
      "port": 5432,
      "database_name": "sales_analytics",
      "schema_name": "public",
      "username": "assessment_ro",
      "password_masked": "••••••••9012",
      "password_last4": "9012",
      "ssl_mode": "prefer",
      "allowed_tables": [
        "monthly_sales_metrics",
        "employee_targets"
      ],
      "status": "enabled",
      "last_tested_at": "2026-12-10T10:00:00Z",
      "last_test_ok": true,
      "last_test_message": "只读连接测试成功（PostgreSQL 18.6）",
      "version": 1,
      "created_by_employee_id": "00000000-0000-4000-8000-000000000902",
      "created_at": "2026-12-10T10:00:00Z",
      "updated_at": "2026-12-10T10:00:00Z"
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "禁止将系统内部平台库或租户库配置为业务数据源",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "业务数据源不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "业务数据源已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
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
          },
          "expires_at": null,
          "expired": false,
          "approval_id": null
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
  "updateMyNotificationPreferences": {
    "200": {
      "items": [
        {
          "level": "normal",
          "channel": "in_app",
          "enabled": false
        },
        {
          "level": "silent",
          "channel": "in_app",
          "enabled": true
        }
      ]
    },
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "TENANT_SELECTION_REQUIRED",
      "message": "请先选择租户或进入平台管理后再继续操作",
      "detail": null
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
  "updatePermissionTemplate": {
    "200": {
      "template_id": "00000000-0000-4000-8000-000000000605",
      "code": "sales_starter",
      "name": "销售新员工模板",
      "item_count": 1,
      "updated_at": "2026-12-05T10:00:00Z",
      "description": "入职默认部门经理辅助角色",
      "version": 1,
      "items": [
        {
          "item_id": "00000000-0000-4000-8000-000000000606",
          "item_type": "role",
          "role": {
            "role_id": "00000000-0000-4000-8000-000000000402",
            "code": "dept_manager",
            "name": "部门经理"
          },
          "department_mode": "target_primary",
          "department": null,
          "group": null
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
      "message": "目标资源不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "对象已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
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
  "updatePlatformAiModel": {
    "200": {
      "model_id": "00000000-0000-4000-8000-000000000601",
      "provider_code": "deepseek",
      "model_name": "deepseek-chat",
      "display_name": "DeepSeek Chat",
      "input_price_per_million": "2.0000",
      "output_price_per_million": "8.0000",
      "enabled": true,
      "version": 1,
      "updated_at": "2026-12-06T08:00:00Z"
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "资源不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "数据已被他人更新，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
          }
        ]
      }
    }
  },
  "updatePlatformAiProvider": {
    "200": {
      "provider_code": "deepseek",
      "name": "DeepSeek（官方）",
      "fixed_base_url": "https://api.deepseek.com",
      "dev_only": false,
      "enabled": true,
      "key": {
        "configured": true,
        "last4": "1234"
      },
      "dev_base_url": null,
      "version": 1,
      "updated_at": "2026-12-06T08:00:00Z",
      "models": [
        {
          "model_id": "00000000-0000-4000-8000-000000000601",
          "provider_code": "deepseek",
          "model_name": "deepseek-chat",
          "display_name": "DeepSeek Chat",
          "input_price_per_million": "2.0000",
          "output_price_per_million": "8.0000",
          "enabled": true,
          "version": 1,
          "updated_at": "2026-12-06T08:00:00Z"
        }
      ]
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "数据已被他人更新，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
          }
        ]
      }
    }
  },
  "updatePlatformAiSceneRoute": {
    "200": {
      "scene": "assistant_chat",
      "configured": true,
      "primary_model_id": "00000000-0000-4000-8000-000000000601",
      "primary_model_name": "DeepSeek Chat",
      "primary_provider_code": "deepseek",
      "backup_model_id": null,
      "backup_model_name": null,
      "backup_provider_code": null,
      "prompt_version": "v1",
      "version": 1,
      "updated_at": "2026-12-06T08:00:00Z"
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "数据已被他人更新，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
          }
        ]
      }
    }
  },
  "updatePlatformAnnouncementDraft": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000801",
      "status": "draft",
      "version": 1,
      "title": "系统维护通知",
      "summary": "本周日晚间例行维护",
      "content": {
        "type": "doc",
        "content": [
          {
            "type": "paragraph"
          }
        ]
      },
      "level": "important",
      "enforced": false,
      "min_read_seconds": 0,
      "targets": {
        "all": true,
        "departments": [],
        "roles": [],
        "groups": [],
        "employees": []
      },
      "scheduled_at": null,
      "expires_at": null,
      "pinned": false,
      "current_version_no": 0,
      "owner_id": "00000000-0000-4000-8000-000000000804",
      "owner_name": "管理员",
      "can_edit": true,
      "can_manage_collaborators": true,
      "revoked_at": null,
      "revoke_reason": null,
      "created_at": "2026-12-06T08:00:00Z",
      "updated_at": "2026-12-06T08:00:00Z",
      "versions": [],
      "collaborators": []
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
      "message": "公告不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "公告草稿已被他人更新，请重新加载后再保存",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "请求参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "title"
            ],
            "code": "title_required",
            "message": "发布公告前必须填写标题"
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
      "deny_rule_count": 0,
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
      "deny_permission_codes": [],
      "field_denies": [],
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
  "updateServiceAccount": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000801",
      "employee_id": "00000000-0000-4000-8000-000000000802",
      "code": "bi_sync",
      "name": "BI 数据同步服务",
      "description": "供内部报表平台定时拉取脱敏组织员工数据",
      "primary_department_id": "00000000-0000-4000-8000-000000000201",
      "primary_department_name": "销售一部",
      "status": "enabled",
      "version": 1,
      "role_count": 1,
      "active_key_count": 1,
      "last_used_at": null,
      "role_assignments": [
        {
          "assignment_id": "00000000-0000-4000-8000-000000000402",
          "role_id": "00000000-0000-4000-8000-000000000401",
          "role_code": "sales_reader",
          "role_name": "销售数据只读",
          "department_id": "00000000-0000-4000-8000-000000000201",
          "department_name": "销售一部"
        }
      ],
      "created_at": "2026-12-08T10:00:00Z",
      "updated_at": "2026-12-08T10:00:00Z",
      "keys": [
        {
          "id": "00000000-0000-4000-8000-000000000803",
          "name": "BI 同步专用密钥",
          "key_prefix": "zghk_alpha.AbCdEf...",
          "allowed_cidrs": [
            "10.0.0.0/24"
          ],
          "expires_at": "2027-06-08T10:00:00Z",
          "expired": false,
          "status": "active",
          "last_used_at": null,
          "last_used_ip": null,
          "revoked_at": null,
          "created_at": "2026-12-08T10:00:00Z"
        }
      ]
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "服务账号禁止分配内置租户管理员角色",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "服务账号不存在或无权访问",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "服务账号已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    }
  },
  "updateSodRule": {
    "200": {
      "rule_id": "00000000-0000-4000-8000-000000000604",
      "name": "编辑与导出互斥",
      "permission_a": {
        "code": "user:employee:edit",
        "title": "编辑与调岗员工"
      },
      "permission_b": {
        "code": "user:employee:export",
        "title": "导出员工"
      },
      "description": "禁止同一员工同时编辑与导出员工清单",
      "version": 1,
      "updated_at": "2026-12-05T10:00:00Z"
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
      "message": "目标资源不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "对象已被他人修改，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "permission_code"
            ],
            "code": "invalid_permission_code",
            "message": "参数不合法"
          }
        ]
      }
    }
  },
  "updateTenantAiKey": {
    "200": {
      "provider_code": "deepseek",
      "provider_name": "DeepSeek（官方）",
      "configured": true,
      "last4": "5678",
      "version": 1,
      "updated_at": "2026-12-06T08:00:00Z"
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "数据已被他人更新，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
          }
        ]
      }
    }
  },
  "updateTenantAiSceneRoute": {
    "200": {
      "scene": "assistant_chat",
      "source": "platform",
      "configured": true,
      "key_source": "platform",
      "primary_model_id": "00000000-0000-4000-8000-000000000601",
      "primary_model_name": "DeepSeek Chat",
      "primary_provider_code": "deepseek",
      "backup_model_id": null,
      "backup_model_name": null,
      "backup_provider_code": null,
      "prompt_version": "v1",
      "version": 0,
      "updated_at": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "数据已被他人更新，请刷新后重试",
      "detail": {
        "current_version": 2
      }
    },
    "422": {
      "code": "VALIDATION_FAILED",
      "message": "参数校验失败",
      "detail": {
        "fields": [
          {
            "loc": [
              "body",
              "model_name"
            ],
            "code": "ai_model_name_invalid",
            "message": "模型名称格式无效"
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
  },
  "updateUserGroup": {
    "200": {
      "group_id": "00000000-0000-4000-8000-000000000501",
      "code": "east_sales_ops",
      "name": "华东销售运营组",
      "member_count": 1,
      "role_assignment_count": 1,
      "updated_at": "2026-12-05T10:00:00Z",
      "description": "负责华东大区日常数据维护",
      "version": 1,
      "members": [
        {
          "employee_id": "00000000-0000-4000-8000-000000000301",
          "display_name": "张明",
          "primary_department_name": "销售一部"
        }
      ],
      "hidden_member_count": 0,
      "role_assignments": [
        {
          "assignment_id": "00000000-0000-4000-8000-000000000502",
          "role": {
            "role_id": "00000000-0000-4000-8000-000000000402",
            "code": "dept_manager",
            "name": "部门经理"
          },
          "department": {
            "department_id": "00000000-0000-4000-8000-000000000203",
            "name": "华东大区"
          },
          "expires_at": null,
          "expired": false
        }
      ]
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "用户组不存在",
      "detail": null
    },
    "409": {
      "code": "OBJECT_VERSION_CONFLICT",
      "message": "用户组已被他人修改",
      "detail": null
    }
  },
  "uploadAnnouncementAsset": {
    "200": {
      "file_id": "00000000-0000-4000-8000-000000000803",
      "original_name": "cover.png",
      "extension": "png",
      "mime_type": "image/png",
      "size_bytes": 12800,
      "purpose": "inline_image"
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
              "body",
              "title"
            ],
            "code": "title_required",
            "message": "发布公告前必须填写标题"
          }
        ]
      }
    }
  },
  "uploadMultipartPart": {
    "200": {
      "part_number": 1,
      "size_bytes": 5242880,
      "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "uploaded_at": "2026-12-05T10:00:00Z",
      "session_id": "00000000-0000-4000-8000-000000000702"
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
      "message": "分片上传会话不存在或无权访问",
      "detail": null
    },
    "409": {
      "code": "MULTIPART_UPLOAD_STATE_CONFLICT",
      "message": "该分片上传会话已结束，无法继续操作",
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
  "uploadPlatformAnnouncementAsset": {
    "200": {
      "file_id": "00000000-0000-4000-8000-000000000803",
      "original_name": "cover.png",
      "extension": "png",
      "mime_type": "image/png",
      "size_bytes": 12800,
      "purpose": "inline_image"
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
              "body",
              "title"
            ],
            "code": "title_required",
            "message": "发布公告前必须填写标题"
          }
        ]
      }
    }
  }
} as const

export const namedResponseExamples = {
  "enterSupportSession": {
    "403": {
      "password_change_required": {
        "code": "PASSWORD_CHANGE_REQUIRED",
        "message": "请先修改初始密码后再继续操作",
        "detail": null
      },
      "permission_denied": {
        "code": "PERMISSION_DENIED",
        "message": "当前账号不具备可用的平台管理员身份",
        "detail": null
      },
      "support_access_ended": {
        "code": "TENANT_UNAVAILABLE",
        "message": "排障授权已到期或已失效，无法进入排障会话",
        "detail": {
          "reason": "support_access_ended"
        }
      }
    }
  },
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
  "abortMultipartUpload": {
    "401": http.post("*/api/v1/tenant/files/multipart/:session_id/abort", () => HttpResponse.json(responseExamples["abortMultipartUpload"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/files/multipart/:session_id/abort", () => HttpResponse.json(responseExamples["abortMultipartUpload"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/files/multipart/:session_id/abort", () => HttpResponse.json(responseExamples["abortMultipartUpload"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/files/multipart/:session_id/abort", () => HttpResponse.json(responseExamples["abortMultipartUpload"]["409"], { status: 409 })),
  },
  "acknowledgeMyAnnouncement": {
    "401": http.post("*/api/v1/me/announcements/:source/:version_id/ack", () => HttpResponse.json(responseExamples["acknowledgeMyAnnouncement"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/me/announcements/:source/:version_id/ack", () => HttpResponse.json(responseExamples["acknowledgeMyAnnouncement"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/me/announcements/:source/:version_id/ack", () => HttpResponse.json(responseExamples["acknowledgeMyAnnouncement"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/me/announcements/:source/:version_id/ack", () => HttpResponse.json(responseExamples["acknowledgeMyAnnouncement"]["409"], { status: 409 })),
  },
  "acknowledgeMyNotification": {
    "401": http.post("*/api/v1/me/notifications/:notification_id/ack", () => HttpResponse.json(responseExamples["acknowledgeMyNotification"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/me/notifications/:notification_id/ack", () => HttpResponse.json(responseExamples["acknowledgeMyNotification"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/me/notifications/:notification_id/ack", () => HttpResponse.json(responseExamples["acknowledgeMyNotification"]["404"], { status: 404 })),
  },
  "addUserGroupMembers": {
    "403": http.post("*/api/v1/tenant/groups/:group_id/members", () => HttpResponse.json(responseExamples["addUserGroupMembers"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/groups/:group_id/members", () => HttpResponse.json(responseExamples["addUserGroupMembers"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/groups/:group_id/members", () => HttpResponse.json(responseExamples["addUserGroupMembers"]["409"], { status: 409 })),
  },
  "applyPermissionTemplate": {
    "401": http.post("*/api/v1/tenant/grants/templates/:template_id/apply", () => HttpResponse.json(responseExamples["applyPermissionTemplate"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/grants/templates/:template_id/apply", () => HttpResponse.json(responseExamples["applyPermissionTemplate"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/grants/templates/:template_id/apply", () => HttpResponse.json(responseExamples["applyPermissionTemplate"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/grants/templates/:template_id/apply", () => HttpResponse.json(responseExamples["applyPermissionTemplate"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/grants/templates/:template_id/apply", () => HttpResponse.json(responseExamples["applyPermissionTemplate"]["422"], { status: 422 })),
  },
  "approvePlatformApproval": {
    "403": http.post("*/api/v1/platform/approvals/:approval_id/approve", () => HttpResponse.json(responseExamples["approvePlatformApproval"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/approvals/:approval_id/approve", () => HttpResponse.json(responseExamples["approvePlatformApproval"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/platform/approvals/:approval_id/approve", () => HttpResponse.json(responseExamples["approvePlatformApproval"]["409"], { status: 409 })),
  },
  "approveTenantApproval": {
    "403": http.post("*/api/v1/tenant/approvals/:approval_id/approve", () => HttpResponse.json(responseExamples["approveTenantApproval"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/approvals/:approval_id/approve", () => HttpResponse.json(responseExamples["approveTenantApproval"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/approvals/:approval_id/approve", () => HttpResponse.json(responseExamples["approveTenantApproval"]["409"], { status: 409 })),
  },
  "cancelAccessReviewCampaign": {
    "401": http.post("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/cancel", () => HttpResponse.json(responseExamples["cancelAccessReviewCampaign"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/cancel", () => HttpResponse.json(responseExamples["cancelAccessReviewCampaign"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/cancel", () => HttpResponse.json(responseExamples["cancelAccessReviewCampaign"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/cancel", () => HttpResponse.json(responseExamples["cancelAccessReviewCampaign"]["409"], { status: 409 })),
  },
  "cancelPlatformApproval": {
    "404": http.post("*/api/v1/platform/approvals/:approval_id/cancel", () => HttpResponse.json(responseExamples["cancelPlatformApproval"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/platform/approvals/:approval_id/cancel", () => HttpResponse.json(responseExamples["cancelPlatformApproval"]["409"], { status: 409 })),
  },
  "cancelTenantApproval": {
    "404": http.post("*/api/v1/tenant/approvals/:approval_id/cancel", () => HttpResponse.json(responseExamples["cancelTenantApproval"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/approvals/:approval_id/cancel", () => HttpResponse.json(responseExamples["cancelTenantApproval"]["409"], { status: 409 })),
  },
  "changePassword": {
    "401": http.post("*/api/v1/session/password", () => HttpResponse.json(responseExamples["changePassword"]["401"], { status: 401 })),
    "422": http.post("*/api/v1/session/password", () => HttpResponse.json(responseExamples["changePassword"]["422"], { status: 422 })),
  },
  "completeMultipartUpload": {
    "401": http.post("*/api/v1/tenant/files/multipart/:session_id/complete", () => HttpResponse.json(responseExamples["completeMultipartUpload"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/files/multipart/:session_id/complete", () => HttpResponse.json(responseExamples["completeMultipartUpload"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/files/multipart/:session_id/complete", () => HttpResponse.json(responseExamples["completeMultipartUpload"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/files/multipart/:session_id/complete", () => HttpResponse.json(responseExamples["completeMultipartUpload"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/files/multipart/:session_id/complete", () => HttpResponse.json(responseExamples["completeMultipartUpload"]["422"], { status: 422 })),
  },
  "confirmAssessmentFormulaMetrics": {
    "403": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/confirm-metrics", () => HttpResponse.json(responseExamples["confirmAssessmentFormulaMetrics"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/confirm-metrics", () => HttpResponse.json(responseExamples["confirmAssessmentFormulaMetrics"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/confirm-metrics", () => HttpResponse.json(responseExamples["confirmAssessmentFormulaMetrics"]["409"], { status: 409 })),
  },
  "copyAnnouncement": {
    "401": http.post("*/api/v1/tenant/announcements/:announcement_id/copy", () => HttpResponse.json(responseExamples["copyAnnouncement"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/announcements/:announcement_id/copy", () => HttpResponse.json(responseExamples["copyAnnouncement"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/announcements/:announcement_id/copy", () => HttpResponse.json(responseExamples["copyAnnouncement"]["404"], { status: 404 })),
  },
  "copyEmployeePermissions": {
    "401": http.post("*/api/v1/tenant/grants/copy", () => HttpResponse.json(responseExamples["copyEmployeePermissions"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/grants/copy", () => HttpResponse.json(responseExamples["copyEmployeePermissions"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/grants/copy", () => HttpResponse.json(responseExamples["copyEmployeePermissions"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/grants/copy", () => HttpResponse.json(responseExamples["copyEmployeePermissions"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/grants/copy", () => HttpResponse.json(responseExamples["copyEmployeePermissions"]["422"], { status: 422 })),
  },
  "copyPlatformAnnouncement": {
    "401": http.post("*/api/v1/platform/announcements/:announcement_id/copy", () => HttpResponse.json(responseExamples["copyPlatformAnnouncement"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/announcements/:announcement_id/copy", () => HttpResponse.json(responseExamples["copyPlatformAnnouncement"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/announcements/:announcement_id/copy", () => HttpResponse.json(responseExamples["copyPlatformAnnouncement"]["404"], { status: 404 })),
  },
  "createAccessReviewCampaign": {
    "401": http.post("*/api/v1/tenant/access-reviews/campaigns", () => HttpResponse.json(responseExamples["createAccessReviewCampaign"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/access-reviews/campaigns", () => HttpResponse.json(responseExamples["createAccessReviewCampaign"]["403"], { status: 403 })),
  },
  "createAnnouncementDraft": {
    "401": http.post("*/api/v1/tenant/announcements", () => HttpResponse.json(responseExamples["createAnnouncementDraft"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/announcements", () => HttpResponse.json(responseExamples["createAnnouncementDraft"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/tenant/announcements", () => HttpResponse.json(responseExamples["createAnnouncementDraft"]["422"], { status: 422 })),
  },
  "createAssessmentFormulaRevision": {
    "403": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/revisions", () => HttpResponse.json(responseExamples["createAssessmentFormulaRevision"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/revisions", () => HttpResponse.json(responseExamples["createAssessmentFormulaRevision"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/revisions", () => HttpResponse.json(responseExamples["createAssessmentFormulaRevision"]["409"], { status: 409 })),
  },
  "createAssessmentFormulaVersion": {
    "403": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions", () => HttpResponse.json(responseExamples["createAssessmentFormulaVersion"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions", () => HttpResponse.json(responseExamples["createAssessmentFormulaVersion"]["404"], { status: 404 })),
  },
  "createAssessmentResultExport": {
    "403": http.post("*/api/v1/tenant/assessments/results/exports", () => HttpResponse.json(responseExamples["createAssessmentResultExport"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/tenant/assessments/results/exports", () => HttpResponse.json(responseExamples["createAssessmentResultExport"]["422"], { status: 422 })),
  },
  "createAssessmentScheme": {
    "403": http.post("*/api/v1/tenant/assessments/schemes", () => HttpResponse.json(responseExamples["createAssessmentScheme"]["403"], { status: 403 })),
  },
  "createDataSource": {
    "403": http.post("*/api/v1/tenant/data-sources", () => HttpResponse.json(responseExamples["createDataSource"]["403"], { status: 403 })),
  },
  "createDenyRule": {
    "401": http.post("*/api/v1/tenant/grants/deny-rules", () => HttpResponse.json(responseExamples["createDenyRule"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/grants/deny-rules", () => HttpResponse.json(responseExamples["createDenyRule"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/grants/deny-rules", () => HttpResponse.json(responseExamples["createDenyRule"]["404"], { status: 404 })),
    "422": http.post("*/api/v1/tenant/grants/deny-rules", () => HttpResponse.json(responseExamples["createDenyRule"]["422"], { status: 422 })),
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
  "createDirectGrant": {
    "401": http.post("*/api/v1/tenant/grants/direct", () => HttpResponse.json(responseExamples["createDirectGrant"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/grants/direct", () => HttpResponse.json(responseExamples["createDirectGrant"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/grants/direct", () => HttpResponse.json(responseExamples["createDirectGrant"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/grants/direct", () => HttpResponse.json(responseExamples["createDirectGrant"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/grants/direct", () => HttpResponse.json(responseExamples["createDirectGrant"]["422"], { status: 422 })),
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
  "createGroupRoleAssignment": {
    "403": http.post("*/api/v1/tenant/groups/:group_id/role-assignments", () => HttpResponse.json(responseExamples["createGroupRoleAssignment"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/groups/:group_id/role-assignments", () => HttpResponse.json(responseExamples["createGroupRoleAssignment"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/groups/:group_id/role-assignments", () => HttpResponse.json(responseExamples["createGroupRoleAssignment"]["409"], { status: 409 })),
  },
  "createMyDelegation": {
    "401": http.post("*/api/v1/tenant/me/delegations", () => HttpResponse.json(responseExamples["createMyDelegation"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/me/delegations", () => HttpResponse.json(responseExamples["createMyDelegation"]["403"], { status: 403 })),
    "409": http.post("*/api/v1/tenant/me/delegations", () => HttpResponse.json(responseExamples["createMyDelegation"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/me/delegations", () => HttpResponse.json(responseExamples["createMyDelegation"]["422"], { status: 422 })),
  },
  "createPermissionTemplate": {
    "401": http.post("*/api/v1/tenant/grants/templates", () => HttpResponse.json(responseExamples["createPermissionTemplate"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/grants/templates", () => HttpResponse.json(responseExamples["createPermissionTemplate"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/tenant/grants/templates", () => HttpResponse.json(responseExamples["createPermissionTemplate"]["422"], { status: 422 })),
  },
  "createPlan": {
    "401": http.post("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["createPlan"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["createPlan"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["createPlan"]["422"], { status: 422 })),
  },
  "createPlatformAiModel": {
    "422": http.post("*/api/v1/platform/ai/providers/:provider_code/models", () => HttpResponse.json(responseExamples["createPlatformAiModel"]["422"], { status: 422 })),
  },
  "createPlatformAnnouncementDraft": {
    "401": http.post("*/api/v1/platform/announcements", () => HttpResponse.json(responseExamples["createPlatformAnnouncementDraft"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/announcements", () => HttpResponse.json(responseExamples["createPlatformAnnouncementDraft"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/platform/announcements", () => HttpResponse.json(responseExamples["createPlatformAnnouncementDraft"]["422"], { status: 422 })),
  },
  "createPlatformApproval": {
    "403": http.post("*/api/v1/platform/approvals", () => HttpResponse.json(responseExamples["createPlatformApproval"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/approvals", () => HttpResponse.json(responseExamples["createPlatformApproval"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/platform/approvals", () => HttpResponse.json(responseExamples["createPlatformApproval"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/platform/approvals", () => HttpResponse.json(responseExamples["createPlatformApproval"]["422"], { status: 422 })),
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
  "createServiceAccount": {
    "403": http.post("*/api/v1/tenant/service-accounts", () => HttpResponse.json(responseExamples["createServiceAccount"]["403"], { status: 403 })),
  },
  "createServiceAccountKey": {
    "404": http.post("*/api/v1/tenant/service-accounts/:service_account_id/keys", () => HttpResponse.json(responseExamples["createServiceAccountKey"]["404"], { status: 404 })),
  },
  "createSodRule": {
    "401": http.post("*/api/v1/tenant/grants/sod-rules", () => HttpResponse.json(responseExamples["createSodRule"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/grants/sod-rules", () => HttpResponse.json(responseExamples["createSodRule"]["403"], { status: 403 })),
    "409": http.post("*/api/v1/tenant/grants/sod-rules", () => HttpResponse.json(responseExamples["createSodRule"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/grants/sod-rules", () => HttpResponse.json(responseExamples["createSodRule"]["422"], { status: 422 })),
  },
  "createSupportAccessGrant": {
    "403": http.post("*/api/v1/tenant/support-access", () => HttpResponse.json(responseExamples["createSupportAccessGrant"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/tenant/support-access", () => HttpResponse.json(responseExamples["createSupportAccessGrant"]["422"], { status: 422 })),
  },
  "createTenant": {
    "401": http.post("*/api/v1/platform/tenants", () => HttpResponse.json(responseExamples["createTenant"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/tenants", () => HttpResponse.json(responseExamples["createTenant"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/platform/tenants", () => HttpResponse.json(responseExamples["createTenant"]["422"], { status: 422 })),
  },
  "createTenantApproval": {
    "403": http.post("*/api/v1/tenant/approvals", () => HttpResponse.json(responseExamples["createTenantApproval"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/approvals", () => HttpResponse.json(responseExamples["createTenantApproval"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/approvals", () => HttpResponse.json(responseExamples["createTenantApproval"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/approvals", () => HttpResponse.json(responseExamples["createTenantApproval"]["422"], { status: 422 })),
  },
  "decideAccessReviewItem": {
    "401": http.post("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/items/:item_id/decide", () => HttpResponse.json(responseExamples["decideAccessReviewItem"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/items/:item_id/decide", () => HttpResponse.json(responseExamples["decideAccessReviewItem"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/items/:item_id/decide", () => HttpResponse.json(responseExamples["decideAccessReviewItem"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/items/:item_id/decide", () => HttpResponse.json(responseExamples["decideAccessReviewItem"]["409"], { status: 409 })),
  },
  "deleteAiConversation": {
    "404": http.delete("*/api/v1/tenant/ai/conversations/:conversation_id", () => HttpResponse.json(responseExamples["deleteAiConversation"]["404"], { status: 404 })),
    "409": http.delete("*/api/v1/tenant/ai/conversations/:conversation_id", () => HttpResponse.json(responseExamples["deleteAiConversation"]["409"], { status: 409 })),
  },
  "deleteAnnouncementDraft": {
    "401": http.delete("*/api/v1/tenant/announcements/:announcement_id", () => HttpResponse.json(responseExamples["deleteAnnouncementDraft"]["401"], { status: 401 })),
    "403": http.delete("*/api/v1/tenant/announcements/:announcement_id", () => HttpResponse.json(responseExamples["deleteAnnouncementDraft"]["403"], { status: 403 })),
    "404": http.delete("*/api/v1/tenant/announcements/:announcement_id", () => HttpResponse.json(responseExamples["deleteAnnouncementDraft"]["404"], { status: 404 })),
    "409": http.delete("*/api/v1/tenant/announcements/:announcement_id", () => HttpResponse.json(responseExamples["deleteAnnouncementDraft"]["409"], { status: 409 })),
  },
  "deleteDenyRule": {
    "401": http.delete("*/api/v1/tenant/grants/deny-rules/:rule_id", () => HttpResponse.json(responseExamples["deleteDenyRule"]["401"], { status: 401 })),
    "403": http.delete("*/api/v1/tenant/grants/deny-rules/:rule_id", () => HttpResponse.json(responseExamples["deleteDenyRule"]["403"], { status: 403 })),
    "404": http.delete("*/api/v1/tenant/grants/deny-rules/:rule_id", () => HttpResponse.json(responseExamples["deleteDenyRule"]["404"], { status: 404 })),
    "409": http.delete("*/api/v1/tenant/grants/deny-rules/:rule_id", () => HttpResponse.json(responseExamples["deleteDenyRule"]["409"], { status: 409 })),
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
  "deleteDirectGrant": {
    "401": http.delete("*/api/v1/tenant/grants/direct/:grant_id", () => HttpResponse.json(responseExamples["deleteDirectGrant"]["401"], { status: 401 })),
    "403": http.delete("*/api/v1/tenant/grants/direct/:grant_id", () => HttpResponse.json(responseExamples["deleteDirectGrant"]["403"], { status: 403 })),
    "404": http.delete("*/api/v1/tenant/grants/direct/:grant_id", () => HttpResponse.json(responseExamples["deleteDirectGrant"]["404"], { status: 404 })),
  },
  "deletePermissionTemplate": {
    "401": http.delete("*/api/v1/tenant/grants/templates/:template_id", () => HttpResponse.json(responseExamples["deletePermissionTemplate"]["401"], { status: 401 })),
    "403": http.delete("*/api/v1/tenant/grants/templates/:template_id", () => HttpResponse.json(responseExamples["deletePermissionTemplate"]["403"], { status: 403 })),
    "404": http.delete("*/api/v1/tenant/grants/templates/:template_id", () => HttpResponse.json(responseExamples["deletePermissionTemplate"]["404"], { status: 404 })),
  },
  "deletePlatformAnnouncementDraft": {
    "401": http.delete("*/api/v1/platform/announcements/:announcement_id", () => HttpResponse.json(responseExamples["deletePlatformAnnouncementDraft"]["401"], { status: 401 })),
    "403": http.delete("*/api/v1/platform/announcements/:announcement_id", () => HttpResponse.json(responseExamples["deletePlatformAnnouncementDraft"]["403"], { status: 403 })),
    "404": http.delete("*/api/v1/platform/announcements/:announcement_id", () => HttpResponse.json(responseExamples["deletePlatformAnnouncementDraft"]["404"], { status: 404 })),
    "409": http.delete("*/api/v1/platform/announcements/:announcement_id", () => HttpResponse.json(responseExamples["deletePlatformAnnouncementDraft"]["409"], { status: 409 })),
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
  "deleteSodRule": {
    "401": http.delete("*/api/v1/tenant/grants/sod-rules/:rule_id", () => HttpResponse.json(responseExamples["deleteSodRule"]["401"], { status: 401 })),
    "403": http.delete("*/api/v1/tenant/grants/sod-rules/:rule_id", () => HttpResponse.json(responseExamples["deleteSodRule"]["403"], { status: 403 })),
    "404": http.delete("*/api/v1/tenant/grants/sod-rules/:rule_id", () => HttpResponse.json(responseExamples["deleteSodRule"]["404"], { status: 404 })),
  },
  "deleteTenantAiKey": {
    "404": http.delete("*/api/v1/tenant/ai/keys/:provider_code", () => HttpResponse.json(responseExamples["deleteTenantAiKey"]["404"], { status: 404 })),
    "422": http.delete("*/api/v1/tenant/ai/keys/:provider_code", () => HttpResponse.json(responseExamples["deleteTenantAiKey"]["422"], { status: 422 })),
  },
  "diffAssessmentFormulaVersion": {
    "404": http.get("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/diff", () => HttpResponse.json(responseExamples["diffAssessmentFormulaVersion"]["404"], { status: 404 })),
    "409": http.get("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/diff", () => HttpResponse.json(responseExamples["diffAssessmentFormulaVersion"]["409"], { status: 409 })),
  },
  "disableDataSource": {
    "404": http.post("*/api/v1/tenant/data-sources/:data_source_id/disable", () => HttpResponse.json(responseExamples["disableDataSource"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/data-sources/:data_source_id/disable", () => HttpResponse.json(responseExamples["disableDataSource"]["409"], { status: 409 })),
  },
  "disableEmployee": {
    "401": http.post("*/api/v1/tenant/users/employees/:employee_id/disable", () => HttpResponse.json(responseExamples["disableEmployee"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/users/employees/:employee_id/disable", () => HttpResponse.json(responseExamples["disableEmployee"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/users/employees/:employee_id/disable", () => HttpResponse.json(responseExamples["disableEmployee"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/users/employees/:employee_id/disable", () => HttpResponse.json(responseExamples["disableEmployee"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/users/employees/:employee_id/disable", () => HttpResponse.json(responseExamples["disableEmployee"]["422"], { status: 422 })),
  },
  "disableServiceAccount": {
    "404": http.post("*/api/v1/tenant/service-accounts/:service_account_id/disable", () => HttpResponse.json(responseExamples["disableServiceAccount"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/service-accounts/:service_account_id/disable", () => HttpResponse.json(responseExamples["disableServiceAccount"]["409"], { status: 409 })),
  },
  "disableTenant": {
    "401": http.post("*/api/v1/platform/tenants/:tenant_id/disable", () => HttpResponse.json(responseExamples["disableTenant"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/tenants/:tenant_id/disable", () => HttpResponse.json(responseExamples["disableTenant"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/tenants/:tenant_id/disable", () => HttpResponse.json(responseExamples["disableTenant"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/platform/tenants/:tenant_id/disable", () => HttpResponse.json(responseExamples["disableTenant"]["409"], { status: 409 })),
  },
  "dismissMyAnnouncementBanner": {
    "401": http.post("*/api/v1/me/announcements/:source/:version_id/dismiss", () => HttpResponse.json(responseExamples["dismissMyAnnouncementBanner"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/me/announcements/:source/:version_id/dismiss", () => HttpResponse.json(responseExamples["dismissMyAnnouncementBanner"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/me/announcements/:source/:version_id/dismiss", () => HttpResponse.json(responseExamples["dismissMyAnnouncementBanner"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/me/announcements/:source/:version_id/dismiss", () => HttpResponse.json(responseExamples["dismissMyAnnouncementBanner"]["409"], { status: 409 })),
  },
  "dismissMyNotificationBanner": {
    "401": http.post("*/api/v1/me/notifications/:notification_id/dismiss", () => HttpResponse.json(responseExamples["dismissMyNotificationBanner"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/me/notifications/:notification_id/dismiss", () => HttpResponse.json(responseExamples["dismissMyNotificationBanner"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/me/notifications/:notification_id/dismiss", () => HttpResponse.json(responseExamples["dismissMyNotificationBanner"]["404"], { status: 404 })),
  },
  "downloadAnnouncementAsset": {
    "401": http.get("*/api/v1/tenant/announcements/:announcement_id/assets/:file_id", () => HttpResponse.json(responseExamples["downloadAnnouncementAsset"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/announcements/:announcement_id/assets/:file_id", () => HttpResponse.json(responseExamples["downloadAnnouncementAsset"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/announcements/:announcement_id/assets/:file_id", () => HttpResponse.json(responseExamples["downloadAnnouncementAsset"]["404"], { status: 404 })),
  },
  "downloadAnnouncementStagedAsset": {
    "401": http.get("*/api/v1/tenant/announcements/assets/:file_id", () => HttpResponse.json(responseExamples["downloadAnnouncementStagedAsset"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/announcements/assets/:file_id", () => HttpResponse.json(responseExamples["downloadAnnouncementStagedAsset"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/announcements/assets/:file_id", () => HttpResponse.json(responseExamples["downloadAnnouncementStagedAsset"]["404"], { status: 404 })),
  },
  "downloadAssessmentResultExport": {
    "403": http.get("*/api/v1/tenant/assessments/results/exports/:export_id/file", () => HttpResponse.json(responseExamples["downloadAssessmentResultExport"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/assessments/results/exports/:export_id/file", () => HttpResponse.json(responseExamples["downloadAssessmentResultExport"]["404"], { status: 404 })),
    "409": http.get("*/api/v1/tenant/assessments/results/exports/:export_id/file", () => HttpResponse.json(responseExamples["downloadAssessmentResultExport"]["409"], { status: 409 })),
  },
  "downloadEmployeeExport": {
    "401": http.get("*/api/v1/tenant/users/exports/:export_id/file", () => HttpResponse.json(responseExamples["downloadEmployeeExport"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/users/exports/:export_id/file", () => HttpResponse.json(responseExamples["downloadEmployeeExport"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/users/exports/:export_id/file", () => HttpResponse.json(responseExamples["downloadEmployeeExport"]["404"], { status: 404 })),
    "409": http.get("*/api/v1/tenant/users/exports/:export_id/file", () => HttpResponse.json(responseExamples["downloadEmployeeExport"]["409"], { status: 409 })),
  },
  "downloadMyAnnouncementAsset": {
    "401": http.get("*/api/v1/me/announcements/:source/:version_id/assets/:file_id", () => HttpResponse.json(responseExamples["downloadMyAnnouncementAsset"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/me/announcements/:source/:version_id/assets/:file_id", () => HttpResponse.json(responseExamples["downloadMyAnnouncementAsset"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/me/announcements/:source/:version_id/assets/:file_id", () => HttpResponse.json(responseExamples["downloadMyAnnouncementAsset"]["404"], { status: 404 })),
  },
  "downloadPlatformAnnouncementAsset": {
    "401": http.get("*/api/v1/platform/announcements/:announcement_id/assets/:file_id", () => HttpResponse.json(responseExamples["downloadPlatformAnnouncementAsset"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/announcements/:announcement_id/assets/:file_id", () => HttpResponse.json(responseExamples["downloadPlatformAnnouncementAsset"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/platform/announcements/:announcement_id/assets/:file_id", () => HttpResponse.json(responseExamples["downloadPlatformAnnouncementAsset"]["404"], { status: 404 })),
  },
  "downloadPlatformAnnouncementStagedAsset": {
    "401": http.get("*/api/v1/platform/announcements/assets/:file_id", () => HttpResponse.json(responseExamples["downloadPlatformAnnouncementStagedAsset"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/announcements/assets/:file_id", () => HttpResponse.json(responseExamples["downloadPlatformAnnouncementStagedAsset"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/platform/announcements/assets/:file_id", () => HttpResponse.json(responseExamples["downloadPlatformAnnouncementStagedAsset"]["404"], { status: 404 })),
  },
  "enableDataSource": {
    "404": http.post("*/api/v1/tenant/data-sources/:data_source_id/enable", () => HttpResponse.json(responseExamples["enableDataSource"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/data-sources/:data_source_id/enable", () => HttpResponse.json(responseExamples["enableDataSource"]["409"], { status: 409 })),
  },
  "enableEmployee": {
    "401": http.post("*/api/v1/tenant/users/employees/:employee_id/enable", () => HttpResponse.json(responseExamples["enableEmployee"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/users/employees/:employee_id/enable", () => HttpResponse.json(responseExamples["enableEmployee"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/users/employees/:employee_id/enable", () => HttpResponse.json(responseExamples["enableEmployee"]["404"], { status: 404 })),
  },
  "enableServiceAccount": {
    "404": http.post("*/api/v1/tenant/service-accounts/:service_account_id/enable", () => HttpResponse.json(responseExamples["enableServiceAccount"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/service-accounts/:service_account_id/enable", () => HttpResponse.json(responseExamples["enableServiceAccount"]["409"], { status: 409 })),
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
  "enterSupportSession": {
    "401": http.post("*/api/v1/session/support", () => HttpResponse.json(responseExamples["enterSupportSession"]["401"], { status: 401 })),
    "403": {
      "password_change_required": http.post("*/api/v1/session/support", () => HttpResponse.json(namedResponseExamples["enterSupportSession"]["403"]["password_change_required"], { status: 403 })),
      "permission_denied": http.post("*/api/v1/session/support", () => HttpResponse.json(namedResponseExamples["enterSupportSession"]["403"]["permission_denied"], { status: 403 })),
      "support_access_ended": http.post("*/api/v1/session/support", () => HttpResponse.json(namedResponseExamples["enterSupportSession"]["403"]["support_access_ended"], { status: 403 })),
    },
    "404": http.post("*/api/v1/session/support", () => HttpResponse.json(responseExamples["enterSupportSession"]["404"], { status: 404 })),
    "503": http.post("*/api/v1/session/support", () => HttpResponse.json(responseExamples["enterSupportSession"]["503"], { status: 503 })),
  },
  "enterTenant": {
    "401": http.post("*/api/v1/session/tenant", () => HttpResponse.json(responseExamples["enterTenant"]["401"], { status: 401 })),
    "403": {
      "password_change_required": http.post("*/api/v1/session/tenant", () => HttpResponse.json(namedResponseExamples["enterTenant"]["403"]["password_change_required"], { status: 403 })),
      "tenant_unavailable": http.post("*/api/v1/session/tenant", () => HttpResponse.json(namedResponseExamples["enterTenant"]["403"]["tenant_unavailable"], { status: 403 })),
    },
    "503": http.post("*/api/v1/session/tenant", () => HttpResponse.json(responseExamples["enterTenant"]["503"], { status: 503 })),
  },
  "estimateAnnouncementRecipients": {
    "401": http.post("*/api/v1/tenant/announcements/:announcement_id/recipient-estimate", () => HttpResponse.json(responseExamples["estimateAnnouncementRecipients"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/announcements/:announcement_id/recipient-estimate", () => HttpResponse.json(responseExamples["estimateAnnouncementRecipients"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/announcements/:announcement_id/recipient-estimate", () => HttpResponse.json(responseExamples["estimateAnnouncementRecipients"]["404"], { status: 404 })),
  },
  "estimatePlatformAnnouncementRecipients": {
    "401": http.post("*/api/v1/platform/announcements/:announcement_id/recipient-estimate", () => HttpResponse.json(responseExamples["estimatePlatformAnnouncementRecipients"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/announcements/:announcement_id/recipient-estimate", () => HttpResponse.json(responseExamples["estimatePlatformAnnouncementRecipients"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/announcements/:announcement_id/recipient-estimate", () => HttpResponse.json(responseExamples["estimatePlatformAnnouncementRecipients"]["404"], { status: 404 })),
  },
  "exportAnnouncementVersionRecipients": {
    "401": http.post("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/recipients/exports", () => HttpResponse.json(responseExamples["exportAnnouncementVersionRecipients"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/recipients/exports", () => HttpResponse.json(responseExamples["exportAnnouncementVersionRecipients"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/recipients/exports", () => HttpResponse.json(responseExamples["exportAnnouncementVersionRecipients"]["404"], { status: 404 })),
    "422": http.post("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/recipients/exports", () => HttpResponse.json(responseExamples["exportAnnouncementVersionRecipients"]["422"], { status: 422 })),
  },
  "exportPlatformAnnouncementVersionRecipients": {
    "401": http.post("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/recipients/exports", () => HttpResponse.json(responseExamples["exportPlatformAnnouncementVersionRecipients"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/recipients/exports", () => HttpResponse.json(responseExamples["exportPlatformAnnouncementVersionRecipients"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/recipients/exports", () => HttpResponse.json(responseExamples["exportPlatformAnnouncementVersionRecipients"]["404"], { status: 404 })),
    "422": http.post("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/recipients/exports", () => HttpResponse.json(responseExamples["exportPlatformAnnouncementVersionRecipients"]["422"], { status: 422 })),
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
  "getAccessReviewCampaign": {
    "401": http.get("*/api/v1/tenant/access-reviews/campaigns/:campaign_id", () => HttpResponse.json(responseExamples["getAccessReviewCampaign"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/access-reviews/campaigns/:campaign_id", () => HttpResponse.json(responseExamples["getAccessReviewCampaign"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/access-reviews/campaigns/:campaign_id", () => HttpResponse.json(responseExamples["getAccessReviewCampaign"]["404"], { status: 404 })),
  },
  "getAiConversation": {
    "404": http.get("*/api/v1/tenant/ai/conversations/:conversation_id", () => HttpResponse.json(responseExamples["getAiConversation"]["404"], { status: 404 })),
  },
  "getAnnouncement": {
    "401": http.get("*/api/v1/tenant/announcements/:announcement_id", () => HttpResponse.json(responseExamples["getAnnouncement"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/announcements/:announcement_id", () => HttpResponse.json(responseExamples["getAnnouncement"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/announcements/:announcement_id", () => HttpResponse.json(responseExamples["getAnnouncement"]["404"], { status: 404 })),
  },
  "getAnnouncementVersion": {
    "401": http.get("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id", () => HttpResponse.json(responseExamples["getAnnouncementVersion"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id", () => HttpResponse.json(responseExamples["getAnnouncementVersion"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id", () => HttpResponse.json(responseExamples["getAnnouncementVersion"]["404"], { status: 404 })),
  },
  "getAnnouncementVersionStats": {
    "401": http.get("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/stats", () => HttpResponse.json(responseExamples["getAnnouncementVersionStats"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/stats", () => HttpResponse.json(responseExamples["getAnnouncementVersionStats"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/stats", () => HttpResponse.json(responseExamples["getAnnouncementVersionStats"]["404"], { status: 404 })),
  },
  "getAssessmentDashboard": {
    "403": http.get("*/api/v1/tenant/assessments/dashboard", () => HttpResponse.json(responseExamples["getAssessmentDashboard"]["403"], { status: 403 })),
  },
  "getAssessmentFormulaVersion": {
    "404": http.get("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id", () => HttpResponse.json(responseExamples["getAssessmentFormulaVersion"]["404"], { status: 404 })),
  },
  "getAssessmentResultDetail": {
    "403": http.get("*/api/v1/tenant/assessments/results/:result_id", () => HttpResponse.json(responseExamples["getAssessmentResultDetail"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/assessments/results/:result_id", () => HttpResponse.json(responseExamples["getAssessmentResultDetail"]["404"], { status: 404 })),
  },
  "getAssessmentResultExport": {
    "403": http.get("*/api/v1/tenant/assessments/results/exports/:export_id", () => HttpResponse.json(responseExamples["getAssessmentResultExport"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/assessments/results/exports/:export_id", () => HttpResponse.json(responseExamples["getAssessmentResultExport"]["404"], { status: 404 })),
  },
  "getAssessmentRun": {
    "403": http.get("*/api/v1/tenant/assessments/runs/:batch_id", () => HttpResponse.json(responseExamples["getAssessmentRun"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/assessments/runs/:batch_id", () => HttpResponse.json(responseExamples["getAssessmentRun"]["404"], { status: 404 })),
  },
  "getAssessmentScheme": {
    "404": http.get("*/api/v1/tenant/assessments/schemes/:scheme_id", () => HttpResponse.json(responseExamples["getAssessmentScheme"]["404"], { status: 404 })),
  },
  "getAssessmentSchemeFetchConfig": {
    "404": http.get("*/api/v1/tenant/assessments/schemes/:scheme_id/fetch-config", () => HttpResponse.json(responseExamples["getAssessmentSchemeFetchConfig"]["404"], { status: 404 })),
  },
  "getCurrentSession": {
    "401": http.get("*/api/v1/session/me", () => HttpResponse.json(responseExamples["getCurrentSession"]["401"], { status: 401 })),
  },
  "getDataSource": {
    "404": http.get("*/api/v1/tenant/data-sources/:data_source_id", () => HttpResponse.json(responseExamples["getDataSource"]["404"], { status: 404 })),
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
  "getEmployeeEffectivePermissions": {
    "401": http.get("*/api/v1/tenant/employees/:employee_id/effective-permissions", () => HttpResponse.json(responseExamples["getEmployeeEffectivePermissions"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/employees/:employee_id/effective-permissions", () => HttpResponse.json(responseExamples["getEmployeeEffectivePermissions"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/employees/:employee_id/effective-permissions", () => HttpResponse.json(responseExamples["getEmployeeEffectivePermissions"]["404"], { status: 404 })),
  },
  "getEmployeeExport": {
    "401": http.get("*/api/v1/tenant/users/exports/:export_id", () => HttpResponse.json(responseExamples["getEmployeeExport"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/users/exports/:export_id", () => HttpResponse.json(responseExamples["getEmployeeExport"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/users/exports/:export_id", () => HttpResponse.json(responseExamples["getEmployeeExport"]["404"], { status: 404 })),
  },
  "getHealthReady": {
    "503": http.get("*/api/v1/health/ready", () => HttpResponse.json(responseExamples["getHealthReady"]["503"], { status: 503 })),
  },
  "getMultipartUploadSession": {
    "401": http.get("*/api/v1/tenant/files/multipart/:session_id", () => HttpResponse.json(responseExamples["getMultipartUploadSession"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/files/multipart/:session_id", () => HttpResponse.json(responseExamples["getMultipartUploadSession"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/files/multipart/:session_id", () => HttpResponse.json(responseExamples["getMultipartUploadSession"]["404"], { status: 404 })),
  },
  "getMyAnnouncement": {
    "401": http.get("*/api/v1/me/announcements/:source/:version_id", () => HttpResponse.json(responseExamples["getMyAnnouncement"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/me/announcements/:source/:version_id", () => HttpResponse.json(responseExamples["getMyAnnouncement"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/me/announcements/:source/:version_id", () => HttpResponse.json(responseExamples["getMyAnnouncement"]["404"], { status: 404 })),
  },
  "getMyNotificationPreferences": {
    "401": http.get("*/api/v1/me/notification-preferences", () => HttpResponse.json(responseExamples["getMyNotificationPreferences"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/me/notification-preferences", () => HttpResponse.json(responseExamples["getMyNotificationPreferences"]["403"], { status: 403 })),
  },
  "getMyNotificationSummary": {
    "401": http.get("*/api/v1/me/notifications/summary", () => HttpResponse.json(responseExamples["getMyNotificationSummary"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/me/notifications/summary", () => HttpResponse.json(responseExamples["getMyNotificationSummary"]["403"], { status: 403 })),
  },
  "getMyProfile": {
    "401": http.get("*/api/v1/profile/me", () => HttpResponse.json(responseExamples["getMyProfile"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/profile/me", () => HttpResponse.json(responseExamples["getMyProfile"]["403"], { status: 403 })),
  },
  "getMyTask": {
    "401": http.get("*/api/v1/me/tasks/:task_id", () => HttpResponse.json(responseExamples["getMyTask"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/me/tasks/:task_id", () => HttpResponse.json(responseExamples["getMyTask"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/me/tasks/:task_id", () => HttpResponse.json(responseExamples["getMyTask"]["404"], { status: 404 })),
  },
  "getPermissionTemplate": {
    "401": http.get("*/api/v1/tenant/grants/templates/:template_id", () => HttpResponse.json(responseExamples["getPermissionTemplate"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/grants/templates/:template_id", () => HttpResponse.json(responseExamples["getPermissionTemplate"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/grants/templates/:template_id", () => HttpResponse.json(responseExamples["getPermissionTemplate"]["404"], { status: 404 })),
  },
  "getPlan": {
    "401": http.get("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["getPlan"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["getPlan"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["getPlan"]["404"], { status: 404 })),
  },
  "getPlatformAiUsage": {
    "422": http.get("*/api/v1/platform/ai/usage", () => HttpResponse.json(responseExamples["getPlatformAiUsage"]["422"], { status: 422 })),
  },
  "getPlatformAnnouncement": {
    "401": http.get("*/api/v1/platform/announcements/:announcement_id", () => HttpResponse.json(responseExamples["getPlatformAnnouncement"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/announcements/:announcement_id", () => HttpResponse.json(responseExamples["getPlatformAnnouncement"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/platform/announcements/:announcement_id", () => HttpResponse.json(responseExamples["getPlatformAnnouncement"]["404"], { status: 404 })),
  },
  "getPlatformAnnouncementVersion": {
    "401": http.get("*/api/v1/platform/announcements/:announcement_id/versions/:version_id", () => HttpResponse.json(responseExamples["getPlatformAnnouncementVersion"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/announcements/:announcement_id/versions/:version_id", () => HttpResponse.json(responseExamples["getPlatformAnnouncementVersion"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/platform/announcements/:announcement_id/versions/:version_id", () => HttpResponse.json(responseExamples["getPlatformAnnouncementVersion"]["404"], { status: 404 })),
  },
  "getPlatformAnnouncementVersionStats": {
    "401": http.get("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/stats", () => HttpResponse.json(responseExamples["getPlatformAnnouncementVersionStats"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/stats", () => HttpResponse.json(responseExamples["getPlatformAnnouncementVersionStats"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/stats", () => HttpResponse.json(responseExamples["getPlatformAnnouncementVersionStats"]["404"], { status: 404 })),
  },
  "getPlatformApproval": {
    "404": http.get("*/api/v1/platform/approvals/:approval_id", () => HttpResponse.json(responseExamples["getPlatformApproval"]["404"], { status: 404 })),
  },
  "getPlatformOpsHealth": {
    "401": http.get("*/api/v1/platform/ops/health", () => HttpResponse.json(responseExamples["getPlatformOpsHealth"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/ops/health", () => HttpResponse.json(responseExamples["getPlatformOpsHealth"]["403"], { status: 403 })),
  },
  "getRole": {
    "401": http.get("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["getRole"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["getRole"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["getRole"]["404"], { status: 404 })),
  },
  "getServiceAccount": {
    "404": http.get("*/api/v1/tenant/service-accounts/:service_account_id", () => HttpResponse.json(responseExamples["getServiceAccount"]["404"], { status: 404 })),
  },
  "getTenant": {
    "401": http.get("*/api/v1/platform/tenants/:tenant_id", () => HttpResponse.json(responseExamples["getTenant"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/tenants/:tenant_id", () => HttpResponse.json(responseExamples["getTenant"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/platform/tenants/:tenant_id", () => HttpResponse.json(responseExamples["getTenant"]["404"], { status: 404 })),
  },
  "getTenantAiUsage": {
    "422": http.get("*/api/v1/tenant/ai/usage", () => HttpResponse.json(responseExamples["getTenantAiUsage"]["422"], { status: 422 })),
  },
  "getTenantApproval": {
    "404": http.get("*/api/v1/tenant/approvals/:approval_id", () => HttpResponse.json(responseExamples["getTenantApproval"]["404"], { status: 404 })),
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
  "getUserGroup": {
    "404": http.get("*/api/v1/tenant/groups/:group_id", () => HttpResponse.json(responseExamples["getUserGroup"]["404"], { status: 404 })),
  },
  "initMultipartUpload": {
    "401": http.post("*/api/v1/tenant/files/multipart", () => HttpResponse.json(responseExamples["initMultipartUpload"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/files/multipart", () => HttpResponse.json(responseExamples["initMultipartUpload"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/tenant/files/multipart", () => HttpResponse.json(responseExamples["initMultipartUpload"]["422"], { status: 422 })),
  },
  "inspectDataSourceTables": {
    "403": http.get("*/api/v1/tenant/data-sources/:data_source_id/tables", () => HttpResponse.json(responseExamples["inspectDataSourceTables"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/data-sources/:data_source_id/tables", () => HttpResponse.json(responseExamples["inspectDataSourceTables"]["404"], { status: 404 })),
  },
  "launchAssessmentRun": {
    "403": http.post("*/api/v1/tenant/assessments/runs", () => HttpResponse.json(responseExamples["launchAssessmentRun"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/assessments/runs", () => HttpResponse.json(responseExamples["launchAssessmentRun"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/assessments/runs", () => HttpResponse.json(responseExamples["launchAssessmentRun"]["409"], { status: 409 })),
  },
  "listAccessReviewCampaigns": {
    "401": http.get("*/api/v1/tenant/access-reviews/campaigns", () => HttpResponse.json(responseExamples["listAccessReviewCampaigns"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/access-reviews/campaigns", () => HttpResponse.json(responseExamples["listAccessReviewCampaigns"]["403"], { status: 403 })),
  },
  "listAccessReviewItems": {
    "401": http.get("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/items", () => HttpResponse.json(responseExamples["listAccessReviewItems"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/items", () => HttpResponse.json(responseExamples["listAccessReviewItems"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/items", () => HttpResponse.json(responseExamples["listAccessReviewItems"]["404"], { status: 404 })),
  },
  "listAnnouncements": {
    "401": http.get("*/api/v1/tenant/announcements", () => HttpResponse.json(responseExamples["listAnnouncements"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/announcements", () => HttpResponse.json(responseExamples["listAnnouncements"]["403"], { status: 403 })),
  },
  "listAnnouncementTargetOptions": {
    "401": http.get("*/api/v1/tenant/announcements/target-options", () => HttpResponse.json(responseExamples["listAnnouncementTargetOptions"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/announcements/target-options", () => HttpResponse.json(responseExamples["listAnnouncementTargetOptions"]["403"], { status: 403 })),
  },
  "listAnnouncementVersionRecipients": {
    "401": http.get("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/recipients", () => HttpResponse.json(responseExamples["listAnnouncementVersionRecipients"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/recipients", () => HttpResponse.json(responseExamples["listAnnouncementVersionRecipients"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/recipients", () => HttpResponse.json(responseExamples["listAnnouncementVersionRecipients"]["404"], { status: 404 })),
  },
  "listAssessmentDashboardOptions": {
    "403": http.get("*/api/v1/tenant/assessments/dashboard/options", () => HttpResponse.json(responseExamples["listAssessmentDashboardOptions"]["403"], { status: 403 })),
  },
  "listAssessmentFormulaVersions": {
    "404": http.get("*/api/v1/tenant/assessments/schemes/:scheme_id/versions", () => HttpResponse.json(responseExamples["listAssessmentFormulaVersions"]["404"], { status: 404 })),
  },
  "listAssessmentResultOptions": {
    "403": http.get("*/api/v1/tenant/assessments/results/options", () => HttpResponse.json(responseExamples["listAssessmentResultOptions"]["403"], { status: 403 })),
  },
  "listAssessmentResults": {
    "403": http.get("*/api/v1/tenant/assessments/results", () => HttpResponse.json(responseExamples["listAssessmentResults"]["403"], { status: 403 })),
    "422": http.get("*/api/v1/tenant/assessments/results", () => HttpResponse.json(responseExamples["listAssessmentResults"]["422"], { status: 422 })),
  },
  "listAssessmentRuns": {
    "403": http.get("*/api/v1/tenant/assessments/runs", () => HttpResponse.json(responseExamples["listAssessmentRuns"]["403"], { status: 403 })),
  },
  "listAssessmentRunSchemeOptions": {
    "403": http.get("*/api/v1/tenant/assessments/runs/scheme-options", () => HttpResponse.json(responseExamples["listAssessmentRunSchemeOptions"]["403"], { status: 403 })),
  },
  "listAssessmentSchemeCollaborators": {
    "404": http.get("*/api/v1/tenant/assessments/schemes/:scheme_id/collaborators", () => HttpResponse.json(responseExamples["listAssessmentSchemeCollaborators"]["404"], { status: 404 })),
  },
  "listDelegatablePermissions": {
    "401": http.get("*/api/v1/tenant/me/delegations/delegatable", () => HttpResponse.json(responseExamples["listDelegatablePermissions"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/me/delegations/delegatable", () => HttpResponse.json(responseExamples["listDelegatablePermissions"]["403"], { status: 403 })),
  },
  "listDelegations": {
    "401": http.get("*/api/v1/tenant/grants/delegations", () => HttpResponse.json(responseExamples["listDelegations"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/grants/delegations", () => HttpResponse.json(responseExamples["listDelegations"]["403"], { status: 403 })),
    "422": http.get("*/api/v1/tenant/grants/delegations", () => HttpResponse.json(responseExamples["listDelegations"]["422"], { status: 422 })),
  },
  "listDictionaryTypes": {
    "403": http.get("*/api/v1/tenant/dictionaries/types", () => HttpResponse.json(responseExamples["listDictionaryTypes"]["403"], { status: 403 })),
  },
  "listEmployeeFilterOptions": {
    "401": http.get("*/api/v1/tenant/users/filter-options", () => HttpResponse.json(responseExamples["listEmployeeFilterOptions"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/users/filter-options", () => HttpResponse.json(responseExamples["listEmployeeFilterOptions"]["403"], { status: 403 })),
  },
  "listEmployeeGrantRules": {
    "401": http.get("*/api/v1/tenant/employees/:employee_id/grant-rules", () => HttpResponse.json(responseExamples["listEmployeeGrantRules"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/employees/:employee_id/grant-rules", () => HttpResponse.json(responseExamples["listEmployeeGrantRules"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/employees/:employee_id/grant-rules", () => HttpResponse.json(responseExamples["listEmployeeGrantRules"]["404"], { status: 404 })),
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
  "listMyAnnouncements": {
    "401": http.get("*/api/v1/me/announcements", () => HttpResponse.json(responseExamples["listMyAnnouncements"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/me/announcements", () => HttpResponse.json(responseExamples["listMyAnnouncements"]["403"], { status: 403 })),
  },
  "listMyDelegations": {
    "401": http.get("*/api/v1/tenant/me/delegations", () => HttpResponse.json(responseExamples["listMyDelegations"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/me/delegations", () => HttpResponse.json(responseExamples["listMyDelegations"]["403"], { status: 403 })),
    "422": http.get("*/api/v1/tenant/me/delegations", () => HttpResponse.json(responseExamples["listMyDelegations"]["422"], { status: 422 })),
  },
  "listMyNotifications": {
    "401": http.get("*/api/v1/me/notifications", () => HttpResponse.json(responseExamples["listMyNotifications"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/me/notifications", () => HttpResponse.json(responseExamples["listMyNotifications"]["403"], { status: 403 })),
  },
  "listMySessions": {
    "401": http.get("*/api/v1/profile/sessions", () => HttpResponse.json(responseExamples["listMySessions"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/profile/sessions", () => HttpResponse.json(responseExamples["listMySessions"]["403"], { status: 403 })),
  },
  "listMySupportAccessGrants": {
    "403": http.get("*/api/v1/platform/support-access", () => HttpResponse.json(responseExamples["listMySupportAccessGrants"]["403"], { status: 403 })),
  },
  "listMyTasks": {
    "401": http.get("*/api/v1/me/tasks", () => HttpResponse.json(responseExamples["listMyTasks"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/me/tasks", () => HttpResponse.json(responseExamples["listMyTasks"]["403"], { status: 403 })),
  },
  "listMyTenants": {
    "401": http.get("*/api/v1/session/tenants", () => HttpResponse.json(responseExamples["listMyTenants"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/session/tenants", () => HttpResponse.json(responseExamples["listMyTenants"]["403"], { status: 403 })),
  },
  "listPendingAnnouncements": {
    "401": http.get("*/api/v1/me/announcements/pending", () => HttpResponse.json(responseExamples["listPendingAnnouncements"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/me/announcements/pending", () => HttpResponse.json(responseExamples["listPendingAnnouncements"]["403"], { status: 403 })),
  },
  "listPermissionCatalog": {
    "401": http.get("*/api/v1/tenant/roles/permission-catalog", () => HttpResponse.json(responseExamples["listPermissionCatalog"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/roles/permission-catalog", () => HttpResponse.json(responseExamples["listPermissionCatalog"]["403"], { status: 403 })),
  },
  "listPermissionHolders": {
    "401": http.get("*/api/v1/tenant/grants/holders", () => HttpResponse.json(responseExamples["listPermissionHolders"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/grants/holders", () => HttpResponse.json(responseExamples["listPermissionHolders"]["403"], { status: 403 })),
    "422": http.get("*/api/v1/tenant/grants/holders", () => HttpResponse.json(responseExamples["listPermissionHolders"]["422"], { status: 422 })),
  },
  "listPermissionTemplates": {
    "401": http.get("*/api/v1/tenant/grants/templates", () => HttpResponse.json(responseExamples["listPermissionTemplates"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/grants/templates", () => HttpResponse.json(responseExamples["listPermissionTemplates"]["403"], { status: 403 })),
    "422": http.get("*/api/v1/tenant/grants/templates", () => HttpResponse.json(responseExamples["listPermissionTemplates"]["422"], { status: 422 })),
  },
  "listPlanPermissionOptions": {
    "401": http.get("*/api/v1/platform/plans/permission-options", () => HttpResponse.json(responseExamples["listPlanPermissionOptions"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/plans/permission-options", () => HttpResponse.json(responseExamples["listPlanPermissionOptions"]["403"], { status: 403 })),
  },
  "listPlans": {
    "401": http.get("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["listPlans"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["listPlans"]["403"], { status: 403 })),
  },
  "listPlatformAccounts": {
    "401": http.get("*/api/v1/platform/accounts", () => HttpResponse.json(responseExamples["listPlatformAccounts"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/accounts", () => HttpResponse.json(responseExamples["listPlatformAccounts"]["403"], { status: 403 })),
    "422": http.get("*/api/v1/platform/accounts", () => HttpResponse.json(responseExamples["listPlatformAccounts"]["422"], { status: 422 })),
  },
  "listPlatformAdmins": {
    "401": http.get("*/api/v1/platform/admins", () => HttpResponse.json(responseExamples["listPlatformAdmins"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/admins", () => HttpResponse.json(responseExamples["listPlatformAdmins"]["403"], { status: 403 })),
  },
  "listPlatformAnnouncements": {
    "401": http.get("*/api/v1/platform/announcements", () => HttpResponse.json(responseExamples["listPlatformAnnouncements"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/announcements", () => HttpResponse.json(responseExamples["listPlatformAnnouncements"]["403"], { status: 403 })),
  },
  "listPlatformAnnouncementTargetOptions": {
    "401": http.get("*/api/v1/platform/announcements/target-options", () => HttpResponse.json(responseExamples["listPlatformAnnouncementTargetOptions"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/announcements/target-options", () => HttpResponse.json(responseExamples["listPlatformAnnouncementTargetOptions"]["403"], { status: 403 })),
  },
  "listPlatformAnnouncementVersionRecipients": {
    "401": http.get("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/recipients", () => HttpResponse.json(responseExamples["listPlatformAnnouncementVersionRecipients"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/recipients", () => HttpResponse.json(responseExamples["listPlatformAnnouncementVersionRecipients"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/recipients", () => HttpResponse.json(responseExamples["listPlatformAnnouncementVersionRecipients"]["404"], { status: 404 })),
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
  "listSodRules": {
    "401": http.get("*/api/v1/tenant/grants/sod-rules", () => HttpResponse.json(responseExamples["listSodRules"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/grants/sod-rules", () => HttpResponse.json(responseExamples["listSodRules"]["403"], { status: 403 })),
    "422": http.get("*/api/v1/tenant/grants/sod-rules", () => HttpResponse.json(responseExamples["listSodRules"]["422"], { status: 422 })),
  },
  "listTemporaryGrants": {
    "401": http.get("*/api/v1/tenant/grants/temporary", () => HttpResponse.json(responseExamples["listTemporaryGrants"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/grants/temporary", () => HttpResponse.json(responseExamples["listTemporaryGrants"]["403"], { status: 403 })),
    "422": http.get("*/api/v1/tenant/grants/temporary", () => HttpResponse.json(responseExamples["listTemporaryGrants"]["422"], { status: 422 })),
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
    "403": http.post("*/api/v1/session/login", () => HttpResponse.json(responseExamples["login"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/session/login", () => HttpResponse.json(responseExamples["login"]["422"], { status: 422 })),
    "429": http.post("*/api/v1/session/login", () => HttpResponse.json(responseExamples["login"]["429"], { status: 429 })),
  },
  "logout": {
    "401": http.post("*/api/v1/session/logout", () => HttpResponse.json(responseExamples["logout"]["401"], { status: 401 })),
  },
  "markMyNotificationsRead": {
    "401": http.post("*/api/v1/me/notifications/read", () => HttpResponse.json(responseExamples["markMyNotificationsRead"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/me/notifications/read", () => HttpResponse.json(responseExamples["markMyNotificationsRead"]["403"], { status: 403 })),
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
  "previewAssessmentSchemeFetch": {
    "403": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/fetch-preview", () => HttpResponse.json(responseExamples["previewAssessmentSchemeFetch"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/fetch-preview", () => HttpResponse.json(responseExamples["previewAssessmentSchemeFetch"]["404"], { status: 404 })),
    "422": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/fetch-preview", () => HttpResponse.json(responseExamples["previewAssessmentSchemeFetch"]["422"], { status: 422 })),
  },
  "previewDataSourceConnection": {
    "403": http.post("*/api/v1/tenant/data-sources/preview-connection", () => HttpResponse.json(responseExamples["previewDataSourceConnection"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/data-sources/preview-connection", () => HttpResponse.json(responseExamples["previewDataSourceConnection"]["404"], { status: 404 })),
  },
  "previewEmployeeTransfer": {
    "401": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer/preview", () => HttpResponse.json(responseExamples["previewEmployeeTransfer"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer/preview", () => HttpResponse.json(responseExamples["previewEmployeeTransfer"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer/preview", () => HttpResponse.json(responseExamples["previewEmployeeTransfer"]["404"], { status: 404 })),
    "422": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer/preview", () => HttpResponse.json(responseExamples["previewEmployeeTransfer"]["422"], { status: 422 })),
  },
  "publishAnnouncement": {
    "401": http.post("*/api/v1/tenant/announcements/:announcement_id/publish", () => HttpResponse.json(responseExamples["publishAnnouncement"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/announcements/:announcement_id/publish", () => HttpResponse.json(responseExamples["publishAnnouncement"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/announcements/:announcement_id/publish", () => HttpResponse.json(responseExamples["publishAnnouncement"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/announcements/:announcement_id/publish", () => HttpResponse.json(responseExamples["publishAnnouncement"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/announcements/:announcement_id/publish", () => HttpResponse.json(responseExamples["publishAnnouncement"]["422"], { status: 422 })),
  },
  "publishPlatformAnnouncement": {
    "401": http.post("*/api/v1/platform/announcements/:announcement_id/publish", () => HttpResponse.json(responseExamples["publishPlatformAnnouncement"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/announcements/:announcement_id/publish", () => HttpResponse.json(responseExamples["publishPlatformAnnouncement"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/announcements/:announcement_id/publish", () => HttpResponse.json(responseExamples["publishPlatformAnnouncement"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/platform/announcements/:announcement_id/publish", () => HttpResponse.json(responseExamples["publishPlatformAnnouncement"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/platform/announcements/:announcement_id/publish", () => HttpResponse.json(responseExamples["publishPlatformAnnouncement"]["422"], { status: 422 })),
  },
  "recordMyAnnouncementView": {
    "401": http.post("*/api/v1/me/announcements/:source/:version_id/view", () => HttpResponse.json(responseExamples["recordMyAnnouncementView"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/me/announcements/:source/:version_id/view", () => HttpResponse.json(responseExamples["recordMyAnnouncementView"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/me/announcements/:source/:version_id/view", () => HttpResponse.json(responseExamples["recordMyAnnouncementView"]["404"], { status: 404 })),
  },
  "refreshSession": {
    "401": {
      "auth_required": http.post("*/api/v1/session/refresh", () => HttpResponse.json(namedResponseExamples["refreshSession"]["401"]["auth_required"], { status: 401 })),
      "auth_session_revoked": http.post("*/api/v1/session/refresh", () => HttpResponse.json(namedResponseExamples["refreshSession"]["401"]["auth_session_revoked"], { status: 401 })),
    },
  },
  "rejectPlatformApproval": {
    "403": http.post("*/api/v1/platform/approvals/:approval_id/reject", () => HttpResponse.json(responseExamples["rejectPlatformApproval"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/approvals/:approval_id/reject", () => HttpResponse.json(responseExamples["rejectPlatformApproval"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/platform/approvals/:approval_id/reject", () => HttpResponse.json(responseExamples["rejectPlatformApproval"]["409"], { status: 409 })),
  },
  "rejectTenantApproval": {
    "403": http.post("*/api/v1/tenant/approvals/:approval_id/reject", () => HttpResponse.json(responseExamples["rejectTenantApproval"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/approvals/:approval_id/reject", () => HttpResponse.json(responseExamples["rejectTenantApproval"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/approvals/:approval_id/reject", () => HttpResponse.json(responseExamples["rejectTenantApproval"]["409"], { status: 409 })),
  },
  "remindAnnouncementUnviewed": {
    "401": http.post("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/remind", () => HttpResponse.json(responseExamples["remindAnnouncementUnviewed"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/remind", () => HttpResponse.json(responseExamples["remindAnnouncementUnviewed"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/remind", () => HttpResponse.json(responseExamples["remindAnnouncementUnviewed"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/remind", () => HttpResponse.json(responseExamples["remindAnnouncementUnviewed"]["409"], { status: 409 })),
    "429": http.post("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/remind", () => HttpResponse.json(responseExamples["remindAnnouncementUnviewed"]["429"], { status: 429 })),
  },
  "remindPlatformAnnouncementUnviewed": {
    "401": http.post("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/remind", () => HttpResponse.json(responseExamples["remindPlatformAnnouncementUnviewed"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/remind", () => HttpResponse.json(responseExamples["remindPlatformAnnouncementUnviewed"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/remind", () => HttpResponse.json(responseExamples["remindPlatformAnnouncementUnviewed"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/remind", () => HttpResponse.json(responseExamples["remindPlatformAnnouncementUnviewed"]["409"], { status: 409 })),
    "429": http.post("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/remind", () => HttpResponse.json(responseExamples["remindPlatformAnnouncementUnviewed"]["429"], { status: 429 })),
  },
  "reorderDictionaryItems": {
    "403": http.put("*/api/v1/tenant/dictionaries/types/:type_id/items/order", () => HttpResponse.json(responseExamples["reorderDictionaryItems"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/tenant/dictionaries/types/:type_id/items/order", () => HttpResponse.json(responseExamples["reorderDictionaryItems"]["404"], { status: 404 })),
    "409": http.put("*/api/v1/tenant/dictionaries/types/:type_id/items/order", () => HttpResponse.json(responseExamples["reorderDictionaryItems"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/dictionaries/types/:type_id/items/order", () => HttpResponse.json(responseExamples["reorderDictionaryItems"]["422"], { status: 422 })),
  },
  "requestAssessmentFormulaPublish": {
    "403": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/request-publish", () => HttpResponse.json(responseExamples["requestAssessmentFormulaPublish"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/request-publish", () => HttpResponse.json(responseExamples["requestAssessmentFormulaPublish"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/request-publish", () => HttpResponse.json(responseExamples["requestAssessmentFormulaPublish"]["409"], { status: 409 })),
  },
  "resetPlatformAdminPassword": {
    "401": http.post("*/api/v1/platform/admins/:account_id/reset-password", () => HttpResponse.json(responseExamples["resetPlatformAdminPassword"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/admins/:account_id/reset-password", () => HttpResponse.json(responseExamples["resetPlatformAdminPassword"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/admins/:account_id/reset-password", () => HttpResponse.json(responseExamples["resetPlatformAdminPassword"]["404"], { status: 404 })),
  },
  "retryAssessmentResultExport": {
    "403": http.post("*/api/v1/tenant/assessments/results/exports/:export_id/retry", () => HttpResponse.json(responseExamples["retryAssessmentResultExport"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/assessments/results/exports/:export_id/retry", () => HttpResponse.json(responseExamples["retryAssessmentResultExport"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/assessments/results/exports/:export_id/retry", () => HttpResponse.json(responseExamples["retryAssessmentResultExport"]["409"], { status: 409 })),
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
  "revokeAnnouncement": {
    "401": http.post("*/api/v1/tenant/announcements/:announcement_id/revoke", () => HttpResponse.json(responseExamples["revokeAnnouncement"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/announcements/:announcement_id/revoke", () => HttpResponse.json(responseExamples["revokeAnnouncement"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/announcements/:announcement_id/revoke", () => HttpResponse.json(responseExamples["revokeAnnouncement"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/announcements/:announcement_id/revoke", () => HttpResponse.json(responseExamples["revokeAnnouncement"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/announcements/:announcement_id/revoke", () => HttpResponse.json(responseExamples["revokeAnnouncement"]["422"], { status: 422 })),
  },
  "revokeDelegation": {
    "401": http.post("*/api/v1/tenant/grants/delegations/:delegation_id/revoke", () => HttpResponse.json(responseExamples["revokeDelegation"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/grants/delegations/:delegation_id/revoke", () => HttpResponse.json(responseExamples["revokeDelegation"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/grants/delegations/:delegation_id/revoke", () => HttpResponse.json(responseExamples["revokeDelegation"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/grants/delegations/:delegation_id/revoke", () => HttpResponse.json(responseExamples["revokeDelegation"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/grants/delegations/:delegation_id/revoke", () => HttpResponse.json(responseExamples["revokeDelegation"]["422"], { status: 422 })),
  },
  "revokeMyDelegation": {
    "401": http.post("*/api/v1/tenant/me/delegations/:delegation_id/revoke", () => HttpResponse.json(responseExamples["revokeMyDelegation"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/me/delegations/:delegation_id/revoke", () => HttpResponse.json(responseExamples["revokeMyDelegation"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/me/delegations/:delegation_id/revoke", () => HttpResponse.json(responseExamples["revokeMyDelegation"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/me/delegations/:delegation_id/revoke", () => HttpResponse.json(responseExamples["revokeMyDelegation"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/me/delegations/:delegation_id/revoke", () => HttpResponse.json(responseExamples["revokeMyDelegation"]["422"], { status: 422 })),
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
  "revokePlatformAnnouncement": {
    "401": http.post("*/api/v1/platform/announcements/:announcement_id/revoke", () => HttpResponse.json(responseExamples["revokePlatformAnnouncement"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/announcements/:announcement_id/revoke", () => HttpResponse.json(responseExamples["revokePlatformAnnouncement"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/announcements/:announcement_id/revoke", () => HttpResponse.json(responseExamples["revokePlatformAnnouncement"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/platform/announcements/:announcement_id/revoke", () => HttpResponse.json(responseExamples["revokePlatformAnnouncement"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/platform/announcements/:announcement_id/revoke", () => HttpResponse.json(responseExamples["revokePlatformAnnouncement"]["422"], { status: 422 })),
  },
  "revokeServiceAccountKey": {
    "404": http.post("*/api/v1/tenant/service-accounts/:service_account_id/keys/:key_id/revoke", () => HttpResponse.json(responseExamples["revokeServiceAccountKey"]["404"], { status: 404 })),
  },
  "revokeSupportAccessGrant": {
    "404": http.post("*/api/v1/tenant/support-access/:grant_id/revoke", () => HttpResponse.json(responseExamples["revokeSupportAccessGrant"]["404"], { status: 404 })),
    "422": http.post("*/api/v1/tenant/support-access/:grant_id/revoke", () => HttpResponse.json(responseExamples["revokeSupportAccessGrant"]["422"], { status: 422 })),
  },
  "revokeTemporaryGrant": {
    "401": http.post("*/api/v1/tenant/grants/temporary/:source_type/:source_id/revoke", () => HttpResponse.json(responseExamples["revokeTemporaryGrant"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/grants/temporary/:source_type/:source_id/revoke", () => HttpResponse.json(responseExamples["revokeTemporaryGrant"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/grants/temporary/:source_type/:source_id/revoke", () => HttpResponse.json(responseExamples["revokeTemporaryGrant"]["404"], { status: 404 })),
  },
  "runAiFormFill": {
    "403": http.post("*/api/v1/tenant/ai/form-fill", () => HttpResponse.json(responseExamples["runAiFormFill"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/tenant/ai/form-fill", () => HttpResponse.json(responseExamples["runAiFormFill"]["422"], { status: 422 })),
    "429": http.post("*/api/v1/tenant/ai/form-fill", () => HttpResponse.json(responseExamples["runAiFormFill"]["429"], { status: 429 })),
    "503": http.post("*/api/v1/tenant/ai/form-fill", () => HttpResponse.json(responseExamples["runAiFormFill"]["503"], { status: 503 })),
  },
  "runAiListFilter": {
    "403": http.post("*/api/v1/tenant/ai/list-filter", () => HttpResponse.json(responseExamples["runAiListFilter"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/tenant/ai/list-filter", () => HttpResponse.json(responseExamples["runAiListFilter"]["422"], { status: 422 })),
    "429": http.post("*/api/v1/tenant/ai/list-filter", () => HttpResponse.json(responseExamples["runAiListFilter"]["429"], { status: 429 })),
    "503": http.post("*/api/v1/tenant/ai/list-filter", () => HttpResponse.json(responseExamples["runAiListFilter"]["503"], { status: 503 })),
  },
  "runAiRecordSummary": {
    "403": http.post("*/api/v1/tenant/ai/record-summary", () => HttpResponse.json(responseExamples["runAiRecordSummary"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/ai/record-summary", () => HttpResponse.json(responseExamples["runAiRecordSummary"]["404"], { status: 404 })),
    "422": http.post("*/api/v1/tenant/ai/record-summary", () => HttpResponse.json(responseExamples["runAiRecordSummary"]["422"], { status: 422 })),
    "429": http.post("*/api/v1/tenant/ai/record-summary", () => HttpResponse.json(responseExamples["runAiRecordSummary"]["429"], { status: 429 })),
    "503": http.post("*/api/v1/tenant/ai/record-summary", () => HttpResponse.json(responseExamples["runAiRecordSummary"]["503"], { status: 503 })),
  },
  "runAiWritingAssist": {
    "403": http.post("*/api/v1/tenant/ai/writing-assist", () => HttpResponse.json(responseExamples["runAiWritingAssist"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/tenant/ai/writing-assist", () => HttpResponse.json(responseExamples["runAiWritingAssist"]["422"], { status: 422 })),
    "429": http.post("*/api/v1/tenant/ai/writing-assist", () => HttpResponse.json(responseExamples["runAiWritingAssist"]["429"], { status: 429 })),
    "503": http.post("*/api/v1/tenant/ai/writing-assist", () => HttpResponse.json(responseExamples["runAiWritingAssist"]["503"], { status: 503 })),
  },
  "saveAiConfirmationDecision": {
    "404": http.post("*/api/v1/tenant/ai/confirmations/:confirmation_id/decision", () => HttpResponse.json(responseExamples["saveAiConfirmationDecision"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/ai/confirmations/:confirmation_id/decision", () => HttpResponse.json(responseExamples["saveAiConfirmationDecision"]["409"], { status: 409 })),
  },
  "streamAiChat": {
    "403": http.post("*/api/v1/tenant/ai/conversations/:conversation_id/chat", () => HttpResponse.json(responseExamples["streamAiChat"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/ai/conversations/:conversation_id/chat", () => HttpResponse.json(responseExamples["streamAiChat"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/ai/conversations/:conversation_id/chat", () => HttpResponse.json(responseExamples["streamAiChat"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/ai/conversations/:conversation_id/chat", () => HttpResponse.json(responseExamples["streamAiChat"]["422"], { status: 422 })),
    "429": http.post("*/api/v1/tenant/ai/conversations/:conversation_id/chat", () => HttpResponse.json(responseExamples["streamAiChat"]["429"], { status: 429 })),
    "503": http.post("*/api/v1/tenant/ai/conversations/:conversation_id/chat", () => HttpResponse.json(responseExamples["streamAiChat"]["503"], { status: 503 })),
  },
  "testDataSourceConnection": {
    "403": http.post("*/api/v1/tenant/data-sources/:data_source_id/test-connection", () => HttpResponse.json(responseExamples["testDataSourceConnection"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/data-sources/:data_source_id/test-connection", () => HttpResponse.json(responseExamples["testDataSourceConnection"]["404"], { status: 404 })),
  },
  "testPlatformAiProvider": {
    "404": http.post("*/api/v1/platform/ai/providers/:provider_code/test", () => HttpResponse.json(responseExamples["testPlatformAiProvider"]["404"], { status: 404 })),
    "422": http.post("*/api/v1/platform/ai/providers/:provider_code/test", () => HttpResponse.json(responseExamples["testPlatformAiProvider"]["422"], { status: 422 })),
    "429": http.post("*/api/v1/platform/ai/providers/:provider_code/test", () => HttpResponse.json(responseExamples["testPlatformAiProvider"]["429"], { status: 429 })),
  },
  "testTenantAiKey": {
    "404": http.post("*/api/v1/tenant/ai/keys/:provider_code/test", () => HttpResponse.json(responseExamples["testTenantAiKey"]["404"], { status: 404 })),
    "422": http.post("*/api/v1/tenant/ai/keys/:provider_code/test", () => HttpResponse.json(responseExamples["testTenantAiKey"]["422"], { status: 422 })),
    "429": http.post("*/api/v1/tenant/ai/keys/:provider_code/test", () => HttpResponse.json(responseExamples["testTenantAiKey"]["429"], { status: 429 })),
  },
  "transferEmployee": {
    "401": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer", () => HttpResponse.json(responseExamples["transferEmployee"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer", () => HttpResponse.json(responseExamples["transferEmployee"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer", () => HttpResponse.json(responseExamples["transferEmployee"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer", () => HttpResponse.json(responseExamples["transferEmployee"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/users/employees/:employee_id/transfer", () => HttpResponse.json(responseExamples["transferEmployee"]["422"], { status: 422 })),
  },
  "trialRunAssessmentFormula": {
    "403": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/trial-run", () => HttpResponse.json(responseExamples["trialRunAssessmentFormula"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/trial-run", () => HttpResponse.json(responseExamples["trialRunAssessmentFormula"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/trial-run", () => HttpResponse.json(responseExamples["trialRunAssessmentFormula"]["409"], { status: 409 })),
  },
  "triggerAssessmentFormulaExtraction": {
    "403": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/extract", () => HttpResponse.json(responseExamples["triggerAssessmentFormulaExtraction"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/extract", () => HttpResponse.json(responseExamples["triggerAssessmentFormulaExtraction"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/extract", () => HttpResponse.json(responseExamples["triggerAssessmentFormulaExtraction"]["409"], { status: 409 })),
  },
  "unbanPlatformAccount": {
    "401": http.post("*/api/v1/platform/accounts/:account_id/unban", () => HttpResponse.json(responseExamples["unbanPlatformAccount"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/accounts/:account_id/unban", () => HttpResponse.json(responseExamples["unbanPlatformAccount"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/platform/accounts/:account_id/unban", () => HttpResponse.json(responseExamples["unbanPlatformAccount"]["404"], { status: 404 })),
    "422": http.post("*/api/v1/platform/accounts/:account_id/unban", () => HttpResponse.json(responseExamples["unbanPlatformAccount"]["422"], { status: 422 })),
  },
  "updateAnnouncementCollaborators": {
    "401": http.put("*/api/v1/tenant/announcements/:announcement_id/collaborators", () => HttpResponse.json(responseExamples["updateAnnouncementCollaborators"]["401"], { status: 401 })),
    "403": http.put("*/api/v1/tenant/announcements/:announcement_id/collaborators", () => HttpResponse.json(responseExamples["updateAnnouncementCollaborators"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/tenant/announcements/:announcement_id/collaborators", () => HttpResponse.json(responseExamples["updateAnnouncementCollaborators"]["404"], { status: 404 })),
    "422": http.put("*/api/v1/tenant/announcements/:announcement_id/collaborators", () => HttpResponse.json(responseExamples["updateAnnouncementCollaborators"]["422"], { status: 422 })),
  },
  "updateAnnouncementDraft": {
    "401": http.patch("*/api/v1/tenant/announcements/:announcement_id/draft", () => HttpResponse.json(responseExamples["updateAnnouncementDraft"]["401"], { status: 401 })),
    "403": http.patch("*/api/v1/tenant/announcements/:announcement_id/draft", () => HttpResponse.json(responseExamples["updateAnnouncementDraft"]["403"], { status: 403 })),
    "404": http.patch("*/api/v1/tenant/announcements/:announcement_id/draft", () => HttpResponse.json(responseExamples["updateAnnouncementDraft"]["404"], { status: 404 })),
    "409": http.patch("*/api/v1/tenant/announcements/:announcement_id/draft", () => HttpResponse.json(responseExamples["updateAnnouncementDraft"]["409"], { status: 409 })),
    "422": http.patch("*/api/v1/tenant/announcements/:announcement_id/draft", () => HttpResponse.json(responseExamples["updateAnnouncementDraft"]["422"], { status: 422 })),
  },
  "updateAssessmentFormulaDraft": {
    "403": http.patch("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id", () => HttpResponse.json(responseExamples["updateAssessmentFormulaDraft"]["403"], { status: 403 })),
    "404": http.patch("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id", () => HttpResponse.json(responseExamples["updateAssessmentFormulaDraft"]["404"], { status: 404 })),
    "409": http.patch("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id", () => HttpResponse.json(responseExamples["updateAssessmentFormulaDraft"]["409"], { status: 409 })),
  },
  "updateAssessmentScheme": {
    "403": http.patch("*/api/v1/tenant/assessments/schemes/:scheme_id", () => HttpResponse.json(responseExamples["updateAssessmentScheme"]["403"], { status: 403 })),
    "404": http.patch("*/api/v1/tenant/assessments/schemes/:scheme_id", () => HttpResponse.json(responseExamples["updateAssessmentScheme"]["404"], { status: 404 })),
    "409": http.patch("*/api/v1/tenant/assessments/schemes/:scheme_id", () => HttpResponse.json(responseExamples["updateAssessmentScheme"]["409"], { status: 409 })),
  },
  "updateAssessmentSchemeCollaborators": {
    "403": http.put("*/api/v1/tenant/assessments/schemes/:scheme_id/collaborators", () => HttpResponse.json(responseExamples["updateAssessmentSchemeCollaborators"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/tenant/assessments/schemes/:scheme_id/collaborators", () => HttpResponse.json(responseExamples["updateAssessmentSchemeCollaborators"]["404"], { status: 404 })),
    "409": http.put("*/api/v1/tenant/assessments/schemes/:scheme_id/collaborators", () => HttpResponse.json(responseExamples["updateAssessmentSchemeCollaborators"]["409"], { status: 409 })),
  },
  "updateAssessmentSchemeFetchConfig": {
    "403": http.put("*/api/v1/tenant/assessments/schemes/:scheme_id/fetch-config", () => HttpResponse.json(responseExamples["updateAssessmentSchemeFetchConfig"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/tenant/assessments/schemes/:scheme_id/fetch-config", () => HttpResponse.json(responseExamples["updateAssessmentSchemeFetchConfig"]["404"], { status: 404 })),
    "409": http.put("*/api/v1/tenant/assessments/schemes/:scheme_id/fetch-config", () => HttpResponse.json(responseExamples["updateAssessmentSchemeFetchConfig"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/assessments/schemes/:scheme_id/fetch-config", () => HttpResponse.json(responseExamples["updateAssessmentSchemeFetchConfig"]["422"], { status: 422 })),
  },
  "updateDataSource": {
    "403": http.patch("*/api/v1/tenant/data-sources/:data_source_id", () => HttpResponse.json(responseExamples["updateDataSource"]["403"], { status: 403 })),
    "404": http.patch("*/api/v1/tenant/data-sources/:data_source_id", () => HttpResponse.json(responseExamples["updateDataSource"]["404"], { status: 404 })),
    "409": http.patch("*/api/v1/tenant/data-sources/:data_source_id", () => HttpResponse.json(responseExamples["updateDataSource"]["409"], { status: 409 })),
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
  "updateMyNotificationPreferences": {
    "401": http.put("*/api/v1/me/notification-preferences", () => HttpResponse.json(responseExamples["updateMyNotificationPreferences"]["401"], { status: 401 })),
    "403": http.put("*/api/v1/me/notification-preferences", () => HttpResponse.json(responseExamples["updateMyNotificationPreferences"]["403"], { status: 403 })),
  },
  "updateMyProfile": {
    "401": http.put("*/api/v1/profile/me", () => HttpResponse.json(responseExamples["updateMyProfile"]["401"], { status: 401 })),
    "403": http.put("*/api/v1/profile/me", () => HttpResponse.json(responseExamples["updateMyProfile"]["403"], { status: 403 })),
    "422": http.put("*/api/v1/profile/me", () => HttpResponse.json(responseExamples["updateMyProfile"]["422"], { status: 422 })),
  },
  "updatePermissionTemplate": {
    "401": http.put("*/api/v1/tenant/grants/templates/:template_id", () => HttpResponse.json(responseExamples["updatePermissionTemplate"]["401"], { status: 401 })),
    "403": http.put("*/api/v1/tenant/grants/templates/:template_id", () => HttpResponse.json(responseExamples["updatePermissionTemplate"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/tenant/grants/templates/:template_id", () => HttpResponse.json(responseExamples["updatePermissionTemplate"]["404"], { status: 404 })),
    "409": http.put("*/api/v1/tenant/grants/templates/:template_id", () => HttpResponse.json(responseExamples["updatePermissionTemplate"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/grants/templates/:template_id", () => HttpResponse.json(responseExamples["updatePermissionTemplate"]["422"], { status: 422 })),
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
  "updatePlatformAiModel": {
    "404": http.patch("*/api/v1/platform/ai/models/:model_id", () => HttpResponse.json(responseExamples["updatePlatformAiModel"]["404"], { status: 404 })),
    "409": http.patch("*/api/v1/platform/ai/models/:model_id", () => HttpResponse.json(responseExamples["updatePlatformAiModel"]["409"], { status: 409 })),
    "422": http.patch("*/api/v1/platform/ai/models/:model_id", () => HttpResponse.json(responseExamples["updatePlatformAiModel"]["422"], { status: 422 })),
  },
  "updatePlatformAiProvider": {
    "409": http.put("*/api/v1/platform/ai/providers/:provider_code", () => HttpResponse.json(responseExamples["updatePlatformAiProvider"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/platform/ai/providers/:provider_code", () => HttpResponse.json(responseExamples["updatePlatformAiProvider"]["422"], { status: 422 })),
  },
  "updatePlatformAiSceneRoute": {
    "409": http.put("*/api/v1/platform/ai/scene-routes/:scene", () => HttpResponse.json(responseExamples["updatePlatformAiSceneRoute"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/platform/ai/scene-routes/:scene", () => HttpResponse.json(responseExamples["updatePlatformAiSceneRoute"]["422"], { status: 422 })),
  },
  "updatePlatformAnnouncementDraft": {
    "401": http.patch("*/api/v1/platform/announcements/:announcement_id/draft", () => HttpResponse.json(responseExamples["updatePlatformAnnouncementDraft"]["401"], { status: 401 })),
    "403": http.patch("*/api/v1/platform/announcements/:announcement_id/draft", () => HttpResponse.json(responseExamples["updatePlatformAnnouncementDraft"]["403"], { status: 403 })),
    "404": http.patch("*/api/v1/platform/announcements/:announcement_id/draft", () => HttpResponse.json(responseExamples["updatePlatformAnnouncementDraft"]["404"], { status: 404 })),
    "409": http.patch("*/api/v1/platform/announcements/:announcement_id/draft", () => HttpResponse.json(responseExamples["updatePlatformAnnouncementDraft"]["409"], { status: 409 })),
    "422": http.patch("*/api/v1/platform/announcements/:announcement_id/draft", () => HttpResponse.json(responseExamples["updatePlatformAnnouncementDraft"]["422"], { status: 422 })),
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
  "updateServiceAccount": {
    "403": http.patch("*/api/v1/tenant/service-accounts/:service_account_id", () => HttpResponse.json(responseExamples["updateServiceAccount"]["403"], { status: 403 })),
    "404": http.patch("*/api/v1/tenant/service-accounts/:service_account_id", () => HttpResponse.json(responseExamples["updateServiceAccount"]["404"], { status: 404 })),
    "409": http.patch("*/api/v1/tenant/service-accounts/:service_account_id", () => HttpResponse.json(responseExamples["updateServiceAccount"]["409"], { status: 409 })),
  },
  "updateSodRule": {
    "401": http.put("*/api/v1/tenant/grants/sod-rules/:rule_id", () => HttpResponse.json(responseExamples["updateSodRule"]["401"], { status: 401 })),
    "403": http.put("*/api/v1/tenant/grants/sod-rules/:rule_id", () => HttpResponse.json(responseExamples["updateSodRule"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/tenant/grants/sod-rules/:rule_id", () => HttpResponse.json(responseExamples["updateSodRule"]["404"], { status: 404 })),
    "409": http.put("*/api/v1/tenant/grants/sod-rules/:rule_id", () => HttpResponse.json(responseExamples["updateSodRule"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/grants/sod-rules/:rule_id", () => HttpResponse.json(responseExamples["updateSodRule"]["422"], { status: 422 })),
  },
  "updateTenantAiKey": {
    "409": http.put("*/api/v1/tenant/ai/keys/:provider_code", () => HttpResponse.json(responseExamples["updateTenantAiKey"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/ai/keys/:provider_code", () => HttpResponse.json(responseExamples["updateTenantAiKey"]["422"], { status: 422 })),
  },
  "updateTenantAiSceneRoute": {
    "409": http.put("*/api/v1/tenant/ai/scene-routes/:scene", () => HttpResponse.json(responseExamples["updateTenantAiSceneRoute"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/ai/scene-routes/:scene", () => HttpResponse.json(responseExamples["updateTenantAiSceneRoute"]["422"], { status: 422 })),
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
  "updateUserGroup": {
    "404": http.put("*/api/v1/tenant/groups/:group_id", () => HttpResponse.json(responseExamples["updateUserGroup"]["404"], { status: 404 })),
    "409": http.put("*/api/v1/tenant/groups/:group_id", () => HttpResponse.json(responseExamples["updateUserGroup"]["409"], { status: 409 })),
  },
  "uploadAnnouncementAsset": {
    "401": http.post("*/api/v1/tenant/announcements/assets", () => HttpResponse.json(responseExamples["uploadAnnouncementAsset"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/tenant/announcements/assets", () => HttpResponse.json(responseExamples["uploadAnnouncementAsset"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/tenant/announcements/assets", () => HttpResponse.json(responseExamples["uploadAnnouncementAsset"]["422"], { status: 422 })),
  },
  "uploadMultipartPart": {
    "401": http.put("*/api/v1/tenant/files/multipart/:session_id/parts/:part_number", () => HttpResponse.json(responseExamples["uploadMultipartPart"]["401"], { status: 401 })),
    "403": http.put("*/api/v1/tenant/files/multipart/:session_id/parts/:part_number", () => HttpResponse.json(responseExamples["uploadMultipartPart"]["403"], { status: 403 })),
    "404": http.put("*/api/v1/tenant/files/multipart/:session_id/parts/:part_number", () => HttpResponse.json(responseExamples["uploadMultipartPart"]["404"], { status: 404 })),
    "409": http.put("*/api/v1/tenant/files/multipart/:session_id/parts/:part_number", () => HttpResponse.json(responseExamples["uploadMultipartPart"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/files/multipart/:session_id/parts/:part_number", () => HttpResponse.json(responseExamples["uploadMultipartPart"]["422"], { status: 422 })),
  },
  "uploadPlatformAnnouncementAsset": {
    "401": http.post("*/api/v1/platform/announcements/assets", () => HttpResponse.json(responseExamples["uploadPlatformAnnouncementAsset"]["401"], { status: 401 })),
    "403": http.post("*/api/v1/platform/announcements/assets", () => HttpResponse.json(responseExamples["uploadPlatformAnnouncementAsset"]["403"], { status: 403 })),
    "422": http.post("*/api/v1/platform/announcements/assets", () => HttpResponse.json(responseExamples["uploadPlatformAnnouncementAsset"]["422"], { status: 422 })),
  },
} as const

export const handlers = [
  http.get("*/api/v1/tenant/assessments/results/exports/:export_id/file", () => new HttpResponse(Uint8Array.from(atob(responseExamples["downloadAssessmentResultExport"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" } })),
  http.post("*/api/v1/tenant/assessments/results/exports/:export_id/retry", () => HttpResponse.json(responseExamples["retryAssessmentResultExport"]["202"], { status: 202 })),
  http.get("*/api/v1/tenant/assessments/results/exports/:export_id", () => HttpResponse.json(responseExamples["getAssessmentResultExport"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/assessments/dashboard/options", () => HttpResponse.json(responseExamples["listAssessmentDashboardOptions"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/assessments/results/exports", () => HttpResponse.json(responseExamples["createAssessmentResultExport"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/assessments/results/options", () => HttpResponse.json(responseExamples["listAssessmentResultOptions"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/assessments/runs/scheme-options", () => HttpResponse.json(responseExamples["listAssessmentRunSchemeOptions"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/me/delegations/delegatable", () => HttpResponse.json(responseExamples["listDelegatablePermissions"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/dictionaries/types/:type_id/items/order", () => HttpResponse.json(responseExamples["reorderDictionaryItems"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/users/employees/:employee_id/transfer/preview", () => HttpResponse.json(responseExamples["previewEmployeeTransfer"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/items/:item_id/decide", () => HttpResponse.json(responseExamples["decideAccessReviewItem"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases/:canvas_id/python-nodes/:node_id/confirm", () => HttpResponse.json(responseExamples["confirmAnalysisPython"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/confirm-metrics", () => HttpResponse.json(responseExamples["confirmAssessmentFormulaMetrics"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/diff", () => HttpResponse.json(responseExamples["diffAssessmentFormulaVersion"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/extract", () => HttpResponse.json(responseExamples["triggerAssessmentFormulaExtraction"]["202"], { status: 202 })),
  http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/request-publish", () => HttpResponse.json(responseExamples["requestAssessmentFormulaPublish"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/revisions", () => HttpResponse.json(responseExamples["createAssessmentFormulaRevision"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id/trial-run", () => HttpResponse.json(responseExamples["trialRunAssessmentFormula"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id", () => HttpResponse.json(responseExamples["getAssessmentFormulaVersion"]["200"], { status: 200 })),
  http.patch("*/api/v1/tenant/assessments/schemes/:scheme_id/versions/:version_id", () => HttpResponse.json(responseExamples["updateAssessmentFormulaDraft"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/files/multipart/:session_id/parts/:part_number", () => HttpResponse.json(responseExamples["uploadMultipartPart"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/ai/providers/:provider_code/models", () => HttpResponse.json(responseExamples["createPlatformAiModel"]["201"], { status: 201 })),
  http.post("*/api/v1/platform/ai/providers/:provider_code/test", () => HttpResponse.json(responseExamples["testPlatformAiProvider"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/cancel", () => HttpResponse.json(responseExamples["cancelAccessReviewCampaign"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/items", () => HttpResponse.json(responseExamples["listAccessReviewItems"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/ai/confirmations/:confirmation_id/decision", () => HttpResponse.json(responseExamples["saveAiConfirmationDecision"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/ai/conversations/:conversation_id/chat", () => new HttpResponse(responseExamples["streamAiChat"]["200"], { status: 200, headers: { 'Content-Type': 'text/event-stream; charset=utf-8' } })),
  http.post("*/api/v1/tenant/ai/keys/:provider_code/test", () => HttpResponse.json(responseExamples["testTenantAiKey"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases/:canvas_id/execute", () => HttpResponse.json(responseExamples["executeAnalysisCanvas"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/analysis/canvases/:canvas_id/grants", () => HttpResponse.json(responseExamples["grantAnalysisCanvas"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases/:canvas_id/schema", () => HttpResponse.json(responseExamples["deriveAnalysisSchema"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/assessments/schemes/:scheme_id/collaborators", () => HttpResponse.json(responseExamples["listAssessmentSchemeCollaborators"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/assessments/schemes/:scheme_id/collaborators", () => HttpResponse.json(responseExamples["updateAssessmentSchemeCollaborators"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/assessments/schemes/:scheme_id/fetch-config", () => HttpResponse.json(responseExamples["getAssessmentSchemeFetchConfig"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/assessments/schemes/:scheme_id/fetch-config", () => HttpResponse.json(responseExamples["updateAssessmentSchemeFetchConfig"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/fetch-preview", () => HttpResponse.json(responseExamples["previewAssessmentSchemeFetch"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/assessments/schemes/:scheme_id/versions", () => HttpResponse.json(responseExamples["listAssessmentFormulaVersions"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/assessments/schemes/:scheme_id/versions", () => HttpResponse.json(responseExamples["createAssessmentFormulaVersion"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/dictionaries/types/:type_id/items", () => HttpResponse.json(responseExamples["createDictionaryItem"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/dictionaries/types/:type_id/status", () => HttpResponse.json(responseExamples["updateDictionaryTypeStatus"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/files/multipart/:session_id/abort", () => HttpResponse.json(responseExamples["abortMultipartUpload"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/files/multipart/:session_id/complete", () => HttpResponse.json(responseExamples["completeMultipartUpload"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/grants/delegations/:delegation_id/revoke", () => HttpResponse.json(responseExamples["revokeDelegation"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/grants/templates/:template_id/apply", () => HttpResponse.json(responseExamples["applyPermissionTemplate"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/me/delegations/:delegation_id/revoke", () => HttpResponse.json(responseExamples["revokeMyDelegation"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/org/departments/:department_id/move", () => HttpResponse.json(responseExamples["moveDepartment"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/users/employees/:employee_id/disable", () => HttpResponse.json(responseExamples["disableEmployee"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/users/employees/:employee_id/enable", () => HttpResponse.json(responseExamples["enableEmployee"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/users/employees/:employee_id/transfer", () => HttpResponse.json(responseExamples["transferEmployee"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/users/exports/:export_id/file", () => new HttpResponse(Uint8Array.from(atob(responseExamples["downloadEmployeeExport"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" } })),
  http.post("*/api/v1/tenant/users/exports/:export_id/retry", () => HttpResponse.json(responseExamples["retryEmployeeExport"]["202"], { status: 202 })),
  http.post("*/api/v1/tenant/grants/temporary/:source_type/:source_id/revoke", () => new HttpResponse(null, { status: 204 })),
  http.patch("*/api/v1/platform/ai/models/:model_id", () => HttpResponse.json(responseExamples["updatePlatformAiModel"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/ai/providers/:provider_code", () => HttpResponse.json(responseExamples["updatePlatformAiProvider"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/ai/scene-routes/:scene", () => HttpResponse.json(responseExamples["updatePlatformAiSceneRoute"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/announcements/assets/:file_id", () => new HttpResponse(Uint8Array.from(atob(responseExamples["downloadPlatformAnnouncementStagedAsset"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/octet-stream" } })),
  http.get("*/api/v1/tenant/access-reviews/campaigns/:campaign_id", () => HttpResponse.json(responseExamples["getAccessReviewCampaign"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/ai/conversations/:conversation_id", () => new HttpResponse(null, { status: 204 })),
  http.get("*/api/v1/tenant/ai/conversations/:conversation_id", () => HttpResponse.json(responseExamples["getAiConversation"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/ai/keys/:provider_code", () => new HttpResponse(null, { status: 204 })),
  http.put("*/api/v1/tenant/ai/keys/:provider_code", () => HttpResponse.json(responseExamples["updateTenantAiKey"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/ai/scene-routes/:scene", () => new HttpResponse(null, { status: 204 })),
  http.put("*/api/v1/tenant/ai/scene-routes/:scene", () => HttpResponse.json(responseExamples["updateTenantAiSceneRoute"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/analysis/canvases/:canvas_id", () => HttpResponse.json(responseExamples["deleteAnalysisCanvas"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/canvases/:canvas_id", () => HttpResponse.json(responseExamples["getAnalysisCanvas"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/analysis/datasets/:dataset_id", () => HttpResponse.json(responseExamples["deleteAnalysisDataset"]["200"], { status: 200 })),
  http.patch("*/api/v1/tenant/analysis/datasets/:dataset_id", () => HttpResponse.json(responseExamples["renameAnalysisDataset"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/announcements/assets/:file_id", () => new HttpResponse(Uint8Array.from(atob(responseExamples["downloadAnnouncementStagedAsset"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/octet-stream" } })),
  http.get("*/api/v1/tenant/assessments/results/:result_id", () => HttpResponse.json(responseExamples["getAssessmentResultDetail"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/assessments/runs/:batch_id", () => HttpResponse.json(responseExamples["getAssessmentRun"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/assessments/schemes/:scheme_id", () => HttpResponse.json(responseExamples["getAssessmentScheme"]["200"], { status: 200 })),
  http.patch("*/api/v1/tenant/assessments/schemes/:scheme_id", () => HttpResponse.json(responseExamples["updateAssessmentScheme"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/dictionaries/items/:item_id", () => new HttpResponse(null, { status: 204 })),
  http.put("*/api/v1/tenant/dictionaries/items/:item_id", () => HttpResponse.json(responseExamples["updateDictionaryItem"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/dictionaries/types/:type_id", () => new HttpResponse(null, { status: 204 })),
  http.get("*/api/v1/tenant/dictionaries/types/:type_id", () => HttpResponse.json(responseExamples["getDictionaryType"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/dictionaries/types/:type_id", () => HttpResponse.json(responseExamples["updateDictionaryType"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/files/multipart/:session_id", () => HttpResponse.json(responseExamples["getMultipartUploadSession"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/grants/deny-rules/:rule_id", () => new HttpResponse(null, { status: 204 })),
  http.delete("*/api/v1/tenant/grants/direct/:grant_id", () => new HttpResponse(null, { status: 204 })),
  http.delete("*/api/v1/tenant/grants/sod-rules/:rule_id", () => new HttpResponse(null, { status: 204 })),
  http.put("*/api/v1/tenant/grants/sod-rules/:rule_id", () => HttpResponse.json(responseExamples["updateSodRule"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/grants/templates/:template_id", () => new HttpResponse(null, { status: 204 })),
  http.get("*/api/v1/tenant/grants/templates/:template_id", () => HttpResponse.json(responseExamples["getPermissionTemplate"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/grants/templates/:template_id", () => HttpResponse.json(responseExamples["updatePermissionTemplate"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/org/departments/:department_id", () => new HttpResponse(null, { status: 204 })),
  http.put("*/api/v1/tenant/org/departments/:department_id", () => HttpResponse.json(responseExamples["updateDepartment"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/roles/assignments/:assignment_id", () => new HttpResponse(null, { status: 204 })),
  http.get("*/api/v1/tenant/users/employees/:employee_id", () => HttpResponse.json(responseExamples["getEmployee"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/users/employees/:employee_id", () => HttpResponse.json(responseExamples["updateEmployee"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/users/exports/:export_id", () => HttpResponse.json(responseExamples["getEmployeeExport"]["200"], { status: 200 })),
  http.get("*/api/v1/me/announcements/pending", () => HttpResponse.json(responseExamples["listPendingAnnouncements"]["200"], { status: 200 })),
  http.post("*/api/v1/me/notifications/read", () => HttpResponse.json(responseExamples["markMyNotificationsRead"]["200"], { status: 200 })),
  http.get("*/api/v1/me/notifications/summary", () => HttpResponse.json(responseExamples["getMyNotificationSummary"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/ai/prompt-versions", () => HttpResponse.json(responseExamples["listPlatformAiPromptVersions"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/ai/providers", () => HttpResponse.json(responseExamples["listPlatformAiProviders"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/ai/scene-routes", () => HttpResponse.json(responseExamples["listPlatformAiSceneRoutes"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/ai/usage", () => HttpResponse.json(responseExamples["getPlatformAiUsage"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/announcements/assets", () => HttpResponse.json(responseExamples["uploadPlatformAnnouncementAsset"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/announcements/target-options", () => HttpResponse.json(responseExamples["listPlatformAnnouncementTargetOptions"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/audit-logs/exports", () => new HttpResponse(Uint8Array.from(atob(responseExamples["exportPlatformAuditLogs"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" } })),
  http.get("*/api/v1/platform/ops/health", () => HttpResponse.json(responseExamples["getPlatformOpsHealth"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/plans/permission-options", () => HttpResponse.json(responseExamples["listPlanPermissionOptions"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/tenants/admin-candidates", () => HttpResponse.json(responseExamples["listTenantAdminCandidates"]["200"], { status: 200 })),
  http.post("*/api/v1/profile/sessions/revoke-others", () => HttpResponse.json(responseExamples["revokeMyOtherSessions"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/access-reviews/campaigns", () => HttpResponse.json(responseExamples["listAccessReviewCampaigns"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/access-reviews/campaigns", () => HttpResponse.json(responseExamples["createAccessReviewCampaign"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/ai/conversations", () => HttpResponse.json(responseExamples["listAiConversations"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/ai/conversations", () => HttpResponse.json(responseExamples["createAiConversation"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/ai/form-fill", () => HttpResponse.json(responseExamples["runAiFormFill"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/ai/list-filter", () => HttpResponse.json(responseExamples["runAiListFilter"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/ai/record-summary", () => HttpResponse.json(responseExamples["runAiRecordSummary"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/ai/settings", () => HttpResponse.json(responseExamples["getTenantAiSettings"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/ai/usage", () => HttpResponse.json(responseExamples["getTenantAiUsage"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/ai/writing-assist", () => HttpResponse.json(responseExamples["runAiWritingAssist"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/canvases", () => HttpResponse.json(responseExamples["listAnalysisCanvases"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases", () => HttpResponse.json(responseExamples["saveAnalysisCanvas"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/datasets", () => HttpResponse.json(responseExamples["listAnalysisDatasets"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/datasets", () => HttpResponse.json(responseExamples["saveAnalysisDataset"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/announcements/assets", () => HttpResponse.json(responseExamples["uploadAnnouncementAsset"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/announcements/target-options", () => HttpResponse.json(responseExamples["listAnnouncementTargetOptions"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/assessments/dashboard", () => HttpResponse.json(responseExamples["getAssessmentDashboard"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/assessments/results", () => HttpResponse.json(responseExamples["listAssessmentResults"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/assessments/runs", () => HttpResponse.json(responseExamples["listAssessmentRuns"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/assessments/runs", () => HttpResponse.json(responseExamples["launchAssessmentRun"]["202"], { status: 202 })),
  http.get("*/api/v1/tenant/assessments/schemes", () => HttpResponse.json(responseExamples["listAssessmentSchemes"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/assessments/schemes", () => HttpResponse.json(responseExamples["createAssessmentScheme"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/audit-events/exports", () => new HttpResponse(Uint8Array.from(atob(responseExamples["exportTenantAuditEvents"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" } })),
  http.post("*/api/v1/tenant/data-sources/preview-connection", () => HttpResponse.json(responseExamples["previewDataSourceConnection"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/dictionaries/types", () => HttpResponse.json(responseExamples["listDictionaryTypes"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/dictionaries/types", () => HttpResponse.json(responseExamples["createDictionaryType"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/files/multipart", () => HttpResponse.json(responseExamples["initMultipartUpload"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/files/usage", () => HttpResponse.json(responseExamples["getTenantStorageUsage"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/grants/copy", () => HttpResponse.json(responseExamples["copyEmployeePermissions"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/grants/delegations", () => HttpResponse.json(responseExamples["listDelegations"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/grants/deny-rules", () => HttpResponse.json(responseExamples["createDenyRule"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/grants/direct", () => HttpResponse.json(responseExamples["createDirectGrant"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/grants/holders", () => HttpResponse.json(responseExamples["listPermissionHolders"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/grants/sod-rules", () => HttpResponse.json(responseExamples["listSodRules"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/grants/sod-rules", () => HttpResponse.json(responseExamples["createSodRule"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/grants/templates", () => HttpResponse.json(responseExamples["listPermissionTemplates"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/grants/templates", () => HttpResponse.json(responseExamples["createPermissionTemplate"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/grants/temporary", () => HttpResponse.json(responseExamples["listTemporaryGrants"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/me/delegations", () => HttpResponse.json(responseExamples["listMyDelegations"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/me/delegations", () => HttpResponse.json(responseExamples["createMyDelegation"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/org/departments", () => HttpResponse.json(responseExamples["getDepartmentTree"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/org/departments", () => HttpResponse.json(responseExamples["createDepartment"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/roles/assignments", () => HttpResponse.json(responseExamples["createRoleAssignment"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/roles/field-catalog", () => HttpResponse.json(responseExamples["listFieldCatalog"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/roles/permission-catalog", () => HttpResponse.json(responseExamples["listPermissionCatalog"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/service-accounts/options", () => HttpResponse.json(responseExamples["listServiceAccountOptions"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/support-access/candidates", () => HttpResponse.json(responseExamples["listSupportAccessCandidates"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/users/employees", () => HttpResponse.json(responseExamples["listEmployees"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/users/employees", () => HttpResponse.json(responseExamples["createEmployee"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/users/exports", () => HttpResponse.json(responseExamples["createEmployeeExport"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/users/filter-options", () => HttpResponse.json(responseExamples["listEmployeeFilterOptions"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/tenants/:tenant_id/provisioning/abandon", () => new HttpResponse(null, { status: 204 })),
  http.post("*/api/v1/platform/tenants/:tenant_id/provisioning/retry", () => HttpResponse.json(responseExamples["retryTenantProvisioning"]["202"], { status: 202 })),
  http.post("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/recipients/exports", () => new HttpResponse(Uint8Array.from(atob(responseExamples["exportPlatformAnnouncementVersionRecipients"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" } })),
  http.post("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/recipients/exports", () => new HttpResponse(Uint8Array.from(atob(responseExamples["exportAnnouncementVersionRecipients"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" } })),
  http.get("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/recipients", () => HttpResponse.json(responseExamples["listPlatformAnnouncementVersionRecipients"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/remind", () => HttpResponse.json(responseExamples["remindPlatformAnnouncementUnviewed"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/announcements/:announcement_id/versions/:version_id/stats", () => HttpResponse.json(responseExamples["getPlatformAnnouncementVersionStats"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/recipients", () => HttpResponse.json(responseExamples["listAnnouncementVersionRecipients"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/remind", () => HttpResponse.json(responseExamples["remindAnnouncementUnviewed"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id/stats", () => HttpResponse.json(responseExamples["getAnnouncementVersionStats"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/service-accounts/:service_account_id/keys/:key_id/revoke", () => HttpResponse.json(responseExamples["revokeServiceAccountKey"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/announcements/:announcement_id/assets/:file_id", () => new HttpResponse(Uint8Array.from(atob(responseExamples["downloadPlatformAnnouncementAsset"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/octet-stream" } })),
  http.get("*/api/v1/platform/announcements/:announcement_id/versions/:version_id", () => HttpResponse.json(responseExamples["getPlatformAnnouncementVersion"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/announcements/:announcement_id/assets/:file_id", () => new HttpResponse(Uint8Array.from(atob(responseExamples["downloadAnnouncementAsset"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/octet-stream" } })),
  http.get("*/api/v1/tenant/announcements/:announcement_id/versions/:version_id", () => HttpResponse.json(responseExamples["getAnnouncementVersion"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/groups/:group_id/members/:employee_id", () => new HttpResponse(null, { status: 204 })),
  http.delete("*/api/v1/tenant/groups/:group_id/role-assignments/:assignment_id", () => new HttpResponse(null, { status: 204 })),
  http.post("*/api/v1/me/notifications/:notification_id/ack", () => HttpResponse.json(responseExamples["acknowledgeMyNotification"]["200"], { status: 200 })),
  http.post("*/api/v1/me/notifications/:notification_id/dismiss", () => HttpResponse.json(responseExamples["dismissMyNotificationBanner"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/accounts/:account_id/unban", () => HttpResponse.json(responseExamples["unbanPlatformAccount"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/admins/:account_id/force-logout", () => new HttpResponse(null, { status: 204 })),
  http.post("*/api/v1/platform/admins/:account_id/reset-password", () => HttpResponse.json(responseExamples["resetPlatformAdminPassword"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/admins/:account_id/status", () => HttpResponse.json(responseExamples["updatePlatformAdminStatus"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/announcements/:announcement_id/copy", () => HttpResponse.json(responseExamples["copyPlatformAnnouncement"]["200"], { status: 200 })),
  http.patch("*/api/v1/platform/announcements/:announcement_id/draft", () => HttpResponse.json(responseExamples["updatePlatformAnnouncementDraft"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/announcements/:announcement_id/publish", () => HttpResponse.json(responseExamples["publishPlatformAnnouncement"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/announcements/:announcement_id/recipient-estimate", () => HttpResponse.json(responseExamples["estimatePlatformAnnouncementRecipients"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/announcements/:announcement_id/revoke", () => HttpResponse.json(responseExamples["revokePlatformAnnouncement"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/approvals/:approval_id/approve", () => HttpResponse.json(responseExamples["approvePlatformApproval"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/approvals/:approval_id/cancel", () => HttpResponse.json(responseExamples["cancelPlatformApproval"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/approvals/:approval_id/reject", () => HttpResponse.json(responseExamples["rejectPlatformApproval"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/plans/:plan_id/status", () => HttpResponse.json(responseExamples["updatePlanStatus"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/tenants/:tenant_id/disable", () => HttpResponse.json(responseExamples["disableTenant"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/tenants/:tenant_id/enable", () => HttpResponse.json(responseExamples["enableTenant"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/tenants/:tenant_id/expiry", () => HttpResponse.json(responseExamples["updateTenantExpiry"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/tenants/:tenant_id/plan", () => HttpResponse.json(responseExamples["updateTenantPlan"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/tenants/:tenant_id/provisioning", () => HttpResponse.json(responseExamples["getTenantProvisioning"]["200"], { status: 200 })),
  http.post("*/api/v1/profile/sessions/:session_id/revoke", () => new HttpResponse(null, { status: 204 })),
  http.put("*/api/v1/tenant/announcements/:announcement_id/collaborators", () => HttpResponse.json(responseExamples["updateAnnouncementCollaborators"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/announcements/:announcement_id/copy", () => HttpResponse.json(responseExamples["copyAnnouncement"]["200"], { status: 200 })),
  http.patch("*/api/v1/tenant/announcements/:announcement_id/draft", () => HttpResponse.json(responseExamples["updateAnnouncementDraft"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/announcements/:announcement_id/publish", () => HttpResponse.json(responseExamples["publishAnnouncement"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/announcements/:announcement_id/recipient-estimate", () => HttpResponse.json(responseExamples["estimateAnnouncementRecipients"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/announcements/:announcement_id/revoke", () => HttpResponse.json(responseExamples["revokeAnnouncement"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/approvals/:approval_id/approve", () => HttpResponse.json(responseExamples["approveTenantApproval"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/approvals/:approval_id/cancel", () => HttpResponse.json(responseExamples["cancelTenantApproval"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/approvals/:approval_id/reject", () => HttpResponse.json(responseExamples["rejectTenantApproval"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/data-sources/:data_source_id/disable", () => HttpResponse.json(responseExamples["disableDataSource"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/data-sources/:data_source_id/enable", () => HttpResponse.json(responseExamples["enableDataSource"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/data-sources/:data_source_id/tables", () => HttpResponse.json(responseExamples["inspectDataSourceTables"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/data-sources/:data_source_id/test-connection", () => HttpResponse.json(responseExamples["testDataSourceConnection"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/employees/:employee_id/effective-permissions", () => HttpResponse.json(responseExamples["getEmployeeEffectivePermissions"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/employees/:employee_id/grant-rules", () => HttpResponse.json(responseExamples["listEmployeeGrantRules"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/groups/:group_id/members", () => HttpResponse.json(responseExamples["addUserGroupMembers"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/groups/:group_id/role-assignments", () => HttpResponse.json(responseExamples["createGroupRoleAssignment"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/service-accounts/:service_account_id/disable", () => HttpResponse.json(responseExamples["disableServiceAccount"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/service-accounts/:service_account_id/enable", () => HttpResponse.json(responseExamples["enableServiceAccount"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/service-accounts/:service_account_id/keys", () => HttpResponse.json(responseExamples["createServiceAccountKey"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/support-access/:grant_id/revoke", () => HttpResponse.json(responseExamples["revokeSupportAccessGrant"]["200"], { status: 200 })),
  http.get("*/api/v1/me/announcements/:source/:version_id/assets/:file_id", () => new HttpResponse(Uint8Array.from(atob(responseExamples["downloadMyAnnouncementAsset"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/octet-stream" } })),
  http.post("*/api/v1/me/announcements/:source/:version_id/ack", () => HttpResponse.json(responseExamples["acknowledgeMyAnnouncement"]["200"], { status: 200 })),
  http.post("*/api/v1/me/announcements/:source/:version_id/dismiss", () => HttpResponse.json(responseExamples["dismissMyAnnouncementBanner"]["200"], { status: 200 })),
  http.post("*/api/v1/me/announcements/:source/:version_id/view", () => HttpResponse.json(responseExamples["recordMyAnnouncementView"]["200"], { status: 200 })),
  http.get("*/api/v1/me/announcements/:source/:version_id", () => HttpResponse.json(responseExamples["getMyAnnouncement"]["200"], { status: 200 })),
  http.get("*/api/v1/me/tasks/:task_id", () => HttpResponse.json(responseExamples["getMyTask"]["200"], { status: 200 })),
  http.delete("*/api/v1/platform/announcements/:announcement_id", () => HttpResponse.json(responseExamples["deletePlatformAnnouncementDraft"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/announcements/:announcement_id", () => HttpResponse.json(responseExamples["getPlatformAnnouncement"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/approvals/:approval_id", () => HttpResponse.json(responseExamples["getPlatformApproval"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["getPlan"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/plans/:plan_id", () => HttpResponse.json(responseExamples["updatePlan"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/tenants/:tenant_id", () => HttpResponse.json(responseExamples["getTenant"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/announcements/:announcement_id", () => HttpResponse.json(responseExamples["deleteAnnouncementDraft"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/announcements/:announcement_id", () => HttpResponse.json(responseExamples["getAnnouncement"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/approvals/:approval_id", () => HttpResponse.json(responseExamples["getTenantApproval"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/data-sources/:data_source_id", () => HttpResponse.json(responseExamples["getDataSource"]["200"], { status: 200 })),
  http.patch("*/api/v1/tenant/data-sources/:data_source_id", () => HttpResponse.json(responseExamples["updateDataSource"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/groups/:group_id", () => new HttpResponse(null, { status: 204 })),
  http.get("*/api/v1/tenant/groups/:group_id", () => HttpResponse.json(responseExamples["getUserGroup"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/groups/:group_id", () => HttpResponse.json(responseExamples["updateUserGroup"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/roles/:role_id", () => new HttpResponse(null, { status: 204 })),
  http.get("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["getRole"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/roles/:role_id", () => HttpResponse.json(responseExamples["updateRole"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/service-accounts/:service_account_id", () => HttpResponse.json(responseExamples["getServiceAccount"]["200"], { status: 200 })),
  http.patch("*/api/v1/tenant/service-accounts/:service_account_id", () => HttpResponse.json(responseExamples["updateServiceAccount"]["200"], { status: 200 })),
  http.get("*/api/v1/events/stream", () => new HttpResponse(responseExamples["openEventStream"]["200"], { status: 200, headers: { 'Content-Type': 'text/event-stream; charset=utf-8' } })),
  http.get("*/api/v1/health/ready", () => HttpResponse.json(responseExamples["getHealthReady"]["200"], { status: 200 })),
  http.get("*/api/v1/me/announcements", () => HttpResponse.json(responseExamples["listMyAnnouncements"]["200"], { status: 200 })),
  http.get("*/api/v1/me/notification-preferences", () => HttpResponse.json(responseExamples["getMyNotificationPreferences"]["200"], { status: 200 })),
  http.put("*/api/v1/me/notification-preferences", () => HttpResponse.json(responseExamples["updateMyNotificationPreferences"]["200"], { status: 200 })),
  http.get("*/api/v1/me/notifications", () => HttpResponse.json(responseExamples["listMyNotifications"]["200"], { status: 200 })),
  http.get("*/api/v1/me/tasks", () => HttpResponse.json(responseExamples["listMyTasks"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/accounts", () => HttpResponse.json(responseExamples["listPlatformAccounts"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/admins", () => HttpResponse.json(responseExamples["listPlatformAdmins"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/announcements", () => HttpResponse.json(responseExamples["listPlatformAnnouncements"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/announcements", () => HttpResponse.json(responseExamples["createPlatformAnnouncementDraft"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/approvals", () => HttpResponse.json(responseExamples["listPlatformApprovals"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/approvals", () => HttpResponse.json(responseExamples["createPlatformApproval"]["201"], { status: 201 })),
  http.get("*/api/v1/platform/audit-actions", () => HttpResponse.json(responseExamples["listPlatformAuditActions"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/audit-logs", () => HttpResponse.json(responseExamples["listPlatformAuditLogs"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["listPlans"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/plans", () => HttpResponse.json(responseExamples["createPlan"]["201"], { status: 201 })),
  http.get("*/api/v1/platform/settings", () => HttpResponse.json(responseExamples["getPlatformSettings"]["200"], { status: 200 })),
  http.put("*/api/v1/platform/settings", () => HttpResponse.json(responseExamples["updatePlatformSettings"]["200"], { status: 200 })),
  http.get("*/api/v1/platform/support-access", () => HttpResponse.json(responseExamples["listMySupportAccessGrants"]["200"], { status: 200 })),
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
  http.post("*/api/v1/session/support", () => HttpResponse.json(responseExamples["enterSupportSession"]["200"], { status: 200 })),
  http.post("*/api/v1/session/tenant", () => HttpResponse.json(responseExamples["enterTenant"]["200"], { status: 200 })),
  http.get("*/api/v1/session/tenants", () => HttpResponse.json(responseExamples["listMyTenants"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/announcements", () => HttpResponse.json(responseExamples["listAnnouncements"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/announcements", () => HttpResponse.json(responseExamples["createAnnouncementDraft"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/approvals", () => HttpResponse.json(responseExamples["listTenantApprovals"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/approvals", () => HttpResponse.json(responseExamples["createTenantApproval"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/audit-actions", () => HttpResponse.json(responseExamples["listTenantAuditActions"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/audit-events", () => HttpResponse.json(responseExamples["listTenantAuditEvents"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/data-sources", () => HttpResponse.json(responseExamples["listDataSources"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/data-sources", () => HttpResponse.json(responseExamples["createDataSource"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/files", () => HttpResponse.json(responseExamples["listTenantFiles"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/groups", () => HttpResponse.json(responseExamples["listUserGroups"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/groups", () => HttpResponse.json(responseExamples["createUserGroup"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/roles", () => HttpResponse.json(responseExamples["listRoles"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/roles", () => HttpResponse.json(responseExamples["createRole"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/service-accounts", () => HttpResponse.json(responseExamples["listServiceAccounts"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/service-accounts", () => HttpResponse.json(responseExamples["createServiceAccount"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/settings", () => HttpResponse.json(responseExamples["getTenantSettings"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/settings", () => HttpResponse.json(responseExamples["updateTenantSettings"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/support-access", () => HttpResponse.json(responseExamples["listSupportAccessGrants"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/support-access", () => HttpResponse.json(responseExamples["createSupportAccessGrant"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/tasks", () => HttpResponse.json(responseExamples["listTenantTasks"]["200"], { status: 200 })),
  http.get("*/api/v1/health", () => HttpResponse.json(responseExamples["getHealth"]["200"], { status: 200 })),
]
