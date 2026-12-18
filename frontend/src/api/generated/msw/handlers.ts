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
  "appendAnalysisDatasetBatch": {
    "200": {
      "dataset_id": "00000000-0000-0000-0000-000000000001",
      "version": 2,
      "input_version": 2,
      "batch_id": "00000000-0000-0000-0000-000000000003",
      "batch_no": 2,
      "row_count": 2,
      "total_rows": 5
    }
  },
  "appendFindingToAnalysisReport": {
    "200": {
      "report_id": "00000000-0000-0000-0000-00000000003d",
      "report_title": "华东月度渠道分析报告",
      "report_version": 2,
      "block_id": "finding_a1b2c3d4e5",
      "created_new": false
    }
  },
  "applyAnalysisAutonomousDraft": {
    "200": {
      "task_id": "00000000-0000-0000-0000-00000000004d",
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "draft_revision": "00000000-0000-0000-0000-00000000004e",
      "applied_to_draft": true,
      "working_plan_json": {
        "schema_version": 2,
        "nodes": [],
        "edges": []
      },
      "task": {
        "id": "00000000-0000-0000-0000-00000000004d",
        "canvas_id": "00000000-0000-0000-0000-000000000047",
        "project_id": "00000000-0000-0000-0000-000000000049",
        "goal": "排查近三月各品牌销售额异常波动",
        "mode": "autonomous",
        "status": "running",
        "max_steps": 6,
        "used_steps": 1,
        "remaining_steps": 5,
        "token_budget": 20000,
        "used_tokens": 680,
        "remaining_tokens": 19320,
        "actual_cost_cny": null,
        "estimated_cost_micro_usd": 2040,
        "tokens_is_estimated": true,
        "nodes_executed": false,
        "model_access_level_ceiling": "summary",
        "working_plan_json": {
          "schema_version": 2,
          "nodes": [],
          "edges": []
        },
        "base_canvas_version": 1,
        "branch_anchor_node_id": null,
        "branch_anchor_port": null,
        "source_task_id": null,
        "findings": [],
        "applied_to_draft": false,
        "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
        "version": 2,
        "steps": [
          {
            "id": "00000000-0000-0000-0000-00000000004f",
            "task_id": "00000000-0000-0000-0000-00000000004d",
            "step_no": 1,
            "action_kind": "add_summary",
            "status": "completed",
            "summary": "已在工作副本配置汇总节点 auto_agg_s1（按品牌汇总销售额）",
            "plan_before_json": {
              "schema_version": 2,
              "nodes": [],
              "edges": []
            },
            "plan_after_json": {
              "schema_version": 2,
              "nodes": [],
              "edges": []
            },
            "evidence_json": {
              "action_kind": "add_summary",
              "decision_source": "model",
              "model_id": "00000000-0000-0000-0000-000000000050",
              "model_name": "deepseek-chat",
              "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
              "ai_run_id": "00000000-0000-0000-0000-000000000051",
              "nodes_executed": false,
              "tokens_accounting_mode": "estimated"
            },
            "tokens_used": 680,
            "input_tokens": 0,
            "output_tokens": 0,
            "actual_cost_cny": null,
            "tokens_is_estimated": true,
            "nodes_executed": false,
            "execution_status": null,
            "execution_run_id": null,
            "execution_summary": null,
            "decision_source": "model",
            "model_id": "00000000-0000-0000-0000-000000000050",
            "model_name": "deepseek-chat",
            "effective_model_access_level": null,
            "data_scope_kind": null,
            "sample_limitation": null,
            "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
            "ai_run_id": "00000000-0000-0000-0000-000000000051",
            "created_at": "2026-12-16T09:00:00Z"
          }
        ],
        "created_at": "2026-12-16T09:00:00Z",
        "updated_at": "2026-12-16T09:00:00Z",
        "finished_at": null
      }
    }
  },
  "applyCanvasThreeWayMerge": {
    "200": {
      "canvas_id": "00000000-0000-0000-0000-00000000000a",
      "base_version": 1,
      "previous_server_version": 2,
      "merged_version": 3,
      "resolved_conflict_count": 0,
      "python_confirmations_cleared": false,
      "merged_name": "华东价格分析",
      "merged_definition": {
        "schema_version": 2,
        "nodes": [],
        "edges": []
      },
      "merged_parameters": []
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
  "cancelAnalysisPlan": {
    "200": {
      "plan_id": "00000000-0000-4000-8000-000000000604",
      "state": "cancelled"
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
    }
  },
  "cancelAnalysisRun": {
    "200": {
      "run_id": "00000000-0000-0000-0000-000000000001",
      "state": "queued",
      "nodes": [],
      "error_code": null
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
  "cleanupExpiredAnalysisCache": {
    "200": {
      "purged_count": 2,
      "released_file_count": 2
    }
  },
  "completeMultipartUpload": {
    "200": {
      "session_id": "00000000-0000-4000-8000-000000000702",
      "file_id": "00000000-0000-4000-8000-000000000701",
      "category": "staged_upload",
      "status": "staged",
      "original_name": "2026年度经营计划.pdf",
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
  "createAnalysisConversation": {
    "201": {
      "conversation_id": "00000000-0000-4000-8000-000000000603",
      "created_at": "2026-12-06T08:00:00Z"
    }
  },
  "createAnalysisDashboard": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000033",
      "version": 1
    }
  },
  "createAnalysisDeliverableReview": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000001e",
      "project_id": null,
      "target_kind": "canvas",
      "target_id": "00000000-0000-0000-0000-00000000000a",
      "target_version": 2,
      "title": "华东价格分析",
      "summary": "请复核门店均价口径",
      "status": "pending",
      "requester_employee_id": "00000000-0000-0000-0000-000000000014",
      "requester_name": "张明",
      "reviewer_employee_id": "00000000-0000-0000-0000-000000000015",
      "reviewer_name": "李敏",
      "decision_note": null,
      "decided_by_employee_id": null,
      "decided_by_name": null,
      "decided_at": null,
      "version": 1,
      "can_decide": true,
      "can_cancel": false,
      "created_at": "2026-12-16T10:00:00Z",
      "updated_at": "2026-12-16T10:00:00Z"
    }
  },
  "createAnalysisDerivedDataset": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000029",
      "version": 1,
      "snapshot_id": "00000000-0000-0000-0000-00000000002a",
      "snapshot_version": 1,
      "source_canvas_id": "00000000-0000-0000-0000-000000000001",
      "source_canvas_version": 2,
      "source_node_id": "summary_1",
      "source_port": "output",
      "row_count": 128,
      "source_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "columns": {
        "channel": "dimension",
        "revenue": "measure"
      },
      "refresh_mode": "manual"
    }
  },
  "createAnalysisExport": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000001",
      "canvas_id": "00000000-0000-4000-8000-000000000002",
      "project_id": null,
      "canvas_version": 1,
      "node_id": "agg",
      "port": "output",
      "export_format": "xlsx",
      "file_name": "市场价格分析_agg.xlsx",
      "file_size_bytes": 4096,
      "owner_account_id": "00000000-0000-4000-8000-000000000003",
      "owner_employee_id": "00000000-0000-4000-8000-000000000004",
      "run_id": "00000000-0000-4000-8000-000000000005",
      "row_count": 3,
      "result_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "evidence": {
        "canvas_id": "00000000-0000-4000-8000-000000000002",
        "canvas_name": "市场价格分析",
        "canvas_version": 1,
        "project_id": null,
        "node_id": "agg",
        "port": "output",
        "node_type": "aggregate",
        "is_recipe": false,
        "run_id": "00000000-0000-4000-8000-000000000005",
        "export_format": "xlsx",
        "row_count": 3,
        "result_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "order_sensitive": false,
        "plan_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        "parameters": {},
        "auth_policy_revision": 1,
        "platform_config_version": 1,
        "tenant_config_version": 1,
        "min_group_size": 5,
        "columns": {
          "city": "String",
          "avg_price": "Float64"
        },
        "dimensions": [
          "city"
        ],
        "measures": [
          "avg_price"
        ],
        "suppressed": false,
        "sources": []
      },
      "can_download": true,
      "created_at": "2026-12-15T00:00:00Z"
    }
  },
  "createAnalysisFileDataset": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000001",
      "version": 1,
      "input_version": 1,
      "batch_id": "00000000-0000-0000-0000-000000000002",
      "batch_no": 1,
      "row_count": 3,
      "total_rows": 3
    }
  },
  "createAnalysisNodeComment": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000001",
      "canvas_id": "00000000-0000-4000-8000-000000000002",
      "node_id": "root",
      "author_employee_id": "00000000-0000-4000-8000-000000000003",
      "author_name": "张三",
      "body": "请核对华东一城去重口径",
      "resolved": false,
      "resolved_at": null,
      "resolved_by_employee_id": null,
      "resolved_by_name": null,
      "can_resolve": true,
      "can_delete": true,
      "created_at": "2026-12-15T00:00:00Z",
      "updated_at": "2026-12-15T00:00:00Z"
    }
  },
  "createAnalysisProject": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000001",
      "version": 1
    }
  },
  "createAnalysisReport": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000003d",
      "version": 1
    }
  },
  "createAnalysisReportFromTemplate": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000003d",
      "version": 1
    }
  },
  "createAnalysisReportTemplate": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000040",
      "version": 1
    }
  },
  "createAnalysisRuleSet": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000015",
      "version": 1,
      "latest_version": 1,
      "rules_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
  },
  "createAnalysisSchedule": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000048",
      "project_id": "00000000-0000-0000-0000-000000000049",
      "name": "每日销售画布自动刷新",
      "description": "每天早 9 点自动运行销售指标画布",
      "target_kind": "canvas_run",
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "derived_dataset_id": null,
      "report_id": null,
      "report_template_id": null,
      "trigger_kind": "cron",
      "cron_expr": "0 9 * * *",
      "timezone": "Asia/Shanghai",
      "status": "active",
      "parameters": {},
      "delivery_config": {},
      "owner_account_id": "00000000-0000-0000-0000-00000000004a",
      "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
      "next_run_at": "2026-12-16T09:00:00Z",
      "last_run_at": null,
      "last_run_status": null,
      "version": 1,
      "can_edit": true,
      "created_at": "2026-12-16T09:00:00Z",
      "updated_at": "2026-12-16T09:00:00Z"
    }
  },
  "createAnalysisShareLink": {
    "200": {
      "item": {
        "id": "00000000-0000-0000-0000-000000000028",
        "project_id": null,
        "target_kind": "report_snapshot",
        "target_id": "00000000-0000-0000-0000-000000000032",
        "target_version": 1,
        "title": "Q4 市场价格静态月报",
        "token_prefix": "shr_a1b2",
        "allow_embed": false,
        "frame_ancestors": [],
        "max_views": 100,
        "view_count": 1,
        "expires_at": "2026-12-23T10:00:00Z",
        "revoked_at": null,
        "revoke_reason": null,
        "is_active": true,
        "status": "active",
        "creator_employee_id": "00000000-0000-0000-0000-000000000014",
        "last_accessed_at": "2026-12-16T10:00:00Z",
        "created_at": "2026-12-16T10:00:00Z",
        "updated_at": "2026-12-16T10:00:00Z"
      },
      "share_token": "shr_sample_only_shown_once",
      "public_path": "/share/demo/shr_sample_only_shown_once",
      "api_path": "/api/v1/public/analysis-shares/demo/shr_sample_only_shown_once"
    }
  },
  "createAnalysisSubflow": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000001f",
      "version": 1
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
  "createDataSource": {
    "201": {
      "id": "00000000-0000-4000-8000-000000000901",
      "code": "sales_dw",
      "name": "销售业务数仓（只读）",
      "description": "用于分析订单与回款数据",
      "db_kind": "postgresql",
      "host": "10.0.10.21",
      "port": 5432,
      "database_name": "sales_analytics",
      "schema_name": "public",
      "username": "analytics_ro",
      "password_masked": "••••••••9012",
      "password_last4": "9012",
      "ssl_mode": "prefer",
      "allowed_tables": [
        "monthly_sales_metrics",
        "employee_targets"
      ],
      "connector_config": {},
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
        "ai_requests_per_user_per_minute": 10,
        "max_analysis_projects": 50,
        "max_analysis_concurrent_runs": 6,
        "max_analysis_schedules": 20,
        "max_analysis_share_links": 20,
        "analysis_history_retention_days": 90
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
  "decideAnalysisDeliverableReview": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000001e",
      "project_id": null,
      "target_kind": "canvas",
      "target_id": "00000000-0000-0000-0000-00000000000a",
      "target_version": 2,
      "title": "华东价格分析",
      "summary": "请复核门店均价口径",
      "status": "pending",
      "requester_employee_id": "00000000-0000-0000-0000-000000000014",
      "requester_name": "张明",
      "reviewer_employee_id": "00000000-0000-0000-0000-000000000015",
      "reviewer_name": "李敏",
      "decision_note": null,
      "decided_by_employee_id": null,
      "decided_by_name": null,
      "decided_at": null,
      "version": 1,
      "can_decide": true,
      "can_cancel": false,
      "created_at": "2026-12-16T10:00:00Z",
      "updated_at": "2026-12-16T10:00:00Z"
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
  "deleteAnalysisConversation": {
    "404": {
      "code": "NOT_FOUND",
      "message": "资源不存在",
      "detail": null
    }
  },
  "deleteAnalysisDashboard": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000033"
    }
  },
  "deleteAnalysisDataset": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000001"
    }
  },
  "deleteAnalysisDatasetBatch": {
    "200": {
      "dataset_id": "00000000-0000-0000-0000-000000000001",
      "version": 2,
      "input_version": 2,
      "batch_id": "00000000-0000-0000-0000-000000000003",
      "batch_no": 2,
      "row_count": 2,
      "total_rows": 5
    }
  },
  "deleteAnalysisNodeComment": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000001",
      "canvas_id": "00000000-0000-4000-8000-000000000002",
      "node_id": "root"
    }
  },
  "deleteAnalysisReport": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000003d"
    }
  },
  "deleteAnalysisReportTemplate": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000040"
    }
  },
  "deleteAnalysisRuleSet": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000015",
      "version": 1,
      "latest_version": 1,
      "rules_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
  },
  "deleteAnalysisSchedule": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000048"
    }
  },
  "deleteAnalysisSubflow": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000001f",
      "version": 1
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
      "nodes": [],
      "status": null
    }
  },
  "diffAnalysisRuleVersions": {
    "200": {
      "rule_set_id": "00000000-0000-0000-0000-000000000015",
      "rule_set_name": "渠道名称标准化规则",
      "from_version": 1,
      "to_version": 2,
      "rules_sha256_equal": false,
      "from_rules_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "to_rules_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "from_change_note": null,
      "to_change_note": null,
      "added": [],
      "removed": [],
      "modified": [],
      "impact_summary": "新增 1 条规则，修改 0 条规则，移除 0 条规则"
    }
  },
  "diffCanvasVersions": {
    "200": {
      "canvas_id": "00000000-0000-0000-0000-000000000001",
      "from_version": 1,
      "to_version": 2,
      "plan_sha256_equal": false,
      "from_plan_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "to_plan_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "name_changed": false,
      "from_name": "华东渠道分析画布",
      "to_name": "华东渠道分析画布",
      "is_recipe_changed": false,
      "added_nodes": [],
      "removed_nodes": [],
      "modified_nodes": [],
      "added_edges": [],
      "removed_edges": [],
      "modified_edges": [],
      "parameter_changes": [],
      "rule_version_changes": [],
      "data_versions_comparable": true,
      "dataset_version_changes": [],
      "summary": "新增 0 个节点、移除 0 个节点、变更 1 个节点，规则版本变化 1 项"
    }
  },
  "disableDataSource": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000901",
      "code": "sales_dw",
      "name": "销售业务数仓（只读）",
      "description": "用于分析订单与回款数据",
      "db_kind": "postgresql",
      "host": "10.0.10.21",
      "port": 5432,
      "database_name": "sales_analytics",
      "schema_name": "public",
      "username": "analytics_ro",
      "password_masked": "••••••••9012",
      "password_last4": "9012",
      "ssl_mode": "prefer",
      "allowed_tables": [
        "monthly_sales_metrics",
        "employee_targets"
      ],
      "connector_config": {},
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
  "discardAnalysisDraft": {
    "200": {
      "draft": null,
      "revision": null,
      "conflict": false,
      "unavailable": false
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
  "downloadAnalysisExport": {
    "200": "UEsDBBQAAAAI",
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "依赖来源数据集的访问或导出授权已撤销，无法下载该导出文件",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "导出记录不存在",
      "detail": null
    },
    "409": {
      "code": "EXPORT_STALE",
      "message": "导出依赖的数据集已变更或被删除，旧导出文件不可下载，请重新生成",
      "detail": null
    }
  },
  "downloadAnalysisReportBrandLogo": {
    "200": "iVBORw0KGgo=",
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "依赖来源数据集的访问或导出授权已撤销，无法下载该导出文件",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "静态报告快照不存在",
      "detail": null
    }
  },
  "downloadAnalysisReportImage": {
    "200": "iVBORw0KGgo=",
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "依赖来源数据集的访问或导出授权已撤销，无法下载该导出文件",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "静态报告快照不存在",
      "detail": null
    }
  },
  "downloadAnalysisReportStagedImage": {
    "200": "iVBORw0KGgo=",
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "依赖来源数据集的访问或导出授权已撤销，无法下载该导出文件",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "静态报告快照不存在",
      "detail": null
    }
  },
  "downloadAnalysisReportTemplateImage": {
    "200": "iVBORw0KGgo=",
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "依赖来源数据集的访问或导出授权已撤销，无法下载该导出文件",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "静态报告快照不存在",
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
      "description": "用于分析订单与回款数据",
      "db_kind": "postgresql",
      "host": "10.0.10.21",
      "port": 5432,
      "database_name": "sales_analytics",
      "schema_name": "public",
      "username": "analytics_ro",
      "password_masked": "••••••••9012",
      "password_last4": "9012",
      "ssl_mode": "prefer",
      "allowed_tables": [
        "monthly_sales_metrics",
        "employee_targets"
      ],
      "connector_config": {},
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
      "nodes": [],
      "status": null
    }
  },
  "explainAnalysisRuleImpact": {
    "200": {
      "rule_set_id": "00000000-0000-0000-0000-000000000015",
      "rule_set_name": "渠道名称标准化规则",
      "latest_version": 2,
      "canvases": [],
      "subflows": [],
      "derived_datasets": [],
      "reports": [],
      "total_visible_affected": 0
    }
  },
  "exportAnalysisReportSnapshot": {
    "200": "PCFET0NUWVBFIGh0bWw+",
    "401": {
      "code": "AUTH_REQUIRED",
      "message": "请先登录",
      "detail": null
    },
    "403": {
      "code": "PERMISSION_DENIED",
      "message": "依赖来源数据集的访问或导出授权已撤销，无法下载该导出文件",
      "detail": null
    },
    "404": {
      "code": "NOT_FOUND",
      "message": "静态报告快照不存在",
      "detail": null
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
  "generateAnalysisProactiveInsights": {
    "200": {
      "disabled": false,
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "findings": [],
      "task_id": null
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
  "getAnalysisAutonomousBudget": {
    "200": {
      "max_steps_limit": 6,
      "token_budget_limit": 20000,
      "proactive_insights_disabled": false,
      "project_id": null,
      "canvas_id": null,
      "total_tasks": 1,
      "running_tasks": 1,
      "paused_tasks": 0,
      "completed_tasks": 0,
      "stopped_tasks": 0,
      "budget_exhausted_tasks": 0,
      "failed_tasks": 0,
      "total_used_steps": 2,
      "total_used_tokens": 2400,
      "total_actual_tokens": 0,
      "total_legacy_estimated_tokens": 0,
      "total_actual_cost_cny": "0.000000",
      "total_estimated_cost_micro_usd": 1200,
      "personal_used_steps": 2,
      "personal_used_tokens": 2400,
      "personal_actual_tokens": 0,
      "personal_legacy_estimated_tokens": 0,
      "personal_actual_cost_cny": "0.000000",
      "personal_estimated_cost_micro_usd": 1200,
      "personal_running_tasks": 1,
      "personal_completed_tasks": 0,
      "actual_metered_tasks": 0,
      "legacy_estimated_tasks": 0,
      "tokens_is_estimated": true
    }
  },
  "getAnalysisAutonomousTask": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000004d",
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "project_id": "00000000-0000-0000-0000-000000000049",
      "goal": "排查近三月各品牌销售额异常波动",
      "mode": "autonomous",
      "status": "running",
      "max_steps": 6,
      "used_steps": 1,
      "remaining_steps": 5,
      "token_budget": 20000,
      "used_tokens": 680,
      "remaining_tokens": 19320,
      "actual_cost_cny": null,
      "estimated_cost_micro_usd": 2040,
      "tokens_is_estimated": true,
      "nodes_executed": false,
      "model_access_level_ceiling": "summary",
      "working_plan_json": {
        "schema_version": 2,
        "nodes": [],
        "edges": []
      },
      "base_canvas_version": 1,
      "branch_anchor_node_id": null,
      "branch_anchor_port": null,
      "source_task_id": null,
      "findings": [],
      "applied_to_draft": false,
      "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
      "version": 2,
      "steps": [
        {
          "id": "00000000-0000-0000-0000-00000000004f",
          "task_id": "00000000-0000-0000-0000-00000000004d",
          "step_no": 1,
          "action_kind": "add_summary",
          "status": "completed",
          "summary": "已在工作副本配置汇总节点 auto_agg_s1（按品牌汇总销售额）",
          "plan_before_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "plan_after_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "evidence_json": {
            "action_kind": "add_summary",
            "decision_source": "model",
            "model_id": "00000000-0000-0000-0000-000000000050",
            "model_name": "deepseek-chat",
            "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
            "ai_run_id": "00000000-0000-0000-0000-000000000051",
            "nodes_executed": false,
            "tokens_accounting_mode": "estimated"
          },
          "tokens_used": 680,
          "input_tokens": 0,
          "output_tokens": 0,
          "actual_cost_cny": null,
          "tokens_is_estimated": true,
          "nodes_executed": false,
          "execution_status": null,
          "execution_run_id": null,
          "execution_summary": null,
          "decision_source": "model",
          "model_id": "00000000-0000-0000-0000-000000000050",
          "model_name": "deepseek-chat",
          "effective_model_access_level": null,
          "data_scope_kind": null,
          "sample_limitation": null,
          "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
          "ai_run_id": "00000000-0000-0000-0000-000000000051",
          "created_at": "2026-12-16T09:00:00Z"
        }
      ],
      "created_at": "2026-12-16T09:00:00Z",
      "updated_at": "2026-12-16T09:00:00Z",
      "finished_at": null
    }
  },
  "getAnalysisCanvas": {
    "200": {
      "name": "部门分析",
      "definition": {
        "positions": {},
        "groups": [],
        "schema_version": 2,
        "edges": [],
        "nodes": [
          {
            "config_version": 1,
            "id": "root",
            "type": "dataset",
            "config": {
              "dataset_id": "00000000-0000-4000-8000-000000000002"
            }
          }
        ]
      },
      "is_recipe": false,
      "parameters": [],
      "python_provenance": {},
      "id": "00000000-0000-4000-8000-000000000001",
      "project_id": null,
      "version": 1,
      "updated_at": "2026-12-12T00:00:00Z",
      "confirmations": {},
      "share_count": 0,
      "can_edit": true,
      "is_owner": true,
      "can_interact": true,
      "can_run": true,
      "can_export": true,
      "can_reshare": true
    }
  },
  "getAnalysisConversation": {
    "200": {
      "conversation_id": "00000000-0000-4000-8000-000000000603",
      "title": "解释当前画布结构",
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
  "getAnalysisDashboard": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000033",
      "project_id": null,
      "name": "渠道经营全景仪表盘",
      "description": "聚合销售与预算两张分析画布的关键图表",
      "layout": {
        "columns": 12,
        "widgets": []
      },
      "global_filters": [],
      "canvas_ids": [
        "00000000-0000-0000-0000-000000000001"
      ],
      "version": 1,
      "owner_employee_id": "00000000-0000-0000-0000-000000000003",
      "can_edit": true,
      "can_interact": true,
      "can_run": true,
      "can_export": true,
      "can_reshare": false,
      "created_at": "2026-12-28T09:00:00Z",
      "updated_at": "2026-12-28T09:00:00Z"
    }
  },
  "getAnalysisDatasetLineage": {
    "200": {
      "dataset_id": "00000000-0000-0000-0000-000000000029",
      "dataset_name": "华东月度渠道汇总派生集",
      "dataset_kind": "derived",
      "dataset_version": 1,
      "project_id": null,
      "is_derived": true,
      "input_version": null,
      "snapshot_version": 1,
      "source_canvas_id": "00000000-0000-0000-0000-000000000001",
      "source_canvas_name": "华东渠道分析画布",
      "source_canvas_version": 2,
      "source_node_id": "summary_1",
      "source_port": "output",
      "plan_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "rule_versions": {},
      "upstream_sources": [],
      "downstream_canvases": [],
      "downstream_derived_datasets": [],
      "downstream_dashboards": [],
      "downstream_reports": [],
      "total_downstream_affected": 0
    }
  },
  "getAnalysisDraft": {
    "200": {
      "draft": null,
      "revision": null,
      "conflict": false,
      "unavailable": false
    }
  },
  "getAnalysisProactiveInsights": {
    "200": {
      "disabled": false,
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "findings": [],
      "task_id": null
    }
  },
  "getAnalysisProject": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000001",
      "name": "市场价格分析",
      "description": null,
      "status": "active",
      "monthly_budget_cny": null,
      "current_month_used_cost_cny": "0",
      "version": 1,
      "my_role": "owner",
      "can_edit": true,
      "can_manage_members": true,
      "members": [],
      "created_at": "2026-12-15T00:00:00Z",
      "updated_at": "2026-12-15T00:00:00Z"
    }
  },
  "getAnalysisQuotas": {
    "200": {
      "plan_code": "standard",
      "plan_name": "标准版套餐",
      "max_analysis_projects": 50,
      "max_analysis_concurrent_runs": 6,
      "effective_concurrent_runs_limit": 6,
      "max_analysis_schedules": 20,
      "max_analysis_share_links": 20,
      "analysis_history_retention_days": 90,
      "external_sharing_enabled": false,
      "external_embed_enabled": false,
      "items": [
        {
          "key": "analysis_projects",
          "label": "活跃分析项目",
          "used": 1,
          "limit": 50,
          "remaining": 49,
          "unit": "个",
          "exceeded": false
        }
      ],
      "fairness": {
        "global_max_concurrent": 16,
        "active_total": 0,
        "queued_total": 0,
        "tenant_active": 0,
        "tenant_queued": 0,
        "effective_tenant_limit": 6
      }
    }
  },
  "getAnalysisReport": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000003d",
      "project_id": null,
      "title": "华东月度渠道分析报告",
      "description": "包含实时画布图表与人工审核结论",
      "mode": "dynamic",
      "blocks": [
        {
          "block_id": "intro",
          "block_type": "text",
          "title": "执行摘要",
          "content": "本月渠道增长稳健。",
          "image_file_id": null,
          "image_alt": null,
          "image_caption": null,
          "canvas_id": null,
          "node_id": null,
          "port": "output",
          "parameters": {},
          "metric_column": null,
          "chart_config": {},
          "conclusion_category": null,
          "evidence_note": null
        }
      ],
      "canvas_ids": [],
      "latest_published_version": 0,
      "version": 1,
      "owner_employee_id": "00000000-0000-0000-0000-000000000003",
      "can_edit": true,
      "can_interact": true,
      "can_run": true,
      "can_export": true,
      "can_reshare": false,
      "created_at": "2026-12-28T09:00:00Z",
      "updated_at": "2026-12-28T09:00:00Z"
    }
  },
  "getAnalysisReportBrandSettings": {
    "200": {
      "header_title": "经营分析中心",
      "header_subtitle": "月度数据复盘报告",
      "footer_text": "内部数据报告 · 仅供授权人员查阅",
      "accent_color": "#1D4ED8",
      "header_bg_color": "#F8FAFC",
      "theme_preset": "classic",
      "logo_file_id": null,
      "version": 1,
      "can_edit": true,
      "updated_at": "2026-12-28T09:00:00Z"
    }
  },
  "getAnalysisReportSnapshot": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000003e",
      "report_id": "00000000-0000-0000-0000-00000000003d",
      "publish_version": 1,
      "publish_note": "月度结账封版发布",
      "title": "华东月度渠道分析报告",
      "snapshot_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "published_by_account_id": "00000000-0000-0000-0000-000000000004",
      "published_by_employee_id": "00000000-0000-0000-0000-000000000003",
      "published_at": "2026-12-28T09:00:00Z",
      "brand_style": null,
      "frozen_blocks": [],
      "evidence": {}
    }
  },
  "getAnalysisReportTemplate": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000040",
      "project_id": null,
      "name": "月度渠道复盘标准模板",
      "description": "包含执行摘要与渠道汇总图表结构的通用月报模板",
      "mode": "static",
      "blocks": [
        {
          "block_id": "intro",
          "block_type": "text",
          "title": "执行摘要",
          "content": "请补充本月关键亮点。",
          "image_file_id": null,
          "image_alt": null,
          "image_caption": null,
          "canvas_id": null,
          "node_id": null,
          "port": "output",
          "parameters": {},
          "metric_column": null,
          "chart_config": {},
          "conclusion_category": null,
          "evidence_note": null
        }
      ],
      "brand_style": null,
      "version": 1,
      "owner_employee_id": "00000000-0000-0000-0000-000000000003",
      "can_edit": true,
      "created_at": "2026-12-28T09:00:00Z",
      "updated_at": "2026-12-28T09:00:00Z"
    }
  },
  "getAnalysisRuleSet": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000015",
      "project_id": null,
      "name": "渠道名称标准化规则",
      "description": "统一各外部渠道表中的渠道别称",
      "rule_kind": "value_mapping",
      "latest_version": 1,
      "version": 1,
      "owner_employee_id": "00000000-0000-0000-0000-000000000003",
      "can_edit": true,
      "latest_rules_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "latest_rules": [
        {
          "rule_id": "brand_tmall",
          "kind": "value_mapping",
          "source": "TMall",
          "sources": null,
          "target": "天猫",
          "pattern": null,
          "replacement": null,
          "operation": null,
          "case_sensitive": false,
          "priority": 10,
          "note": "统一渠道名称大小写"
        }
      ],
      "versions": [],
      "created_at": "2026-12-28T09:00:00Z",
      "updated_at": "2026-12-28T09:00:00Z"
    }
  },
  "getAnalysisRun": {
    "200": {
      "run_id": "00000000-0000-0000-0000-000000000001",
      "state": "queued",
      "nodes": [],
      "error_code": null
    }
  },
  "getAnalysisSchedule": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000048",
      "project_id": "00000000-0000-0000-0000-000000000049",
      "name": "每日销售画布自动刷新",
      "description": "每天早 9 点自动运行销售指标画布",
      "target_kind": "canvas_run",
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "derived_dataset_id": null,
      "report_id": null,
      "report_template_id": null,
      "trigger_kind": "cron",
      "cron_expr": "0 9 * * *",
      "timezone": "Asia/Shanghai",
      "status": "active",
      "parameters": {},
      "delivery_config": {},
      "owner_account_id": "00000000-0000-0000-0000-00000000004a",
      "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
      "next_run_at": "2026-12-16T09:00:00Z",
      "last_run_at": null,
      "last_run_status": null,
      "version": 1,
      "can_edit": true,
      "created_at": "2026-12-16T09:00:00Z",
      "updated_at": "2026-12-16T09:00:00Z"
    }
  },
  "getAnalysisScheduleRunDraft": {
    "200": {
      "schedule_id": "00000000-0000-0000-0000-000000000048",
      "run_id": "00000000-0000-0000-0000-00000000004a",
      "status": "pending_review",
      "draft_report_snapshot": {
        "schema_version": 1,
        "report_id": "00000000-0000-0000-0000-00000000004c",
        "report_version": 1,
        "title": "每周经营报告草稿",
        "frozen_blocks": [],
        "block_summaries": [],
        "source_versions": []
      }
    }
  },
  "getAnalysisSubflow": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000001f",
      "project_id": null,
      "name": "通用清洗与渠道标准化子流程",
      "description": "去空值并套用渠道名称标准化规则",
      "version": 1,
      "input_ports": [
        {
          "name": "in_main",
          "label": "主输入",
          "node_id": "clean_1",
          "port": "main",
          "required": true
        }
      ],
      "output_ports": [
        {
          "name": "out_main",
          "label": "主输出",
          "node_id": "clean_1",
          "port": "main",
          "required": true
        }
      ],
      "parameters": [],
      "definition": {
        "schema_version": 2,
        "nodes": [
          {
            "id": "clean_1",
            "type": "clean",
            "config_version": 1,
            "label": "基础清洗",
            "config": {
              "operations": []
            }
          }
        ],
        "edges": [],
        "positions": {}
      },
      "rule_versions": {},
      "owner_employee_id": "00000000-0000-0000-0000-000000000003",
      "can_edit": true,
      "created_at": "2026-12-28T09:00:00Z",
      "updated_at": "2026-12-28T09:00:00Z"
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
  "getCanvasPresence": {
    "200": {
      "canvas_id": "00000000-0000-0000-0000-00000000000a",
      "server_version": 2,
      "ttl_seconds": 90,
      "items": [
        {
          "employee_id": "00000000-0000-0000-0000-000000000014",
          "display_name": "张明",
          "is_self": true,
          "focused_node_id": "n1",
          "locked_node_id": "n1",
          "lock_acquired_at": "2026-12-16T10:00:00Z",
          "base_version": 2,
          "last_seen_at": "2026-12-16T10:00:00Z",
          "expires_at": "2026-12-16T10:00:00Z"
        }
      ]
    }
  },
  "getCurrentSession": {
    "200": {
      "session_type": "pending_tenant",
      "session_version": 1,
      "password_change_required": true,
      "can_enter_platform": true,
      "is_tenant_admin": false,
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
      "description": "用于分析订单与回款数据",
      "db_kind": "postgresql",
      "host": "10.0.10.21",
      "port": 5432,
      "database_name": "sales_analytics",
      "schema_name": "public",
      "username": "analytics_ro",
      "password_masked": "••••••••9012",
      "password_last4": "9012",
      "ssl_mode": "prefer",
      "allowed_tables": [
        "monthly_sales_metrics",
        "employee_targets"
      ],
      "connector_config": {},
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
      "original_name": "2026年度经营计划.pdf",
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
        "ai_requests_per_user_per_minute": 10,
        "max_analysis_projects": 50,
        "max_analysis_concurrent_runs": 6,
        "max_analysis_schedules": 20,
        "max_analysis_share_links": 20,
        "analysis_history_retention_days": 90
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
  "getPublicAnalysisShare": {
    "200": {
      "share_link_id": "00000000-0000-0000-0000-000000000028",
      "tenant_code": "demo",
      "target_kind": "report_snapshot",
      "title": "Q4 市场价格静态月报",
      "target_version": 1,
      "allow_embed": false,
      "expires_at": "2026-12-23T10:00:00Z",
      "view_count": 1,
      "max_views": 100,
      "generated_at": "2026-12-16T10:00:00Z",
      "provenance_summary": {
        "target_version": 1
      },
      "report_content_json": {
        "type": "doc",
        "content": []
      },
      "brand_style": null,
      "inline_images": {},
      "report_blocks": [],
      "dashboard_widgets": []
    }
  },
  "getPublicAnalysisShareEmbedPolicy": {},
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
      ],
      "allowed_model_access_levels": [
        "none",
        "schema",
        "summary"
      ],
      "model_tier_grants": {
        "00000000-0000-4000-8000-000000000601": "summary"
      },
      "model_tier_grants_corrupted": false,
      "config_version": 1,
      "budget_settings": {
        "user_monthly_budget_cny": "50.00",
        "budget_warn_percent": 80,
        "version": 1,
        "updated_at": "2026-12-06T08:00:00Z"
      }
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
      ],
      "user_monthly_budget_cny": null,
      "user_monthly_used_cost_cny": "0",
      "budget_warn_percent": 80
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
  "getTenantWorkspaceOverview": {
    "200": {
      "generated_at": "2026-12-28T09:00:00Z",
      "capabilities": {
        "can_use_ai": true,
        "can_read_canvas": true,
        "can_create_canvas": true,
        "can_read_datasets": true,
        "can_create_dataset": true,
        "can_read_reports": true,
        "can_read_dashboards": true,
        "can_read_tasks": true
      },
      "summary_counts": {
        "canvas_count": 1,
        "project_count": 1,
        "dataset_count": 1,
        "report_count": 1,
        "active_task_count": 0
      },
      "recent_canvases": [],
      "projects": [],
      "recent_data_updates": [],
      "active_tasks": [],
      "recent_reports": []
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
  "heartbeatCanvasPresence": {
    "200": {
      "canvas_id": "00000000-0000-0000-0000-00000000000a",
      "server_version": 2,
      "ttl_seconds": 90,
      "items": [
        {
          "employee_id": "00000000-0000-0000-0000-000000000014",
          "display_name": "张明",
          "is_self": true,
          "focused_node_id": "n1",
          "locked_node_id": "n1",
          "lock_acquired_at": "2026-12-16T10:00:00Z",
          "base_version": 2,
          "last_seen_at": "2026-12-16T10:00:00Z",
          "expires_at": "2026-12-16T10:00:00Z"
        }
      ]
    }
  },
  "initMultipartUpload": {
    "201": {
      "session_id": "00000000-0000-4000-8000-000000000702",
      "category": "staged_upload",
      "original_name": "2026年度经营计划.pdf",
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
  "inspectAnalysisExcel": {
    "200": {
      "sheets": [
        "Sheet1"
      ],
      "columns": [],
      "headers": [],
      "suggested_columns": [],
      "total_rows": 0,
      "detected_format": "xlsx",
      "header_warning": null,
      "grid": [],
      "merged_spans": [],
      "types": {},
      "rows": [],
      "count": 0,
      "ticket": null
    }
  },
  "inspectAnalysisNodeDiff": {
    "200": {
      "run_id": "00000000-0000-4000-8000-000000000009",
      "node_id": "dedup_1",
      "node_type": "deduplicate",
      "supported": true,
      "protected_blocked": false,
      "protected_reason": null,
      "available_categories": [
        "removed"
      ],
      "active_category": "removed",
      "counts": {
        "removed": 1
      },
      "columns": {
        "order_id": "string",
        "brand": "string"
      },
      "highlight_columns": [
        "order_id"
      ],
      "page": 1,
      "page_size": 20,
      "total": 1,
      "snapshot_token": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
      "rows": [
        {
          "row_index": 2,
          "category": "removed",
          "reason": "重复键 order_id 已被去重剔除",
          "values": {
            "order_id": "ORD-001",
            "brand": "华为"
          },
          "changes": []
        }
      ]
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
  "issueCanvasCollabWsTicket": {
    "200": {
      "ticket": "00000000000040008000000000000001.example_ephemeral_ws_ticket_token_32bytes",
      "protocol": "zghmvp-crdt.v1",
      "ws_path": "/api/v1/tenant/analysis/canvases/00000000-0000-4000-8000-000000000001/collab/ws",
      "expires_at": "2026-12-23T10:00:00Z",
      "base_version": 1,
      "server_epoch": 1,
      "can_edit": true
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
  "listAnalysisAutonomousTasks": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-0000-0000-00000000004d",
          "canvas_id": "00000000-0000-0000-0000-000000000047",
          "project_id": "00000000-0000-0000-0000-000000000049",
          "goal": "排查近三月各品牌销售额异常波动",
          "mode": "autonomous",
          "status": "running",
          "max_steps": 6,
          "used_steps": 1,
          "remaining_steps": 5,
          "token_budget": 20000,
          "used_tokens": 680,
          "remaining_tokens": 19320,
          "actual_cost_cny": null,
          "estimated_cost_micro_usd": 2040,
          "tokens_is_estimated": true,
          "nodes_executed": false,
          "model_access_level_ceiling": "summary",
          "working_plan_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "base_canvas_version": 1,
          "branch_anchor_node_id": null,
          "branch_anchor_port": null,
          "source_task_id": null,
          "findings": [],
          "applied_to_draft": false,
          "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
          "version": 2,
          "steps": [
            {
              "id": "00000000-0000-0000-0000-00000000004f",
              "task_id": "00000000-0000-0000-0000-00000000004d",
              "step_no": 1,
              "action_kind": "add_summary",
              "status": "completed",
              "summary": "已在工作副本配置汇总节点 auto_agg_s1（按品牌汇总销售额）",
              "plan_before_json": {
                "schema_version": 2,
                "nodes": [],
                "edges": []
              },
              "plan_after_json": {
                "schema_version": 2,
                "nodes": [],
                "edges": []
              },
              "evidence_json": {
                "action_kind": "add_summary",
                "decision_source": "model",
                "model_id": "00000000-0000-0000-0000-000000000050",
                "model_name": "deepseek-chat",
                "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
                "ai_run_id": "00000000-0000-0000-0000-000000000051",
                "nodes_executed": false,
                "tokens_accounting_mode": "estimated"
              },
              "tokens_used": 680,
              "input_tokens": 0,
              "output_tokens": 0,
              "actual_cost_cny": null,
              "tokens_is_estimated": true,
              "nodes_executed": false,
              "execution_status": null,
              "execution_run_id": null,
              "execution_summary": null,
              "decision_source": "model",
              "model_id": "00000000-0000-0000-0000-000000000050",
              "model_name": "deepseek-chat",
              "effective_model_access_level": null,
              "data_scope_kind": null,
              "sample_limitation": null,
              "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
              "ai_run_id": "00000000-0000-0000-0000-000000000051",
              "created_at": "2026-12-16T09:00:00Z"
            }
          ],
          "created_at": "2026-12-16T09:00:00Z",
          "updated_at": "2026-12-16T09:00:00Z",
          "finished_at": null
        }
      ],
      "total": 1
    }
  },
  "listAnalysisCanvasCache": {
    "200": {
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "total": 0,
      "items": []
    }
  },
  "listAnalysisCanvases": {
    "200": {
      "items": []
    }
  },
  "listAnalysisCanvasRuns": {
    "200": {
      "items": []
    }
  },
  "listAnalysisConversations": {
    "200": {
      "items": [],
      "total": 0,
      "page": 1,
      "page_size": 20
    }
  },
  "listAnalysisDashboards": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-0000-0000-000000000033",
          "project_id": null,
          "name": "渠道经营全景仪表盘",
          "description": "聚合销售与预算两张分析画布的关键图表",
          "layout": {
            "columns": 12,
            "widgets": []
          },
          "global_filters": [],
          "canvas_ids": [
            "00000000-0000-0000-0000-000000000001"
          ],
          "version": 1,
          "owner_employee_id": "00000000-0000-0000-0000-000000000003",
          "can_edit": true,
          "can_interact": true,
          "can_run": true,
          "can_export": true,
          "can_reshare": false,
          "created_at": "2026-12-28T09:00:00Z",
          "updated_at": "2026-12-28T09:00:00Z"
        }
      ],
      "can_create": true
    }
  },
  "listAnalysisDatasetBatches": {
    "200": {
      "dataset_id": "00000000-0000-0000-0000-000000000001",
      "dataset_version": 1,
      "input_version": 1,
      "total_rows": 0,
      "items": []
    }
  },
  "listAnalysisDatasetPolicies": {
    "200": {
      "dataset_id": "00000000-0000-0000-0000-000000000001",
      "version": 1,
      "project_id": null,
      "scope_migration_status": "not_applicable",
      "items": []
    }
  },
  "listAnalysisDatasets": {
    "200": {
      "items": [],
      "can_manage": true
    }
  },
  "listAnalysisDeliverableReviews": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-0000-0000-00000000001e",
          "project_id": null,
          "target_kind": "canvas",
          "target_id": "00000000-0000-0000-0000-00000000000a",
          "target_version": 2,
          "title": "华东价格分析",
          "summary": "请复核门店均价口径",
          "status": "pending",
          "requester_employee_id": "00000000-0000-0000-0000-000000000014",
          "requester_name": "张明",
          "reviewer_employee_id": "00000000-0000-0000-0000-000000000015",
          "reviewer_name": "李敏",
          "decision_note": null,
          "decided_by_employee_id": null,
          "decided_by_name": null,
          "decided_at": null,
          "version": 1,
          "can_decide": true,
          "can_cancel": false,
          "created_at": "2026-12-16T10:00:00Z",
          "updated_at": "2026-12-16T10:00:00Z"
        }
      ]
    }
  },
  "listAnalysisExports": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000001",
          "canvas_id": "00000000-0000-4000-8000-000000000002",
          "project_id": null,
          "canvas_version": 1,
          "node_id": "agg",
          "port": "output",
          "export_format": "xlsx",
          "file_name": "市场价格分析_agg.xlsx",
          "file_size_bytes": 4096,
          "owner_account_id": "00000000-0000-4000-8000-000000000003",
          "owner_employee_id": "00000000-0000-4000-8000-000000000004",
          "run_id": "00000000-0000-4000-8000-000000000005",
          "row_count": 3,
          "result_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
          "evidence": {
            "canvas_id": "00000000-0000-4000-8000-000000000002",
            "canvas_name": "市场价格分析",
            "canvas_version": 1,
            "project_id": null,
            "node_id": "agg",
            "port": "output",
            "node_type": "aggregate",
            "is_recipe": false,
            "run_id": "00000000-0000-4000-8000-000000000005",
            "export_format": "xlsx",
            "row_count": 3,
            "result_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "order_sensitive": false,
            "plan_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "parameters": {},
            "auth_policy_revision": 1,
            "platform_config_version": 1,
            "tenant_config_version": 1,
            "min_group_size": 5,
            "columns": {
              "city": "String",
              "avg_price": "Float64"
            },
            "dimensions": [
              "city"
            ],
            "measures": [
              "avg_price"
            ],
            "suppressed": false,
            "sources": []
          },
          "can_download": true,
          "created_at": "2026-12-15T00:00:00Z"
        }
      ],
      "has_more": false,
      "truncated": false
    }
  },
  "listAnalysisInternalShares": {
    "200": {
      "asset_type": "dashboard",
      "asset_id": "00000000-0000-4000-8000-000000000401",
      "asset_name": "华东渠道经营全景仪表盘",
      "asset_version": 2,
      "my_capabilities": {
        "can_view": true,
        "can_interact": true,
        "can_run": true,
        "can_edit": true,
        "can_export": true,
        "can_reshare": true,
        "is_owner": true,
        "via_manage_permission": false,
        "can_manage_all_entries": true
      },
      "items": []
    }
  },
  "listAnalysisModelAccessRecords": {
    "200": {
      "items": [
        {
          "id": 1,
          "run_id": "00000000-0000-0000-0000-00000000012d",
          "scene": "analysis_chat",
          "access_scope": "autonomous_explore",
          "canvas_id": "00000000-0000-0000-0000-00000000000a",
          "task_id": "00000000-0000-0000-0000-0000000000c9",
          "conversation_id": null,
          "employee_id": "00000000-0000-0000-0000-000000000014",
          "attempt": "primary",
          "request_no": 1,
          "provider_code": "deepseek",
          "model_id": "00000000-0000-0000-0000-000000000191",
          "model_name": "deepseek-chat",
          "key_source": "platform",
          "effective_model_access_level": "summary",
          "source_ids": [
            "dataset:00000000-0000-0000-0000-0000000001f5"
          ],
          "payload_bytes": 1240,
          "catalog_count": 1,
          "group_count": 4,
          "sample_row_count": 0,
          "input_tokens": 320,
          "output_tokens": 180,
          "cost_cny": "0.002080",
          "latency_ms": 420,
          "dispatched_to_provider": true,
          "outcome": "ok",
          "recheck_result": "passed",
          "denied_reason": null,
          "created_at": "2026-12-16T10:00:00Z"
        }
      ],
      "total": 1,
      "page": 1,
      "page_size": 20,
      "can_audit_tenant": false,
      "has_more": false,
      "total_is_estimated": false,
      "next_cursor_created_at": null,
      "next_cursor_id": null
    }
  },
  "listAnalysisNodeComments": {
    "200": {
      "canvas_id": "00000000-0000-4000-8000-000000000002",
      "items": [],
      "counts_by_node": {},
      "unresolved_counts_by_node": {},
      "can_comment": true
    }
  },
  "listAnalysisNodeTypes": {
    "200": {
      "items": [
        {
          "label": "读取数据集",
          "category": "数据来源",
          "description": "选择已获授权的数据集",
          "icon": "database",
          "privacy": "source",
          "transform": "identity",
          "inputs": [],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "dataset",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "dataset_id": {
                "format": "uuid",
                "title": "数据集",
                "type": "string",
                "x-widget": "dataset"
              }
            },
            "required": [
              "dataset_id"
            ],
            "title": "DatasetConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "Excel 输入",
          "category": "数据来源",
          "description": "直接选择本地 .xlsx / .csv / .tsv 文件，自动识别中英文字段名与多行表头",
          "icon": "database",
          "privacy": "source",
          "transform": "identity",
          "inputs": [],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "excel",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "columns": {
                "maxProperties": 64,
                "minProperties": 1,
                "patternProperties": {
                  "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$": {
                    "enum": [
                      "dimension",
                      "measure"
                    ],
                    "type": "string"
                  }
                },
                "title": "表格列结构",
                "type": "object",
                "x-widget": "excel_columns"
              }
            },
            "required": [
              "columns"
            ],
            "title": "ExcelConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "筛选",
          "category": "整理数据",
          "description": "按条件或配方参数保留行",
          "icon": "funnel",
          "privacy": "row_filter",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "filter",
          "config_schema": {
            "$defs": {
              "Scalar": {
                "anyOf": [
                  {
                    "type": "string"
                  },
                  {
                    "type": "number"
                  },
                  {
                    "type": "integer"
                  },
                  {
                    "type": "boolean"
                  }
                ]
              }
            },
            "additionalProperties": false,
            "properties": {
              "column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "筛选列",
                "type": "string",
                "x-port": "main",
                "x-role": "columns",
                "x-widget": "column"
              },
              "op": {
                "default": "eq",
                "enum": [
                  "eq",
                  "ne",
                  "gt",
                  "ge",
                  "lt",
                  "le",
                  "in",
                  "not_in"
                ],
                "title": "比较方式",
                "type": "string",
                "x-labels": {
                  "eq": "等于",
                  "ge": "大于等于",
                  "gt": "大于",
                  "in": "属于（多选）",
                  "le": "小于等于",
                  "lt": "小于",
                  "ne": "不等于",
                  "not_in": "不属于（多选）"
                }
              },
              "parameter": {
                "anyOf": [
                  {
                    "pattern": "^[a-z][a-z0-9_]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "参数名",
                "x-column": "column",
                "x-initial": "condition",
                "x-literal": "value",
                "x-port": "main",
                "x-visible-if": {
                  "op": [
                    "eq",
                    "ne",
                    "gt",
                    "ge",
                    "lt",
                    "le"
                  ]
                },
                "x-widget": "param"
              },
              "value": {
                "anyOf": [
                  {
                    "$ref": "#/$defs/Scalar"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "筛选值",
                "x-visible-if": {
                  "op": [
                    "eq",
                    "ne",
                    "gt",
                    "ge",
                    "lt",
                    "le"
                  ],
                  "parameter": {
                    "empty": true
                  }
                },
                "x-widget": "number"
              },
              "values": {
                "anyOf": [
                  {
                    "items": {
                      "$ref": "#/$defs/Scalar"
                    },
                    "maxItems": 200,
                    "minItems": 1,
                    "type": "array"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "description": "当比较方式为「属于（多选）」或「不属于（多选）」时填写，支持图表框选一键创建分支。",
                "title": "多选筛选值列表",
                "x-visible-if": {
                  "op": [
                    "in",
                    "not_in"
                  ]
                }
              }
            },
            "required": [
              "column"
            ],
            "title": "ConditionConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "条件分流",
          "category": "整理数据",
          "description": "将行分到匹配与未匹配两个端口，空值归入未匹配",
          "icon": "split",
          "privacy": "row_filter",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "matched",
              "label": "匹配",
              "kind": "table",
              "required": false,
              "multiple": true
            },
            {
              "name": "unmatched",
              "label": "未匹配",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "split",
          "config_schema": {
            "$defs": {
              "Scalar": {
                "anyOf": [
                  {
                    "type": "string"
                  },
                  {
                    "type": "number"
                  },
                  {
                    "type": "integer"
                  },
                  {
                    "type": "boolean"
                  }
                ]
              }
            },
            "additionalProperties": false,
            "properties": {
              "column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "筛选列",
                "type": "string",
                "x-port": "main",
                "x-role": "columns",
                "x-widget": "column"
              },
              "op": {
                "default": "eq",
                "enum": [
                  "eq",
                  "ne",
                  "gt",
                  "ge",
                  "lt",
                  "le",
                  "in",
                  "not_in"
                ],
                "title": "比较方式",
                "type": "string",
                "x-labels": {
                  "eq": "等于",
                  "ge": "大于等于",
                  "gt": "大于",
                  "in": "属于（多选）",
                  "le": "小于等于",
                  "lt": "小于",
                  "ne": "不等于",
                  "not_in": "不属于（多选）"
                }
              },
              "parameter": {
                "anyOf": [
                  {
                    "pattern": "^[a-z][a-z0-9_]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "参数名",
                "x-column": "column",
                "x-initial": "condition",
                "x-literal": "value",
                "x-port": "main",
                "x-visible-if": {
                  "op": [
                    "eq",
                    "ne",
                    "gt",
                    "ge",
                    "lt",
                    "le"
                  ]
                },
                "x-widget": "param"
              },
              "value": {
                "anyOf": [
                  {
                    "$ref": "#/$defs/Scalar"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "筛选值",
                "x-visible-if": {
                  "op": [
                    "eq",
                    "ne",
                    "gt",
                    "ge",
                    "lt",
                    "le"
                  ],
                  "parameter": {
                    "empty": true
                  }
                },
                "x-widget": "number"
              },
              "values": {
                "anyOf": [
                  {
                    "items": {
                      "$ref": "#/$defs/Scalar"
                    },
                    "maxItems": 200,
                    "minItems": 1,
                    "type": "array"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "description": "当比较方式为「属于（多选）」或「不属于（多选）」时填写，支持图表框选一键创建分支。",
                "title": "多选筛选值列表",
                "x-visible-if": {
                  "op": [
                    "in",
                    "not_in"
                  ]
                }
              }
            },
            "required": [
              "column"
            ],
            "title": "ConditionConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "关联",
          "category": "组合数据",
          "description": "支持单键/多字段复合键精确关联、文本相似度模糊关联与时间区间（As-Of）关联；严守行数防爆并排除空间关联",
          "icon": "join",
          "privacy": "combine",
          "transform": "join",
          "inputs": [
            {
              "name": "left",
              "label": "左表",
              "kind": "table",
              "required": true,
              "multiple": false
            },
            {
              "name": "right",
              "label": "右表",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "join",
          "config_schema": {
            "$defs": {
              "JoinKeyPair": {
                "additionalProperties": false,
                "description": "附加复合关联键对（与主键组合实现多字段复合关联、模糊分块或 As-Of 分组）。",
                "properties": {
                  "left_key": {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "title": "左表匹配列",
                    "type": "string",
                    "x-port": "left",
                    "x-role": "columns",
                    "x-widget": "column"
                  },
                  "right_key": {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "title": "右表匹配列",
                    "type": "string",
                    "x-port": "right",
                    "x-role": "columns",
                    "x-widget": "column"
                  }
                },
                "required": [
                  "left_key",
                  "right_key"
                ],
                "title": "JoinKeyPair",
                "type": "object"
              }
            },
            "additionalProperties": false,
            "properties": {
              "left_key": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "左表匹配列",
                "type": "string",
                "x-port": "left",
                "x-role": "columns",
                "x-widget": "column"
              },
              "right_key": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "右表唯一键",
                "type": "string",
                "x-port": "right",
                "x-role": "columns",
                "x-widget": "column"
              },
              "how": {
                "default": "inner",
                "enum": [
                  "inner",
                  "left",
                  "right",
                  "full"
                ],
                "title": "关联方式",
                "type": "string",
                "x-labels": {
                  "full": "全连接",
                  "inner": "内连接",
                  "left": "左连接",
                  "right": "右连接"
                }
              },
              "match_mode": {
                "default": "exact",
                "description": "支持精确等值（单键/多字段复合键）、文本相似度模糊关联与时间区间（As-Of）关联；依 Q32 排除空间/地理关联。",
                "enum": [
                  "exact",
                  "fuzzy",
                  "asof"
                ],
                "title": "匹配模式",
                "type": "string",
                "x-labels": {
                  "asof": "时间区间（As-Of）关联",
                  "exact": "精确等值关联",
                  "fuzzy": "模糊相似度关联（文本）"
                }
              },
              "extra_keys": {
                "description": "精确关联作为附加复合键；模糊关联作为精确分块键（如先按城市分块再模糊匹配店名）；时间区间关联作为精确分组键（by）。",
                "items": {
                  "$ref": "#/$defs/JoinKeyPair"
                },
                "maxItems": 7,
                "title": "附加复合键 / 分组键对（最多 7 对）",
                "type": "array",
                "x-widget": "table"
              },
              "fuzzy_algorithm": {
                "default": "jaro_winkler",
                "enum": [
                  "jaro_winkler",
                  "normalized_levenshtein"
                ],
                "title": "模糊相似度算法",
                "type": "string",
                "x-labels": {
                  "jaro_winkler": "Jaro-Winkler 相似度",
                  "normalized_levenshtein": "归一化编辑距离相似度"
                },
                "x-visible-if": {
                  "match_mode": "fuzzy"
                }
              },
              "fuzzy_threshold": {
                "default": 0.8,
                "maximum": 1,
                "minimum": 0.5,
                "title": "模糊相似度阈值（0.5–1.0）",
                "type": "number",
                "x-visible-if": {
                  "match_mode": "fuzzy"
                }
              },
              "fuzzy_max_candidates_per_row": {
                "default": 1,
                "maximum": 5,
                "minimum": 1,
                "title": "每行最多保留候选数（1 表示仅取最高分）",
                "type": "integer",
                "x-visible-if": {
                  "match_mode": "fuzzy"
                }
              },
              "confidence_column": {
                "default": "join_similarity",
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "匹配置信度输出列名",
                "type": "string",
                "x-visible-if": {
                  "match_mode": "fuzzy"
                }
              },
              "asof_strategy": {
                "default": "backward",
                "enum": [
                  "backward",
                  "forward",
                  "nearest"
                ],
                "title": "时间区间匹配方向",
                "type": "string",
                "x-labels": {
                  "backward": "向前匹配（右表时间 <= 左表最近一条）",
                  "forward": "向后匹配（右表时间 >= 左表最近一条）",
                  "nearest": "双向最近匹配"
                },
                "x-visible-if": {
                  "match_mode": "asof"
                }
              },
              "asof_tolerance_value": {
                "anyOf": [
                  {
                    "maximum": 36500,
                    "minimum": 0,
                    "type": "integer"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "最大时间/数值容差（留空不限）",
                "x-visible-if": {
                  "match_mode": "asof"
                }
              },
              "asof_tolerance_unit": {
                "default": "d",
                "enum": [
                  "s",
                  "m",
                  "h",
                  "d"
                ],
                "title": "时间容差单位（日期/时间列生效）",
                "type": "string",
                "x-labels": {
                  "d": "天",
                  "h": "小时",
                  "m": "分钟",
                  "s": "秒"
                },
                "x-visible-if": {
                  "match_mode": "asof"
                }
              },
              "allow_many_to_many": {
                "default": false,
                "description": "默认强制右表键唯一（多对一）；显式开启且获准组合时，关联前预估输出行数并防爆拦截。",
                "title": "允许多对多关联",
                "type": "boolean"
              },
              "max_output_rows": {
                "anyOf": [
                  {
                    "maximum": 10000000,
                    "minimum": 1,
                    "type": "integer"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "description": "可选自定义行数防爆上限，实际取引擎上限与该值的较小者。",
                "title": "最大输出行数上限"
              }
            },
            "required": [
              "left_key",
              "right_key"
            ],
            "title": "JoinConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "追加合并",
          "category": "组合数据",
          "description": "按输入顺序追加全部行，列名、顺序、类型与分类须相同",
          "icon": "union",
          "privacy": "combine",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "追加表",
              "kind": "table",
              "required": true,
              "multiple": true
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "union",
          "config_schema": {
            "additionalProperties": false,
            "description": "严格追加所有行，无可切换的集合运算。",
            "properties": {},
            "title": "UnionConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "查维",
          "category": "组合数据",
          "description": "仅按主部门匹配。查维列只能作为部门分组标签，下一步须保护汇总",
          "icon": "lookup",
          "privacy": "lookup",
          "transform": "lookup",
          "inputs": [
            {
              "name": "left",
              "label": "左表",
              "kind": "table",
              "required": true,
              "multiple": false
            },
            {
              "name": "right",
              "label": "右表",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "lookup",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "left_key": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "左表匹配列",
                "type": "string",
                "x-port": "left",
                "x-role": "dimensions",
                "x-widget": "column"
              },
              "right_key": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "右表唯一键",
                "type": "string",
                "x-port": "right",
                "x-role": "columns",
                "x-widget": "column"
              }
            },
            "required": [
              "left_key",
              "right_key"
            ],
            "title": "LookupConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "经办与部门匹配",
          "category": "组合数据",
          "description": "按经办工号或授权部门标识/名称左关联组织资料，保留业务原行，禁止姓名猜测与覆盖历史归属",
          "icon": "lookup",
          "privacy": "row_filter",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "org_match",
          "config_schema": {
            "additionalProperties": false,
            "description": "Q56 按需左关联组织资料配置：仅接受唯一经办工号或授权部门标识/名称，禁止按姓名猜测。",
            "properties": {
              "mode": {
                "default": "employee_no",
                "description": "按唯一经办工号精确匹配员工，或直接按授权部门标识/名称匹配部门，禁止按姓名猜测。",
                "enum": [
                  "employee_no",
                  "department"
                ],
                "title": "匹配模式",
                "type": "string",
                "x-labels": {
                  "department": "按部门标识/名称匹配部门",
                  "employee_no": "按经办工号匹配员工"
                }
              },
              "left_key": {
                "description": "选择业务表中的文本列（工号保留前导零，绝不转整型）。",
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "左表匹配列",
                "type": "string",
                "x-port": "main",
                "x-role": "dimensions",
                "x-widget": "column"
              },
              "department_match_by": {
                "default": "id",
                "description": "推荐按部门 ID 或外部编码精确匹配；按名称匹配时不同上级下同名部门禁止静默选取。",
                "enum": [
                  "id",
                  "code",
                  "name"
                ],
                "title": "部门匹配依据",
                "type": "string",
                "x-labels": {
                  "code": "部门外部编码",
                  "id": "部门 ID（稳定标识）",
                  "name": "部门名称（同名冲突拦截）"
                },
                "x-visible-if": {
                  "mode": "department"
                }
              },
              "include_primary_department": {
                "default": false,
                "description": "独立输出当前主部门列，绝不覆盖左表历史经办部门列，也不回填历史归属。",
                "title": "附带经办人当前主部门（非历史归属，需另核部门读权）",
                "type": "boolean",
                "x-visible-if": {
                  "mode": "employee_no"
                }
              },
              "include_status": {
                "default": false,
                "description": "附带经办人在本租户的成员状态（active / disabled）。",
                "title": "附带经办人在职状态",
                "type": "boolean",
                "x-visible-if": {
                  "mode": "employee_no"
                }
              },
              "on_conflict": {
                "default": "reject",
                "description": "不同上级下存在同名部门或右表键重复时禁止静默选首条或展开倍增行数。",
                "enum": [
                  "reject",
                  "mark_pending"
                ],
                "title": "冲突处理方式",
                "type": "string",
                "x-labels": {
                  "mark_pending": "标为待核对（保留原行并置空匹配列）",
                  "reject": "阻断并报错"
                }
              },
              "output_prefix": {
                "default": "matched",
                "description": "用于隔离输出列名，避免覆盖左表原有历史经办部门或业务字段。",
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "输出列前缀",
                "type": "string"
              }
            },
            "required": [
              "left_key"
            ],
            "title": "OrgMatchConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "分组汇总",
          "category": "统计计算",
          "description": "分组计数、求和或求平均",
          "icon": "sigma",
          "privacy": "protect",
          "transform": "aggregate",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "aggregate",
          "config_schema": {
            "$defs": {
              "Measure": {
                "additionalProperties": false,
                "properties": {
                  "op": {
                    "enum": [
                      "count",
                      "distinct_person",
                      "sum",
                      "avg"
                    ],
                    "title": "汇总方式",
                    "type": "string",
                    "x-initial": "count",
                    "x-labels": {
                      "avg": "平均值",
                      "count": "计数",
                      "distinct_person": "去重人数",
                      "sum": "求和"
                    },
                    "x-person-initial": "distinct_person",
                    "x-person-options": [
                      "distinct_person"
                    ]
                  },
                  "column": {
                    "anyOf": [
                      {
                        "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                        "type": "string"
                      },
                      {
                        "type": "null"
                      }
                    ],
                    "default": null,
                    "title": "度量列",
                    "x-all-rows-if": {
                      "op": "count"
                    },
                    "x-port": "main",
                    "x-role": "measures",
                    "x-visible-if": {
                      "op": [
                        "count",
                        "sum",
                        "avg"
                      ]
                    },
                    "x-widget": "column"
                  },
                  "alias": {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "title": "输出列名",
                    "type": "string",
                    "x-initial": "total"
                  }
                },
                "required": [
                  "op",
                  "alias"
                ],
                "title": "Measure",
                "type": "object"
              }
            },
            "additionalProperties": false,
            "properties": {
              "groups": {
                "items": {
                  "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                  "type": "string"
                },
                "maxItems": 8,
                "title": "分组维度（留空汇总全部）",
                "type": "array",
                "x-person-initial": [
                  "department_name"
                ],
                "x-port": "main",
                "x-role": "dimensions",
                "x-widget": "columns"
              },
              "measures": {
                "items": {
                  "$ref": "#/$defs/Measure"
                },
                "maxItems": 32,
                "minItems": 1,
                "title": "度量",
                "type": "array",
                "x-widget": "table"
              },
              "display": {
                "default": "table",
                "enum": [
                  "table",
                  "chart",
                  "pivot"
                ],
                "title": "默认展示",
                "type": "string",
                "x-labels": {
                  "chart": "图表",
                  "pivot": "透视表",
                  "table": "表格"
                },
                "x-widget": "display"
              }
            },
            "required": [
              "measures"
            ],
            "title": "AggregateConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "计算比值",
          "category": "统计计算",
          "description": "计算两个汇总值的比值",
          "icon": "divide",
          "privacy": "post",
          "transform": "ratio",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 2,
          "requires_grouped": true,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "post_calc",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "numerator": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "分子",
                "type": "string",
                "x-port": "main",
                "x-role": "measures",
                "x-widget": "column"
              },
              "denominator": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "分母",
                "type": "string",
                "x-index": 1,
                "x-port": "main",
                "x-role": "measures",
                "x-widget": "column"
              },
              "alias": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "比值列名",
                "type": "string",
                "x-initial": "ratio"
              }
            },
            "required": [
              "numerator",
              "denominator",
              "alias"
            ],
            "title": "RatioConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "选列与改名",
          "category": "整理数据",
          "description": "选择保留的列并命名",
          "icon": "columns",
          "privacy": "post",
          "transform": "rename",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "select_rename",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "columns": {
                "maxProperties": 64,
                "minProperties": 1,
                "patternProperties": {
                  "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$": {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  }
                },
                "title": "选择列",
                "type": "object",
                "x-port": "main",
                "x-widget": "mapping"
              }
            },
            "required": [
              "columns"
            ],
            "title": "SelectConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "排序",
          "category": "整理数据",
          "description": "按一列升序或降序排列",
          "icon": "order",
          "privacy": "post",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "sort",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "排序列",
                "type": "string",
                "x-port": "main",
                "x-role": "columns",
                "x-widget": "column"
              },
              "descending": {
                "default": false,
                "title": "降序",
                "type": "boolean"
              }
            },
            "required": [
              "column"
            ],
            "title": "SortConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "去除空白",
          "category": "整理数据",
          "description": "清除文本首尾的空格、制表符和换行",
          "icon": "columns",
          "privacy": "row_filter",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "trim",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "处理列",
                "type": "string",
                "x-port": "main",
                "x-widget": "column"
              },
              "side": {
                "default": "both",
                "enum": [
                  "both",
                  "start",
                  "end"
                ],
                "title": "清理位置",
                "type": "string",
                "x-labels": {
                  "both": "两端",
                  "end": "结尾",
                  "start": "开头"
                }
              }
            },
            "required": [
              "column"
            ],
            "title": "TrimConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "类型转换",
          "category": "整理数据",
          "description": "转换日期、整数、小数或文本，转换失败时停止",
          "icon": "columns",
          "privacy": "row_filter",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "convert_type",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "处理列",
                "type": "string",
                "x-port": "main",
                "x-widget": "column"
              },
              "target": {
                "default": "date",
                "enum": [
                  "date",
                  "integer",
                  "float",
                  "text"
                ],
                "title": "转换为",
                "type": "string",
                "x-labels": {
                  "date": "日期",
                  "float": "小数",
                  "integer": "整数",
                  "text": "文本"
                }
              },
              "date_format": {
                "default": "iso",
                "enum": [
                  "iso",
                  "slash",
                  "compact"
                ],
                "title": "原文本日期格式",
                "type": "string",
                "x-labels": {
                  "compact": "年月日（8 位）",
                  "iso": "年-月-日",
                  "slash": "年/月/日"
                },
                "x-visible-if": {
                  "target": "date"
                }
              }
            },
            "required": [
              "column"
            ],
            "title": "ConvertConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "处理缺失值",
          "category": "整理数据",
          "description": "检查、移除或填充空值和非数值 NaN",
          "icon": "funnel",
          "privacy": "row_filter",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "missing_values",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "处理列",
                "type": "string",
                "x-port": "main",
                "x-widget": "column"
              },
              "action": {
                "default": "reject",
                "enum": [
                  "reject",
                  "drop",
                  "zero",
                  "empty"
                ],
                "title": "空值处理方式",
                "type": "string",
                "x-labels": {
                  "drop": "移除所在行",
                  "empty": "填空文本",
                  "reject": "报错",
                  "zero": "填零"
                }
              }
            },
            "required": [
              "column"
            ],
            "title": "MissingConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "唯一性校验",
          "category": "整理数据",
          "description": "检查组合键是否非空且唯一，保留部门归属时按部门检查",
          "icon": "lookup",
          "privacy": "row_filter",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "validate_unique",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "keys": {
                "items": {
                  "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                  "type": "string"
                },
                "maxItems": 64,
                "minItems": 1,
                "title": "判重列（可多选）",
                "type": "array",
                "x-port": "main",
                "x-widget": "columns"
              }
            },
            "required": [
              "keys"
            ],
            "title": "UniqueConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "去重",
          "category": "整理数据",
          "description": "每个键保留排序首行，同值按其余列升序，保留部门归属时按部门去重",
          "icon": "order",
          "privacy": "row_filter",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "deduplicate",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "keys": {
                "items": {
                  "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                  "type": "string"
                },
                "maxItems": 64,
                "minItems": 1,
                "title": "判重列（可多选）",
                "type": "array",
                "x-port": "main",
                "x-widget": "columns"
              },
              "order_by": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "优先排序列",
                "type": "string",
                "x-port": "main",
                "x-widget": "column"
              },
              "descending": {
                "default": false,
                "title": "优先保留较大值（空值始终排在最后）",
                "type": "boolean"
              }
            },
            "required": [
              "keys",
              "order_by"
            ],
            "title": "DeduplicateConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "高级清洗",
          "category": "整理数据",
          "description": "受控正则替换、正则提取与纯 Polars 异常值标记（IQR / Z-Score）",
          "icon": "columns",
          "privacy": "row_filter",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "clean",
          "config_schema": {
            "additionalProperties": false,
            "description": "高级清洗配置：受控正则替换/提取与纯 Polars 异常值标记（Q27）。",
            "properties": {
              "action": {
                "enum": [
                  "regex_replace",
                  "regex_extract",
                  "outlier_flag"
                ],
                "title": "清洗动作",
                "type": "string",
                "x-labels": {
                  "outlier_flag": "异常值标记（IQR / Z-Score）",
                  "regex_extract": "正则提取",
                  "regex_replace": "正则替换"
                }
              },
              "column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "处理列",
                "type": "string",
                "x-port": "main",
                "x-widget": "column"
              },
              "output_column": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "输出列名（留空使用默认命名）"
              },
              "pattern": {
                "anyOf": [
                  {
                    "maxLength": 256,
                    "minLength": 1,
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "安全正则表达式",
                "x-visible-if": {
                  "action": [
                    "regex_replace",
                    "regex_extract"
                  ]
                }
              },
              "replacement": {
                "default": "",
                "maxLength": 256,
                "title": "替换文本",
                "type": "string",
                "x-visible-if": {
                  "action": "regex_replace"
                }
              },
              "group_index": {
                "default": 0,
                "maximum": 16,
                "minimum": 0,
                "title": "提取捕获组序号",
                "type": "integer",
                "x-visible-if": {
                  "action": "regex_extract"
                }
              },
              "max_input_length": {
                "default": 4096,
                "maximum": 16384,
                "minimum": 1,
                "title": "单值最大字符长度限制",
                "type": "integer",
                "x-visible-if": {
                  "action": [
                    "regex_replace",
                    "regex_extract"
                  ]
                }
              },
              "method": {
                "default": "iqr",
                "enum": [
                  "iqr",
                  "zscore"
                ],
                "title": "异常值检测方法",
                "type": "string",
                "x-labels": {
                  "iqr": "四分位距（IQR）",
                  "zscore": "标准分（Z-Score）"
                },
                "x-visible-if": {
                  "action": "outlier_flag"
                }
              },
              "threshold": {
                "anyOf": [
                  {
                    "exclusiveMinimum": 0,
                    "maximum": 100,
                    "type": "number"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "异常阈值（IQR 默认 1.5，Z-Score 默认 3.0）",
                "x-visible-if": {
                  "action": "outlier_flag"
                }
              },
              "filter_outliers": {
                "default": false,
                "title": "过滤已标记异常行（默认仅标记不删行）",
                "type": "boolean",
                "x-visible-if": {
                  "action": "outlier_flag"
                }
              }
            },
            "required": [
              "action",
              "column"
            ],
            "title": "CleanConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "一键清理空行列",
          "category": "整理数据",
          "description": "纯 Polars 向量化批量移除全空行与空值率达阈值的空列，支持空白判定与强制保留列",
          "icon": "funnel",
          "privacy": "row_filter",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "drop_empty",
          "config_schema": {
            "additionalProperties": false,
            "description": "一键整表空行空列批清理配置（Q27，纯 Polars 向量化）。",
            "properties": {
              "scope": {
                "default": "both",
                "enum": [
                  "both",
                  "rows_only",
                  "columns_only"
                ],
                "title": "清理范围",
                "type": "string",
                "x-labels": {
                  "both": "空行与空列",
                  "columns_only": "仅清理空列",
                  "rows_only": "仅清理空行"
                }
              },
              "treat_whitespace_as_empty": {
                "default": true,
                "description": "开启后仅含空格、制表符或换行的文本单元格也视为空。",
                "title": "将纯空白文本视为空值",
                "type": "boolean"
              },
              "column_null_threshold": {
                "default": 1,
                "description": "当某列空值比例达到或超过该阈值时移除该列；默认 1.0 仅移除 100% 全空列。",
                "exclusiveMinimum": 0,
                "maximum": 1,
                "title": "列空值率移除阈值（1.0 为仅移除全空列）",
                "type": "number",
                "x-visible-if": {
                  "scope": [
                    "both",
                    "columns_only"
                  ]
                }
              },
              "keep_columns": {
                "items": {
                  "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                  "type": "string"
                },
                "maxItems": 64,
                "title": "强制保留列（即使为空也不移除）",
                "type": "array",
                "x-port": "main",
                "x-visible-if": {
                  "scope": [
                    "both",
                    "columns_only"
                  ]
                },
                "x-widget": "columns"
              }
            },
            "title": "DropEmptyConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "多列拆分与合并",
          "category": "整理数据",
          "description": "按分隔符或安全正则将单列拆分为多列，或按分隔符将多列合并为单列",
          "icon": "columns",
          "privacy": "row_filter",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "split_merge_columns",
          "config_schema": {
            "additionalProperties": false,
            "description": "多列拆分与合并专用清洗配置（Q27，纯 Polars 向量化）。",
            "properties": {
              "mode": {
                "default": "split",
                "enum": [
                  "split",
                  "merge"
                ],
                "title": "操作方式",
                "type": "string",
                "x-labels": {
                  "merge": "多列合并为单列",
                  "split": "单列拆分为多列"
                }
              },
              "source_column": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "待拆分文本列",
                "x-port": "main",
                "x-role": "dimensions",
                "x-visible-if": {
                  "mode": "split"
                },
                "x-widget": "column"
              },
              "split_by": {
                "default": "delimiter",
                "enum": [
                  "delimiter",
                  "regex"
                ],
                "title": "拆分方式",
                "type": "string",
                "x-labels": {
                  "delimiter": "按固定分隔符",
                  "regex": "按安全正则"
                },
                "x-visible-if": {
                  "mode": "split"
                }
              },
              "delimiter": {
                "default": ",",
                "maxLength": 32,
                "minLength": 1,
                "title": "拆分分隔符",
                "type": "string",
                "x-visible-if": {
                  "mode": "split",
                  "split_by": "delimiter"
                }
              },
              "regex_pattern": {
                "anyOf": [
                  {
                    "maxLength": 256,
                    "minLength": 1,
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "拆分正则表达式",
                "x-visible-if": {
                  "mode": "split",
                  "split_by": "regex"
                }
              },
              "split_count": {
                "default": 2,
                "description": "超出列数的剩余部分保留在最后一列，不足部分填空值。",
                "maximum": 16,
                "minimum": 2,
                "title": "拆分输出列数（2–16）",
                "type": "integer",
                "x-visible-if": {
                  "mode": "split"
                }
              },
              "output_prefix": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "输出列名前缀（留空默认 原列名_part）",
                "x-visible-if": {
                  "mode": "split"
                }
              },
              "output_names": {
                "anyOf": [
                  {
                    "maxLength": 512,
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "description": "留空按「前缀_1、前缀_2…」命名；填写时数量须等于拆分输出列数。",
                "title": "自定义输出列名（逗号分隔，可选）",
                "x-visible-if": {
                  "mode": "split"
                }
              },
              "trim_parts": {
                "default": true,
                "title": "自动去除拆分后首尾空白",
                "type": "boolean",
                "x-visible-if": {
                  "mode": "split"
                }
              },
              "max_input_length": {
                "default": 4096,
                "maximum": 16384,
                "minimum": 1,
                "title": "正则单值最大字符数",
                "type": "integer",
                "x-visible-if": {
                  "mode": "split",
                  "split_by": "regex"
                }
              },
              "source_columns": {
                "items": {
                  "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                  "type": "string"
                },
                "maxItems": 16,
                "title": "待合并列（至少 2 列）",
                "type": "array",
                "x-port": "main",
                "x-visible-if": {
                  "mode": "merge"
                },
                "x-widget": "columns"
              },
              "merge_separator": {
                "default": "-",
                "maxLength": 32,
                "title": "合并连接符",
                "type": "string",
                "x-visible-if": {
                  "mode": "merge"
                }
              },
              "output_column": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "合并后新列名",
                "x-visible-if": {
                  "mode": "merge"
                }
              },
              "ignore_nulls": {
                "default": true,
                "title": "跳过空值列（全空行仍保留空值）",
                "type": "boolean",
                "x-visible-if": {
                  "mode": "merge"
                }
              },
              "drop_source": {
                "default": false,
                "title": "移除原列",
                "type": "boolean"
              }
            },
            "title": "SplitMergeColumnsConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "聚类分析",
          "category": "高级分析",
          "description": "确定性 K-Means++ 数值特征聚类，输出聚类编号、到质心特征偏差及轮廓系数评估摘要",
          "icon": "sigma",
          "privacy": "post",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "ml_cluster",
          "config_schema": {
            "additionalProperties": false,
            "description": "确定性 K-Means++ 数值特征聚类节点配置。",
            "properties": {
              "feature_columns": {
                "description": "用于聚类的数值度量列，建议选择量纲可比或启用标准化。",
                "items": {
                  "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                  "type": "string"
                },
                "maxItems": 16,
                "minItems": 1,
                "title": "聚类特征列",
                "type": "array",
                "x-port": "main",
                "x-role": "measures",
                "x-widget": "columns"
              },
              "k": {
                "default": 3,
                "description": "预设聚类数量，范围 2 至 12。",
                "maximum": 12,
                "minimum": 2,
                "title": "聚类簇数（k）",
                "type": "integer"
              },
              "standardize": {
                "default": true,
                "description": "按特征均值与标准差归一化，避免大数值量纲主导聚类结果。",
                "title": "Z-Score 特征标准化",
                "type": "boolean"
              },
              "max_iter": {
                "default": 50,
                "maximum": 200,
                "minimum": 1,
                "title": "最大迭代轮数",
                "type": "integer"
              },
              "seed": {
                "default": 42,
                "maximum": 2147483647,
                "minimum": 0,
                "title": "确定性随机种子",
                "type": "integer"
              },
              "output_column": {
                "default": "cluster_id",
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "聚类编号输出列",
                "type": "string"
              }
            },
            "required": [
              "feature_columns"
            ],
            "title": "MlClusterConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "回归与分类",
          "category": "高级分析",
          "description": "受控 Ridge/OLS 回归与 L2 逻辑回归二分类，输出预测值、留出集指标与置换特征重要性",
          "icon": "sigma",
          "privacy": "post",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "ml_supervised",
          "config_schema": {
            "additionalProperties": false,
            "description": "受控回归与二分类节点配置（Ridge/OLS 与 L2 逻辑回归，带留出集评估与置换特征重要性）。",
            "properties": {
              "task_kind": {
                "enum": [
                  "regression",
                  "binary_classification"
                ],
                "title": "建模任务类型",
                "type": "string",
                "x-labels": {
                  "binary_classification": "L2 逻辑回归二分类",
                  "regression": "线性 / 岭回归（Ridge / OLS）"
                }
              },
              "feature_columns": {
                "items": {
                  "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                  "type": "string"
                },
                "maxItems": 32,
                "minItems": 1,
                "title": "特征列（自变量）",
                "type": "array",
                "x-port": "main",
                "x-role": "measures",
                "x-widget": "columns"
              },
              "target_column": {
                "description": "回归任务需连续数值列；二分类任务仅接受 0/1 或布尔值列。",
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "目标列（因变量）",
                "type": "string",
                "x-port": "main",
                "x-role": "measures",
                "x-widget": "column"
              },
              "regularization": {
                "default": 0.0001,
                "maximum": 10000,
                "minimum": 0,
                "title": "L2 正则化系数",
                "type": "number"
              },
              "test_ratio": {
                "default": 0.2,
                "maximum": 0.5,
                "minimum": 0.05,
                "title": "留出测试集比例",
                "type": "number"
              },
              "seed": {
                "default": 42,
                "maximum": 2147483647,
                "minimum": 0,
                "title": "确定性随机种子",
                "type": "integer"
              },
              "prediction_column": {
                "default": "predicted_value",
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "预测值输出列",
                "type": "string"
              }
            },
            "required": [
              "task_kind",
              "feature_columns",
              "target_column"
            ],
            "title": "MlSupervisedConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "异常检测",
          "category": "高级分析",
          "description": "按全局或分组执行 MAD Z-Score、Z-Score 或 IQR 异常检测，输出异常分值、标记与占比摘要",
          "icon": "funnel",
          "privacy": "post",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "anomaly_detect",
          "config_schema": {
            "additionalProperties": false,
            "description": "纯 Polars 向量化异常检测节点配置（支持全局或分组 IQR / Z-Score / MAD Z-Score）。",
            "properties": {
              "value_column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "检测数值列",
                "type": "string",
                "x-port": "main",
                "x-role": "measures",
                "x-widget": "column"
              },
              "group_by": {
                "items": {
                  "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                  "type": "string"
                },
                "maxItems": 8,
                "title": "可选分组维度",
                "type": "array",
                "x-port": "main",
                "x-role": "dimensions",
                "x-widget": "columns"
              },
              "method": {
                "default": "mad_z",
                "enum": [
                  "iqr",
                  "zscore",
                  "mad_z"
                ],
                "title": "异常检测算法",
                "type": "string",
                "x-labels": {
                  "iqr": "四分位距（IQR）",
                  "mad_z": "稳健中位数绝对偏差（MAD Z-Score）",
                  "zscore": "均值标准差（Z-Score）"
                }
              },
              "threshold": {
                "default": 3,
                "description": "高于该阈值标记为异常（MAD/Z-Score 常用 3.0，IQR 常用 1.5）。",
                "exclusiveMinimum": 0,
                "maximum": 100,
                "title": "异常判定阈值",
                "type": "number"
              },
              "output_score_column": {
                "default": "anomaly_score",
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "异常分值输出列",
                "type": "string"
              },
              "output_flag_column": {
                "default": "is_anomaly",
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "异常标记输出列",
                "type": "string"
              }
            },
            "required": [
              "value_column"
            ],
            "title": "AnomalyDetectConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "时间序列预测",
          "category": "高级分析",
          "description": "支持移动平均与 Holt 线性平滑预测，输出历史与预测行、置信区间、回测误差与预测局限提示",
          "icon": "chart",
          "privacy": "post",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "ts_forecast",
          "config_schema": {
            "additionalProperties": false,
            "description": "确定性时间序列预测节点配置（移动平均与 Holt 线性平滑，附回测误差与置信区间）。",
            "properties": {
              "time_column": {
                "description": "支持日期、时间戳、递增数值期数或标准周期文本（如 2026-01 / 2026Q1）。",
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "时间周期列",
                "type": "string",
                "x-port": "main",
                "x-widget": "column"
              },
              "value_column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "预测数值列",
                "type": "string",
                "x-port": "main",
                "x-role": "measures",
                "x-widget": "column"
              },
              "group_by": {
                "items": {
                  "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                  "type": "string"
                },
                "maxItems": 6,
                "title": "可选分组维度",
                "type": "array",
                "x-port": "main",
                "x-role": "dimensions",
                "x-widget": "columns"
              },
              "method": {
                "default": "holt_linear",
                "enum": [
                  "moving_avg",
                  "holt_linear"
                ],
                "title": "预测方法",
                "type": "string",
                "x-labels": {
                  "holt_linear": "Holt 线性趋势指数平滑",
                  "moving_avg": "移动平均外推"
                }
              },
              "horizon": {
                "default": 3,
                "maximum": 36,
                "minimum": 1,
                "title": "预测步长（期数）",
                "type": "integer"
              },
              "window": {
                "default": 3,
                "maximum": 60,
                "minimum": 2,
                "title": "移动平均窗口",
                "type": "integer",
                "x-visible-if": {
                  "method": "moving_avg"
                }
              },
              "alpha": {
                "default": 0.4,
                "exclusiveMaximum": 1,
                "exclusiveMinimum": 0,
                "title": "水平平滑系数（alpha）",
                "type": "number",
                "x-visible-if": {
                  "method": "holt_linear"
                }
              },
              "beta": {
                "default": 0.2,
                "exclusiveMaximum": 1,
                "minimum": 0,
                "title": "趋势平滑系数（beta）",
                "type": "number",
                "x-visible-if": {
                  "method": "holt_linear"
                }
              },
              "confidence_level": {
                "default": 0.95,
                "maximum": 0.999,
                "minimum": 0.5,
                "title": "预测区间置信水平",
                "type": "number"
              }
            },
            "required": [
              "time_column",
              "value_column"
            ],
            "title": "TsForecastConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "关联规则",
          "category": "高级分析",
          "description": "基于 Apriori 挖掘事务共现关联规则，输出支持度、置信度、提升度与非因果局限提示",
          "icon": "sigma",
          "privacy": "post",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "association_rules",
          "config_schema": {
            "additionalProperties": false,
            "description": "Apriori 关联规则挖掘节点配置（显式输出支持度、置信度、提升度、共现次数与非因果局限提示）。",
            "properties": {
              "transaction_column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "事务/订单标识列",
                "type": "string",
                "x-port": "main",
                "x-role": "dimensions",
                "x-widget": "column"
              },
              "item_column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "商品/项标识列",
                "type": "string",
                "x-port": "main",
                "x-role": "dimensions",
                "x-widget": "column"
              },
              "min_support": {
                "default": 0.05,
                "exclusiveMinimum": 0,
                "maximum": 1,
                "title": "最小支持度",
                "type": "number"
              },
              "min_confidence": {
                "default": 0.3,
                "exclusiveMinimum": 0,
                "maximum": 1,
                "title": "最小置信度",
                "type": "number"
              },
              "min_lift": {
                "default": 1,
                "maximum": 1000,
                "minimum": 0,
                "title": "最小提升度",
                "type": "number"
              },
              "max_rules": {
                "default": 50,
                "maximum": 500,
                "minimum": 1,
                "title": "最大输出规则数",
                "type": "integer"
              }
            },
            "required": [
              "transaction_column",
              "item_column"
            ],
            "title": "AssociationRulesConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "留存队列分析",
          "category": "统计计算",
          "description": "按主体首次出现周期构建留存队列，输出各期留存数、留存率与小队列样本提示",
          "icon": "sigma",
          "privacy": "post",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "cohort_retention",
          "config_schema": {
            "additionalProperties": false,
            "description": "留存队列分析配置（按主体首次出现期划定队列并追踪后续各期留存率）。",
            "properties": {
              "entity_column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "主体标识列（如门店/客户编码）",
                "type": "string",
                "x-port": "main",
                "x-role": "dimensions",
                "x-widget": "column"
              },
              "period_column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "时间或期数列（日期/日期时间/整数期号）",
                "type": "string",
                "x-port": "main",
                "x-widget": "column"
              },
              "granularity": {
                "default": "month",
                "enum": [
                  "day",
                  "week",
                  "month",
                  "period"
                ],
                "title": "留存周期粒度",
                "type": "string",
                "x-labels": {
                  "day": "按日（日期列）",
                  "month": "按月（日期列）",
                  "period": "按整数期号（0, 1, 2…）",
                  "week": "按周（日期列）"
                }
              },
              "max_periods": {
                "default": 12,
                "maximum": 36,
                "minimum": 1,
                "title": "最大追踪期数（不含第 0 期，1–36）",
                "type": "integer"
              },
              "segment_by": {
                "items": {
                  "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                  "type": "string"
                },
                "maxItems": 2,
                "title": "可选分组维度（最多 2 列，如城市/渠道）",
                "type": "array",
                "x-port": "main",
                "x-role": "dimensions",
                "x-widget": "columns"
              }
            },
            "required": [
              "entity_column",
              "period_column"
            ],
            "title": "CohortRetentionConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "假设检验",
          "category": "统计计算",
          "description": "执行双样本 Welch/Student t 检验、配对 t 检验或卡方独立性检验，输出统计量、p 值、置信区间与效应量",
          "icon": "sigma",
          "privacy": "post",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "hypothesis_test",
          "config_schema": {
            "additionalProperties": false,
            "description": "假设检验配置（双样本 Welch/Student t 检验、配对 t 检验、卡方独立性检验）。",
            "properties": {
              "test_kind": {
                "default": "welch_t",
                "enum": [
                  "welch_t",
                  "student_t",
                  "paired_t",
                  "chi_square"
                ],
                "title": "检验类型",
                "type": "string",
                "x-labels": {
                  "chi_square": "卡方独立性检验（两分类变量）",
                  "paired_t": "配对样本 t 检验（前后测差值）",
                  "student_t": "双样本 Student t 检验（等方差）",
                  "welch_t": "双样本 Welch t 检验（不等方差，推荐）"
                }
              },
              "group_column": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "分组/行分类列",
                "x-port": "main",
                "x-role": "dimensions",
                "x-visible-if": {
                  "test_kind": [
                    "welch_t",
                    "student_t",
                    "chi_square"
                  ]
                },
                "x-widget": "column"
              },
              "value_column": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "数值度量列（配对检验为前测列）",
                "x-port": "main",
                "x-role": "measures",
                "x-visible-if": {
                  "test_kind": [
                    "welch_t",
                    "student_t",
                    "paired_t"
                  ]
                },
                "x-widget": "column"
              },
              "second_value_column": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "配对后测数值列",
                "x-port": "main",
                "x-role": "measures",
                "x-visible-if": {
                  "test_kind": "paired_t"
                },
                "x-widget": "column"
              },
              "target_column": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "对比分类列（列变量）",
                "x-port": "main",
                "x-role": "dimensions",
                "x-visible-if": {
                  "test_kind": "chi_square"
                },
                "x-widget": "column"
              },
              "group_a": {
                "anyOf": [
                  {
                    "maxLength": 128,
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "基准组 A 标签（留空要求数据恰好 2 组）",
                "x-visible-if": {
                  "test_kind": [
                    "welch_t",
                    "student_t"
                  ]
                }
              },
              "group_b": {
                "anyOf": [
                  {
                    "maxLength": 128,
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "对比组 B 标签（留空要求数据恰好 2 组）",
                "x-visible-if": {
                  "test_kind": [
                    "welch_t",
                    "student_t"
                  ]
                }
              },
              "alpha": {
                "default": 0.05,
                "maximum": 0.2,
                "minimum": 0.001,
                "title": "显著性水平 α（默认 0.05）",
                "type": "number"
              }
            },
            "title": "HypothesisTestConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "单因素方差分析（ANOVA）",
          "category": "统计计算",
          "description": "比较 2 个及以上分组均值是否存在显著差异，输出 F 统计量、p 值、η² 与方差齐性/小样本提示",
          "icon": "sigma",
          "privacy": "post",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "anova_test",
          "config_schema": {
            "additionalProperties": false,
            "description": "单因素方差分析（One-way ANOVA）配置。",
            "properties": {
              "group_column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "分组因子列",
                "type": "string",
                "x-port": "main",
                "x-role": "dimensions",
                "x-widget": "column"
              },
              "value_column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "数值度量列",
                "type": "string",
                "x-port": "main",
                "x-role": "measures",
                "x-widget": "column"
              },
              "alpha": {
                "default": 0.05,
                "maximum": 0.2,
                "minimum": 0.001,
                "title": "显著性水平 α（默认 0.05）",
                "type": "number"
              }
            },
            "required": [
              "group_column",
              "value_column"
            ],
            "title": "AnovaTestConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "抽样加权统计",
          "category": "统计计算",
          "description": "按抽样权重计算加权均值、加权标准差、Kish 有效样本量、设计效应与置信区间",
          "icon": "sigma",
          "privacy": "post",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "weighted_stats",
          "config_schema": {
            "additionalProperties": false,
            "description": "抽样加权统计配置（计算加权均值、加权标准差、Kish 有效样本量与置信区间）。",
            "properties": {
              "value_column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "目标数值列",
                "type": "string",
                "x-port": "main",
                "x-role": "measures",
                "x-widget": "column"
              },
              "weight_column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "抽样权重列（须为非负数）",
                "type": "string",
                "x-index": 1,
                "x-port": "main",
                "x-role": "measures",
                "x-widget": "column"
              },
              "group_by": {
                "items": {
                  "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                  "type": "string"
                },
                "maxItems": 6,
                "title": "分组维度（留空汇总全表）",
                "type": "array",
                "x-port": "main",
                "x-role": "dimensions",
                "x-widget": "columns"
              },
              "confidence_level": {
                "default": 0.95,
                "maximum": 0.999,
                "minimum": 0.5,
                "title": "置信水平（默认 0.95）",
                "type": "number"
              }
            },
            "required": [
              "value_column",
              "weight_column"
            ],
            "title": "WeightedStatsConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "问卷交叉分析",
          "category": "统计计算",
          "description": "生成单选/多选题交叉列联表，输出计数、行/列/总占比与单选卡方独立性检验（支持抽样加权）",
          "icon": "sigma",
          "privacy": "post",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "crosstab_analysis",
          "config_schema": {
            "additionalProperties": false,
            "description": "问卷交叉分析配置（支持单选题/多选题列联表、行/列占比、权重与卡方独立性检验）。",
            "properties": {
              "row_column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "行题 / 人群维度列",
                "type": "string",
                "x-port": "main",
                "x-role": "dimensions",
                "x-widget": "column"
              },
              "col_column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "列题 / 选项维度列",
                "type": "string",
                "x-index": 1,
                "x-port": "main",
                "x-role": "dimensions",
                "x-widget": "column"
              },
              "multi_select_delimiter": {
                "anyOf": [
                  {
                    "maxLength": 8,
                    "minLength": 1,
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "description": "填写后按分隔符拆分多选选项并按受访者去重，行占比表示各人群渗透率。",
                "title": "列题多选分隔符（单选留空，多选题如 , 或 ;）"
              },
              "weight_column": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "可选抽样权重列（留空为等权计数）",
                "x-port": "main",
                "x-role": "measures",
                "x-widget": "column"
              },
              "include_chi_square": {
                "default": true,
                "title": "附带卡方独立性检验（仅单选题生效）",
                "type": "boolean"
              },
              "max_categories": {
                "default": 30,
                "maximum": 50,
                "minimum": 2,
                "title": "单维度最大类别数上限（2–50）",
                "type": "integer"
              }
            },
            "required": [
              "row_column",
              "col_column"
            ],
            "title": "CrosstabAnalysisConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "业务标准化",
          "category": "整理数据",
          "description": "按版本化映射字典、文本归一化、正则替换或模糊同义词规则统一业务口径",
          "icon": "columns",
          "privacy": "row_filter",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "standardize",
          "config_schema": {
            "$defs": {
              "StandardizationRuleItem": {
                "additionalProperties": false,
                "description": "单条版本化业务标准化规则条目。",
                "properties": {
                  "rule_id": {
                    "anyOf": [
                      {
                        "maxLength": 64,
                        "minLength": 1,
                        "type": "string"
                      },
                      {
                        "type": "null"
                      }
                    ],
                    "default": null,
                    "title": "规则标识"
                  },
                  "kind": {
                    "enum": [
                      "exact_map",
                      "normalize",
                      "regex_replace",
                      "fuzzy_synonym"
                    ],
                    "title": "规则类型",
                    "type": "string",
                    "x-labels": {
                      "exact_map": "精确映射",
                      "fuzzy_synonym": "模糊同义词匹配",
                      "normalize": "文本归一化",
                      "regex_replace": "正则替换"
                    }
                  },
                  "mapping": {
                    "additionalProperties": {
                      "type": "string"
                    },
                    "maxProperties": 2000,
                    "title": "精确映射字典",
                    "type": "object"
                  },
                  "case_sensitive": {
                    "default": true,
                    "title": "精确映射是否区分大小写",
                    "type": "boolean"
                  },
                  "operations": {
                    "items": {
                      "enum": [
                        "strip",
                        "lower",
                        "upper",
                        "collapse_space"
                      ],
                      "type": "string"
                    },
                    "maxItems": 8,
                    "title": "归一化动作序列",
                    "type": "array"
                  },
                  "pattern": {
                    "anyOf": [
                      {
                        "maxLength": 256,
                        "minLength": 1,
                        "type": "string"
                      },
                      {
                        "type": "null"
                      }
                    ],
                    "default": null,
                    "title": "正则表达式"
                  },
                  "replacement": {
                    "default": "",
                    "maxLength": 256,
                    "title": "替换文本",
                    "type": "string"
                  },
                  "canonical_values": {
                    "items": {
                      "type": "string"
                    },
                    "maxItems": 1000,
                    "title": "标准词表",
                    "type": "array"
                  },
                  "threshold": {
                    "default": 0.8,
                    "maximum": 1,
                    "minimum": 0,
                    "title": "模糊匹配置信度阈值",
                    "type": "number"
                  },
                  "max_candidates": {
                    "default": 3,
                    "maximum": 5,
                    "minimum": 1,
                    "title": "候选输出上限",
                    "type": "integer"
                  },
                  "description": {
                    "anyOf": [
                      {
                        "maxLength": 200,
                        "type": "string"
                      },
                      {
                        "type": "null"
                      }
                    ],
                    "default": null,
                    "title": "规则说明"
                  }
                },
                "required": [
                  "kind"
                ],
                "title": "StandardizationRuleItem",
                "type": "object"
              }
            },
            "additionalProperties": false,
            "description": "版本化业务标准化规则节点配置（Q28）。",
            "properties": {
              "column": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "目标文本列",
                "type": "string",
                "x-port": "main",
                "x-role": "dimensions",
                "x-widget": "column"
              },
              "rule_set_id": {
                "anyOf": [
                  {
                    "format": "uuid",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "标准化规则集标识"
              },
              "rule_version": {
                "anyOf": [
                  {
                    "minimum": 1,
                    "type": "integer"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "规则集版本号"
              },
              "rule_set_name": {
                "anyOf": [
                  {
                    "maxLength": 80,
                    "minLength": 1,
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "标准化规则集名称"
              },
              "rules": {
                "items": {
                  "$ref": "#/$defs/StandardizationRuleItem"
                },
                "maxItems": 64,
                "minItems": 1,
                "title": "标准化规则列表",
                "type": "array"
              },
              "output_column": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "输出列名（留空覆盖原列）"
              },
              "include_confidence": {
                "default": false,
                "title": "输出匹配置信度与候选列",
                "type": "boolean"
              }
            },
            "required": [
              "column",
              "rules"
            ],
            "title": "StandardizeConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "窗口与统计分析",
          "category": "统计计算",
          "description": "计算同比环比、排名累计、帕累托 ABC、市场份额、覆盖率、漏斗、相关、一元回归与置信区间（不含地理空间）",
          "icon": "sigma",
          "privacy": "post",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "window_stats",
          "config_schema": {
            "$defs": {
              "WindowStatsMetric": {
                "enum": [
                  "yoy",
                  "mom",
                  "rank",
                  "dense_rank",
                  "percent_rank",
                  "cumsum",
                  "cumshare",
                  "moving_avg",
                  "pareto",
                  "market_share",
                  "coverage",
                  "funnel",
                  "correlation",
                  "ols_regression",
                  "confidence_interval"
                ],
                "type": "string"
              }
            },
            "additionalProperties": false,
            "description": "窗口指标、业务分析与统计分析节点配置（严格排除任何地理空间能力）。",
            "properties": {
              "metric": {
                "$ref": "#/$defs/WindowStatsMetric",
                "title": "分析算子",
                "x-labels": {
                  "confidence_interval": "均值置信区间（95% CI）",
                  "correlation": "Pearson 相关分析",
                  "coverage": "覆盖率（Coverage）",
                  "cumshare": "累计占比（CumShare）",
                  "cumsum": "累计求和（CumSum）",
                  "dense_rank": "致密排名（Dense Rank）",
                  "funnel": "漏斗转化率（Funnel）",
                  "market_share": "市场份额（Market Share）",
                  "mom": "环比（MoM）",
                  "moving_avg": "移动平均（Moving Avg）",
                  "ols_regression": "一元线性回归（OLS）",
                  "pareto": "帕累托与 ABC 分级（Pareto）",
                  "percent_rank": "百分位排名（Percent Rank）",
                  "rank": "排名（Rank）",
                  "yoy": "同比（YoY）"
                }
              },
              "value_column": {
                "description": "度量列；一元线性回归时作为因变量 y，相关分析时作为第一变量。",
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "主数值列",
                "type": "string",
                "x-port": "main",
                "x-role": "measures",
                "x-widget": "column"
              },
              "secondary_column": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "description": "Pearson 相关分析的第二变量，或 OLS 回归的自变量 x。",
                "title": "第二数值列（相关/回归自变量 x）",
                "x-port": "main",
                "x-role": "measures",
                "x-visible-if": {
                  "metric": [
                    "correlation",
                    "ols_regression"
                  ]
                },
                "x-widget": "column"
              },
              "partition_by": {
                "items": {
                  "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                  "type": "string"
                },
                "maxItems": 8,
                "title": "分区/分组维度",
                "type": "array",
                "x-port": "main",
                "x-role": "dimensions",
                "x-widget": "columns"
              },
              "order_by": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "description": "同比、环比必填；累计、移动平均、漏斗可选。",
                "title": "排序列（周期/阶段）",
                "x-port": "main",
                "x-widget": "column"
              },
              "descending": {
                "default": false,
                "title": "降序排列",
                "type": "boolean"
              },
              "period_lag": {
                "anyOf": [
                  {
                    "maximum": 366,
                    "minimum": 1,
                    "type": "integer"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "description": "同比默认 12（按月），环比默认 1。",
                "title": "对比滞后期数",
                "x-visible-if": {
                  "metric": [
                    "yoy",
                    "mom"
                  ]
                }
              },
              "window_size": {
                "default": 3,
                "maximum": 365,
                "minimum": 2,
                "title": "移动窗口大小",
                "type": "integer",
                "x-visible-if": {
                  "metric": "moving_avg"
                }
              },
              "min_samples": {
                "default": 1,
                "maximum": 365,
                "minimum": 1,
                "title": "最小窗口样本数",
                "type": "integer",
                "x-visible-if": {
                  "metric": "moving_avg"
                }
              },
              "abc_a_threshold": {
                "default": 0.8,
                "exclusiveMaximum": 1,
                "exclusiveMinimum": 0,
                "title": "帕累托 A 级累计占比上限",
                "type": "number",
                "x-visible-if": {
                  "metric": "pareto"
                }
              },
              "abc_b_threshold": {
                "default": 0.95,
                "exclusiveMinimum": 0,
                "maximum": 1,
                "title": "帕累托 B 级累计占比上限",
                "type": "number",
                "x-visible-if": {
                  "metric": "pareto"
                }
              },
              "denominator_column": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "description": "目标全集分母列（与目标分母常量二选一或同时提供，禁止省略）。",
                "title": "覆盖率分母列",
                "x-port": "main",
                "x-role": "measures",
                "x-visible-if": {
                  "metric": "coverage"
                },
                "x-widget": "column"
              },
              "target_denominator": {
                "anyOf": [
                  {
                    "type": "number"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "description": "明确的目标全集常量分母；缺失或 <= 0 时显式报错，绝不伪造精度。",
                "title": "覆盖率目标分母（须大于 0）",
                "x-visible-if": {
                  "metric": "coverage"
                }
              },
              "confidence_level": {
                "default": 0.95,
                "maximum": 0.999,
                "minimum": 0.5,
                "title": "置信水平（默认 0.95）",
                "type": "number",
                "x-visible-if": {
                  "metric": "confidence_interval"
                }
              },
              "output_column": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "自定义输出列名"
              }
            },
            "required": [
              "metric",
              "value_column"
            ],
            "title": "WindowStatsConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "子流程",
          "category": "复用流程",
          "description": "按版本嵌入可复用分析子流程，支持展开核查并严格继承上游来源授权与隐私保护",
          "icon": "braces",
          "privacy": "post",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "subflow",
          "config_schema": {
            "$defs": {
              "Scalar": {
                "anyOf": [
                  {
                    "type": "string"
                  },
                  {
                    "type": "number"
                  },
                  {
                    "type": "integer"
                  },
                  {
                    "type": "boolean"
                  }
                ]
              }
            },
            "additionalProperties": false,
            "description": "可复用参数化分析子流程节点配置（Q23）。",
            "properties": {
              "subflow_id": {
                "format": "uuid",
                "title": "子流程标识",
                "type": "string"
              },
              "subflow_version": {
                "minimum": 1,
                "title": "子流程版本号",
                "type": "integer"
              },
              "subflow_name": {
                "maxLength": 80,
                "minLength": 1,
                "title": "子流程名称",
                "type": "string"
              },
              "input_column_map": {
                "description": "将上游实际列名映射为子流程内部期望列名（键为上游列名，值为子流程内部列名）。",
                "maxProperties": 64,
                "patternProperties": {
                  "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$": {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  }
                },
                "title": "输入列映射",
                "type": "object"
              },
              "parameter_values": {
                "maxProperties": 32,
                "patternProperties": {
                  "^[a-z][a-z0-9_]{0,62}$": {
                    "$ref": "#/$defs/Scalar"
                  }
                },
                "title": "子流程参数值",
                "type": "object"
              },
              "steps": {
                "items": {
                  "additionalProperties": true,
                  "type": "object"
                },
                "maxItems": 32,
                "minItems": 1,
                "title": "已绑定子步骤列表",
                "type": "array"
              },
              "edges": {
                "items": {
                  "additionalProperties": true,
                  "type": "object"
                },
                "maxItems": 64,
                "title": "可选有向子步骤连线（留空时按 steps 顺序线性连接）",
                "type": "array"
              }
            },
            "required": [
              "subflow_id",
              "subflow_version",
              "subflow_name",
              "steps"
            ],
            "title": "SubflowConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "公式",
          "category": "计算",
          "description": "用受限表达式新增一列，涉人数据须先保护汇总",
          "icon": "braces",
          "privacy": "post",
          "transform": "formula",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "formula",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "alias": {
                "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                "title": "新列名称",
                "type": "string",
                "x-initial": "calculated"
              },
              "expression": {
                "description": "支持四则运算、比较、if、case、coalesce、is_null、upper、lower、length、year 和 month。",
                "maxLength": 1024,
                "minLength": 1,
                "title": "公式",
                "type": "string",
                "x-port": "main",
                "x-widget": "formula"
              }
            },
            "required": [
              "alias",
              "expression"
            ],
            "title": "FormulaConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "SQL",
          "category": "代码",
          "description": "编写受限聚合查询",
          "icon": "query",
          "privacy": "protect",
          "transform": "sql",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "sql",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "code_source": {
                "default": "user",
                "enum": [
                  "user",
                  "ai_draft"
                ],
                "title": "代码来源",
                "type": "string",
                "x-hidden": true,
                "x-initial": "user"
              },
              "sql": {
                "description": "从 dataset 查询分组列和聚合值，支持 count、sum、avg。筛选请在上游配置。",
                "maxLength": 8192,
                "minLength": 1,
                "pattern": "^[a-zA-Z0-9_\\u4e00-\\u9fff\"(),* \\t\\r\\n]+$",
                "title": "SQL 查询",
                "type": "string",
                "x-initial": "SELECT count(*) FROM dataset",
                "x-language": "sql",
                "x-person-initial": "SELECT department_name, count(*) FROM dataset GROUP BY department_name",
                "x-port": "main",
                "x-widget": "code"
              }
            },
            "required": [
              "sql"
            ],
            "title": "SqlConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "Python",
          "category": "代码",
          "description": "用受限表达式进行计算",
          "icon": "braces",
          "privacy": "protect",
          "transform": "python",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 1,
          "requires_grouped": false,
          "author_only": true,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "python",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "code": {
                "description": "使用 compute(df) 返回逐行变换后的数据。",
                "maxLength": 4096,
                "minLength": 1,
                "title": "Python 代码",
                "type": "string",
                "x-initial": "def compute(df):\n    return df.with_columns((pl.col(\"{measure}\") * 2).alias(\"twice\"))",
                "x-language": "python",
                "x-person-description": "每组只返回一个数值字典，不能输出人员明细。",
                "x-person-initial": "def compute(df):\n    return {\"average\": df[\"{measure}\"].mean()}",
                "x-port": "main",
                "x-widget": "code"
              },
              "code_source": {
                "enum": [
                  "user",
                  "ai_draft"
                ],
                "title": "代码来源",
                "type": "string",
                "x-hidden": true,
                "x-initial": "user"
              },
              "groups": {
                "items": {
                  "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                  "type": "string"
                },
                "maxItems": 8,
                "title": "分组维度（留空汇总全部）",
                "type": "array",
                "x-person-initial": [
                  "department_name"
                ],
                "x-port": "main",
                "x-requires-person": true,
                "x-role": "dimensions",
                "x-widget": "columns"
              }
            },
            "required": [
              "code",
              "code_source"
            ],
            "title": "PythonConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": false
        },
        {
          "label": "输出",
          "category": "展示",
          "description": "选择表格、图表或透视表",
          "icon": "chart",
          "privacy": "display",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 0,
          "requires_grouped": false,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "output",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "display": {
                "default": "table",
                "enum": [
                  "table",
                  "chart",
                  "pivot"
                ],
                "title": "默认展示",
                "type": "string",
                "x-labels": {
                  "chart": "图表",
                  "pivot": "透视表",
                  "table": "表格"
                },
                "x-widget": "display"
              }
            },
            "title": "OutputConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        },
        {
          "label": "图表展示",
          "category": "展示",
          "description": "用汇总结果绘制柱状图、折线图、饼图、散点图、数值热力矩阵、漏斗图、箱线图、指标卡或表格",
          "icon": "chart",
          "privacy": "display",
          "transform": "identity",
          "inputs": [
            {
              "name": "main",
              "label": "输入",
              "kind": "table",
              "required": true,
              "multiple": false
            }
          ],
          "outputs": [
            {
              "name": "output",
              "label": "输出",
              "kind": "table",
              "required": false,
              "multiple": true
            }
          ],
          "min_measures": 1,
          "requires_grouped": true,
          "author_only": false,
          "config_version": 1,
          "deprecated": false,
          "deprecated_message": null,
          "replaced_by": null,
          "type": "chart",
          "config_schema": {
            "additionalProperties": false,
            "properties": {
              "chart_type": {
                "default": "bar",
                "enum": [
                  "bar",
                  "line",
                  "pie",
                  "table",
                  "scatter",
                  "heatmap",
                  "funnel",
                  "boxplot",
                  "kpi"
                ],
                "title": "图表类型",
                "type": "string",
                "x-labels": {
                  "bar": "柱状图",
                  "boxplot": "箱线图",
                  "funnel": "漏斗图",
                  "heatmap": "数值热力矩阵（非地图）",
                  "kpi": "指标卡",
                  "line": "折线图",
                  "pie": "饼图",
                  "scatter": "散点图",
                  "table": "表格"
                }
              },
              "axis": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "横轴或分类维度",
                "x-port": "main",
                "x-role": "dimensions",
                "x-widget": "column"
              },
              "secondary_axis": {
                "anyOf": [
                  {
                    "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "纵轴分类维度（仅热力矩阵可选）",
                "x-port": "main",
                "x-role": "dimensions",
                "x-visible-if": {
                  "chart_type": "heatmap"
                },
                "x-widget": "column"
              },
              "measures": {
                "items": {
                  "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                  "type": "string"
                },
                "maxItems": 32,
                "minItems": 1,
                "title": "数值度量（饼图/漏斗图只选一项，散点图至少选两项）",
                "type": "array",
                "x-port": "main",
                "x-role": "measures",
                "x-widget": "columns"
              },
              "title": {
                "anyOf": [
                  {
                    "maxLength": 80,
                    "type": "string"
                  },
                  {
                    "type": "null"
                  }
                ],
                "default": null,
                "title": "图表标题（纯展示）",
                "x-pure-style": true
              },
              "show_legend": {
                "default": true,
                "title": "显示图例",
                "type": "boolean",
                "x-pure-style": true
              },
              "stacked": {
                "default": false,
                "title": "堆叠展示",
                "type": "boolean",
                "x-pure-style": true,
                "x-visible-if": {
                  "chart_type": [
                    "bar",
                    "line"
                  ]
                }
              },
              "smooth": {
                "default": false,
                "title": "平滑曲线",
                "type": "boolean",
                "x-pure-style": true,
                "x-visible-if": {
                  "chart_type": "line"
                }
              },
              "drill_hierarchy": {
                "description": "可选配置多个上游分类维度，支持在图表中逐层下钻与面包屑上卷。",
                "items": {
                  "pattern": "^[a-zA-Z\\u4e00-\\u9fff][a-zA-Z0-9_\\u4e00-\\u9fff]{0,62}$",
                  "type": "string"
                },
                "maxItems": 6,
                "title": "多层级下钻维度（按层级顺序）",
                "type": "array",
                "x-port": "main",
                "x-pure-style": true,
                "x-role": "dimensions",
                "x-widget": "columns"
              }
            },
            "required": [
              "measures"
            ],
            "title": "ChartConfig",
            "type": "object"
          },
          "can_add": true,
          "out_of_core_supported": true
        }
      ],
      "formula_functions": [
        {
          "name": "if",
          "category": "逻辑判断",
          "signature": "if(条件, 成立返回值, 不成立返回值)",
          "return_type": "数值 / 文本",
          "summary": "按条件分支返回不同数值或表达式结果（与 case 等价）",
          "params": [
            {
              "name": "条件",
              "type_label": "比较表达式",
              "description": "例如 价格 > 100 或 is_null(折扣)"
            },
            {
              "name": "成立返回值",
              "type_label": "表达式",
              "description": "条件为真时返回的列或算式"
            },
            {
              "name": "不成立返回值",
              "type_label": "表达式",
              "description": "条件为假或空时返回的列或算式"
            }
          ],
          "example": "if(price > 100, price * 0.9, price)",
          "example_result": "价格大于 100 时返回九折价，否则保留原价"
        },
        {
          "name": "case",
          "category": "逻辑判断",
          "signature": "case(条件, 成立返回值, 不成立返回值)",
          "return_type": "数值 / 文本",
          "summary": "条件分支求值，适合在嵌套多条件判断时使用",
          "params": [
            {
              "name": "条件",
              "type_label": "比较表达式",
              "description": "支持 ==、!=、>、>=、<、<= 及 is_null"
            },
            {
              "name": "成立返回值",
              "type_label": "表达式",
              "description": "条件满足时的返回值"
            },
            {
              "name": "不成立返回值",
              "type_label": "表达式",
              "description": "条件不满足时的回退值，可继续嵌套 case"
            }
          ],
          "example": "case(score >= 90, 1, case(score >= 60, 0.5, 0))",
          "example_result": "90 及以上记 1，60–89 记 0.5，其余记 0"
        },
        {
          "name": "coalesce",
          "category": "空值处理",
          "signature": "coalesce(主值, 备选值)",
          "return_type": "与输入一致",
          "summary": "主值为空（NULL）时返回备选值，否则返回主值",
          "params": [
            {
              "name": "主值",
              "type_label": "列或表达式",
              "description": "优先采用的列或计算结果"
            },
            {
              "name": "备选值",
              "type_label": "列或常量",
              "description": "主值缺失时使用的默认值或替代列"
            }
          ],
          "example": "coalesce(discount_price, list_price)",
          "example_result": "优先取促销价，缺失时回退为标价"
        },
        {
          "name": "is_null",
          "category": "空值处理",
          "signature": "is_null(值)",
          "return_type": "布尔",
          "summary": "判断列值是否为空（NULL），常与 if / case 搭配使用",
          "params": [
            {
              "name": "值",
              "type_label": "列或表达式",
              "description": "待检测是否缺失的字段或表达式"
            }
          ],
          "example": "if(is_null(bonus), 0, bonus)",
          "example_result": "奖金缺失时按 0 处理，否则保留原值"
        },
        {
          "name": "upper",
          "category": "文本处理",
          "signature": "upper(文本列)",
          "return_type": "文本",
          "summary": "将英文字母统一转换为大写，用于规范编码与品牌名",
          "params": [
            {
              "name": "文本列",
              "type_label": "文本",
              "description": "待转大写的文本维度列"
            }
          ],
          "example": "upper(brand_code)",
          "example_result": "将 'ab01' 转为 'AB01'"
        },
        {
          "name": "lower",
          "category": "文本处理",
          "signature": "lower(文本列)",
          "return_type": "文本",
          "summary": "将英文字母统一转换为小写，减少大小写口径分叉",
          "params": [
            {
              "name": "文本列",
              "type_label": "文本",
              "description": "待转小写的文本维度列"
            }
          ],
          "example": "lower(channel)",
          "example_result": "将 'Online' 转为 'online'"
        },
        {
          "name": "length",
          "category": "文本处理",
          "signature": "length(文本列)",
          "return_type": "整数",
          "summary": "计算文本的字符个数（按 Unicode 字符计数，中文计 1）",
          "params": [
            {
              "name": "文本列",
              "type_label": "文本",
              "description": "待统计长度的文本维度列"
            }
          ],
          "example": "length(store_code)",
          "example_result": "返回门店编码字符长度，便于核查异常编码"
        },
        {
          "name": "year",
          "category": "日期提取",
          "signature": "year(日期列)",
          "return_type": "整数",
          "summary": "从日期或日期时间列中提取 4 位公历年份",
          "params": [
            {
              "name": "日期列",
              "type_label": "日期 / 日期时间",
              "description": "需先为日期类型（可用类型转换节点转换）"
            }
          ],
          "example": "year(biz_date)",
          "example_result": "从 2026-04-15 提取年份 2026"
        },
        {
          "name": "month",
          "category": "日期提取",
          "signature": "month(日期列)",
          "return_type": "整数",
          "summary": "从日期或日期时间列中提取月份（1–12）",
          "params": [
            {
              "name": "日期列",
              "type_label": "日期 / 日期时间",
              "description": "需先为日期类型（可用类型转换节点转换）"
            }
          ],
          "example": "month(biz_date)",
          "example_result": "从 2026-04-15 提取月份 4"
        }
      ]
    }
  },
  "listAnalysisProjects": {
    "200": {
      "items": [],
      "can_create": true
    }
  },
  "listAnalysisReports": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-0000-0000-00000000003d",
          "project_id": null,
          "title": "华东月度渠道分析报告",
          "description": "包含实时画布图表与人工审核结论",
          "mode": "dynamic",
          "blocks": [
            {
              "block_id": "intro",
              "block_type": "text",
              "title": "执行摘要",
              "content": "本月渠道增长稳健。",
              "image_file_id": null,
              "image_alt": null,
              "image_caption": null,
              "canvas_id": null,
              "node_id": null,
              "port": "output",
              "parameters": {},
              "metric_column": null,
              "chart_config": {},
              "conclusion_category": null,
              "evidence_note": null
            }
          ],
          "canvas_ids": [],
          "latest_published_version": 0,
          "version": 1,
          "owner_employee_id": "00000000-0000-0000-0000-000000000003",
          "can_edit": true,
          "can_interact": true,
          "can_run": true,
          "can_export": true,
          "can_reshare": false,
          "created_at": "2026-12-28T09:00:00Z",
          "updated_at": "2026-12-28T09:00:00Z"
        }
      ],
      "can_create": true
    }
  },
  "listAnalysisReportSnapshots": {
    "200": {
      "report_id": "00000000-0000-0000-0000-00000000003d",
      "items": []
    }
  },
  "listAnalysisReportTemplates": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-0000-0000-000000000040",
          "project_id": null,
          "name": "月度渠道复盘标准模板",
          "description": "包含执行摘要与渠道汇总图表结构的通用月报模板",
          "mode": "static",
          "blocks": [
            {
              "block_id": "intro",
              "block_type": "text",
              "title": "执行摘要",
              "content": "请补充本月关键亮点。",
              "image_file_id": null,
              "image_alt": null,
              "image_caption": null,
              "canvas_id": null,
              "node_id": null,
              "port": "output",
              "parameters": {},
              "metric_column": null,
              "chart_config": {},
              "conclusion_category": null,
              "evidence_note": null
            }
          ],
          "brand_style": null,
          "version": 1,
          "owner_employee_id": "00000000-0000-0000-0000-000000000003",
          "can_edit": true,
          "created_at": "2026-12-28T09:00:00Z",
          "updated_at": "2026-12-28T09:00:00Z"
        }
      ],
      "can_create": true
    }
  },
  "listAnalysisRuleSets": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-0000-0000-000000000015",
          "project_id": null,
          "name": "渠道名称标准化规则",
          "description": "统一各外部渠道表中的渠道别称",
          "rule_kind": "value_mapping",
          "latest_version": 1,
          "version": 1,
          "owner_employee_id": "00000000-0000-0000-0000-000000000003",
          "can_edit": true,
          "latest_rules_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
          "latest_rules": [
            {
              "rule_id": "brand_tmall",
              "kind": "value_mapping",
              "source": "TMall",
              "sources": null,
              "target": "天猫",
              "pattern": null,
              "replacement": null,
              "operation": null,
              "case_sensitive": false,
              "priority": 10,
              "note": "统一渠道名称大小写"
            }
          ],
          "versions": [],
          "created_at": "2026-12-28T09:00:00Z",
          "updated_at": "2026-12-28T09:00:00Z"
        }
      ],
      "can_create": true
    }
  },
  "listAnalysisScheduleRuns": {
    "200": {
      "schedule_id": "00000000-0000-0000-0000-000000000048",
      "items": [
        {
          "id": "00000000-0000-0000-0000-00000000004c",
          "schedule_id": "00000000-0000-0000-0000-000000000048",
          "idempotency_key": "sched:sample:manual:202612160900",
          "trigger_source": "manual",
          "status": "succeeded",
          "attempt_count": 1,
          "outbox_id": null,
          "result_summary": {
            "node_count": 2
          },
          "draft_report_snapshot": null,
          "reviewed_by_employee_id": null,
          "reviewed_at": null,
          "published_snapshot_version": null,
          "delivered_at": "2026-12-16T09:00:00Z",
          "error_code": null,
          "error_message": null,
          "started_at": "2026-12-16T09:00:00Z",
          "finished_at": "2026-12-16T09:00:00Z",
          "created_at": "2026-12-16T09:00:00Z",
          "deduplicated": false
        }
      ]
    }
  },
  "listAnalysisSchedules": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-0000-0000-000000000048",
          "project_id": "00000000-0000-0000-0000-000000000049",
          "name": "每日销售画布自动刷新",
          "description": "每天早 9 点自动运行销售指标画布",
          "target_kind": "canvas_run",
          "canvas_id": "00000000-0000-0000-0000-000000000047",
          "derived_dataset_id": null,
          "report_id": null,
          "report_template_id": null,
          "trigger_kind": "cron",
          "cron_expr": "0 9 * * *",
          "timezone": "Asia/Shanghai",
          "status": "active",
          "parameters": {},
          "delivery_config": {},
          "owner_account_id": "00000000-0000-0000-0000-00000000004a",
          "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
          "next_run_at": "2026-12-16T09:00:00Z",
          "last_run_at": null,
          "last_run_status": null,
          "version": 1,
          "can_edit": true,
          "created_at": "2026-12-16T09:00:00Z",
          "updated_at": "2026-12-16T09:00:00Z"
        }
      ],
      "can_create": true
    }
  },
  "listAnalysisShareLinkAccessLogs": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-0000-0000-000000000029",
          "share_link_id": "00000000-0000-0000-0000-000000000028",
          "outcome": "allowed",
          "denied_reason": null,
          "is_embed": false,
          "client_ip_hash": "0000000000000000000000000000000000000000000000000000000000000000",
          "referer_origin": null,
          "accessed_at": "2026-12-16T10:00:00Z"
        }
      ]
    }
  },
  "listAnalysisShareLinks": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-0000-0000-000000000028",
          "project_id": null,
          "target_kind": "report_snapshot",
          "target_id": "00000000-0000-0000-0000-000000000032",
          "target_version": 1,
          "title": "Q4 市场价格静态月报",
          "token_prefix": "shr_a1b2",
          "allow_embed": false,
          "frame_ancestors": [],
          "max_views": 100,
          "view_count": 1,
          "expires_at": "2026-12-23T10:00:00Z",
          "revoked_at": null,
          "revoke_reason": null,
          "is_active": true,
          "status": "active",
          "creator_employee_id": "00000000-0000-0000-0000-000000000014",
          "last_accessed_at": "2026-12-16T10:00:00Z",
          "created_at": "2026-12-16T10:00:00Z",
          "updated_at": "2026-12-16T10:00:00Z"
        }
      ],
      "sharing_enabled": false,
      "embed_enabled": false,
      "max_ttl_days": 30
    }
  },
  "listAnalysisSubflows": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-0000-0000-00000000001f",
          "project_id": null,
          "name": "通用清洗与渠道标准化子流程",
          "description": "去空值并套用渠道名称标准化规则",
          "version": 1,
          "input_ports": [
            {
              "name": "in_main",
              "label": "主输入",
              "node_id": "clean_1",
              "port": "main",
              "required": true
            }
          ],
          "output_ports": [
            {
              "name": "out_main",
              "label": "主输出",
              "node_id": "clean_1",
              "port": "main",
              "required": true
            }
          ],
          "parameters": [],
          "definition": {
            "schema_version": 2,
            "nodes": [
              {
                "id": "clean_1",
                "type": "clean",
                "config_version": 1,
                "label": "基础清洗",
                "config": {
                  "operations": []
                }
              }
            ],
            "edges": [],
            "positions": {}
          },
          "rule_versions": {},
          "owner_employee_id": "00000000-0000-0000-0000-000000000003",
          "can_edit": true,
          "created_at": "2026-12-28T09:00:00Z",
          "updated_at": "2026-12-28T09:00:00Z"
        }
      ],
      "can_create": true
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
  "listCanvasVersions": {
    "200": {
      "canvas_id": "00000000-0000-0000-0000-000000000001",
      "current_version": 2,
      "items": [
        {
          "id": "00000000-0000-0000-0000-00000000000b",
          "canvas_id": "00000000-0000-0000-0000-000000000001",
          "version": 2,
          "name": "华东渠道分析画布",
          "note": "升级品牌标准化规则至 v2",
          "is_recipe": false,
          "dataset_ids": [
            "00000000-0000-0000-0000-000000000002"
          ],
          "rule_versions": {
            "00000000-0000-0000-0000-000000000015": [
              2
            ]
          },
          "dataset_versions": null,
          "file_input_versions": null,
          "data_versions_recorded": false,
          "plan_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
          "restored_from_version": null,
          "created_by": "00000000-0000-0000-0000-000000000003",
          "created_at": "2026-12-28T09:00:00Z",
          "is_current": true
        }
      ],
      "live_dataset_versions": {},
      "live_file_input_versions": {},
      "dataset_names": {}
    }
  },
  "listDataSources": {
    "200": {
      "items": [
        {
          "id": "00000000-0000-4000-8000-000000000901",
          "code": "sales_dw",
          "name": "销售业务数仓（只读）",
          "description": "用于分析订单与回款数据",
          "db_kind": "postgresql",
          "host": "10.0.10.21",
          "port": 5432,
          "database_name": "sales_analytics",
          "schema_name": "public",
          "username": "analytics_ro",
          "password_masked": "••••••••9012",
          "password_last4": "9012",
          "ssl_mode": "prefer",
          "allowed_tables": [
            "monthly_sales_metrics",
            "employee_targets"
          ],
          "connector_config": {},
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
            "code": "data_source:manage",
            "title": "管理业务数据源与测试连接"
          },
          {
            "code": "data_source:read",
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
            "ai_requests_per_user_per_minute": 10,
            "max_analysis_projects": 50,
            "max_analysis_concurrent_runs": 6,
            "max_analysis_schedules": 20,
            "max_analysis_share_links": 20,
            "analysis_history_retention_days": 90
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
  "listStandaloneGovernanceAssets": {
    "200": {
      "items": [
        {
          "asset_type": "dashboard",
          "asset_id": "00000000-0000-4000-8000-000000000401",
          "name": "华东渠道经营全景仪表盘",
          "version": 2,
          "owner_employee_id": "00000000-0000-4000-8000-000000000301",
          "owner_display_name": "员工甲一",
          "owner_active": true,
          "share_or_policy_count": 1,
          "updated_at": "2026-12-18T10:00:00Z"
        }
      ],
      "total": 1
    }
  },
  "listStandaloneGovernanceDatasets": {
    "200": {
      "items": [
        {
          "asset_type": "file_dataset",
          "asset_id": "00000000-0000-4000-8000-000000000501",
          "name": "华东门店历史台账",
          "version": 2,
          "owner_employee_id": "00000000-0000-4000-8000-000000000301",
          "owner_display_name": "员工甲一",
          "owner_active": true,
          "share_or_policy_count": 1,
          "updated_at": "2026-12-18T10:00:00Z"
        }
      ],
      "total": 1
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
  "pauseAnalysisAutonomousTask": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000004d",
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "project_id": "00000000-0000-0000-0000-000000000049",
      "goal": "排查近三月各品牌销售额异常波动",
      "mode": "autonomous",
      "status": "running",
      "max_steps": 6,
      "used_steps": 1,
      "remaining_steps": 5,
      "token_budget": 20000,
      "used_tokens": 680,
      "remaining_tokens": 19320,
      "actual_cost_cny": null,
      "estimated_cost_micro_usd": 2040,
      "tokens_is_estimated": true,
      "nodes_executed": false,
      "model_access_level_ceiling": "summary",
      "working_plan_json": {
        "schema_version": 2,
        "nodes": [],
        "edges": []
      },
      "base_canvas_version": 1,
      "branch_anchor_node_id": null,
      "branch_anchor_port": null,
      "source_task_id": null,
      "findings": [],
      "applied_to_draft": false,
      "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
      "version": 2,
      "steps": [
        {
          "id": "00000000-0000-0000-0000-00000000004f",
          "task_id": "00000000-0000-0000-0000-00000000004d",
          "step_no": 1,
          "action_kind": "add_summary",
          "status": "completed",
          "summary": "已在工作副本配置汇总节点 auto_agg_s1（按品牌汇总销售额）",
          "plan_before_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "plan_after_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "evidence_json": {
            "action_kind": "add_summary",
            "decision_source": "model",
            "model_id": "00000000-0000-0000-0000-000000000050",
            "model_name": "deepseek-chat",
            "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
            "ai_run_id": "00000000-0000-0000-0000-000000000051",
            "nodes_executed": false,
            "tokens_accounting_mode": "estimated"
          },
          "tokens_used": 680,
          "input_tokens": 0,
          "output_tokens": 0,
          "actual_cost_cny": null,
          "tokens_is_estimated": true,
          "nodes_executed": false,
          "execution_status": null,
          "execution_run_id": null,
          "execution_summary": null,
          "decision_source": "model",
          "model_id": "00000000-0000-0000-0000-000000000050",
          "model_name": "deepseek-chat",
          "effective_model_access_level": null,
          "data_scope_kind": null,
          "sample_limitation": null,
          "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
          "ai_run_id": "00000000-0000-0000-0000-000000000051",
          "created_at": "2026-12-16T09:00:00Z"
        }
      ],
      "created_at": "2026-12-16T09:00:00Z",
      "updated_at": "2026-12-16T09:00:00Z",
      "finished_at": null
    }
  },
  "pauseAnalysisSchedule": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000048",
      "project_id": "00000000-0000-0000-0000-000000000049",
      "name": "每日销售画布自动刷新",
      "description": "每天早 9 点自动运行销售指标画布",
      "target_kind": "canvas_run",
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "derived_dataset_id": null,
      "report_id": null,
      "report_template_id": null,
      "trigger_kind": "cron",
      "cron_expr": "0 9 * * *",
      "timezone": "Asia/Shanghai",
      "status": "active",
      "parameters": {},
      "delivery_config": {},
      "owner_account_id": "00000000-0000-0000-0000-00000000004a",
      "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
      "next_run_at": "2026-12-16T09:00:00Z",
      "last_run_at": null,
      "last_run_status": null,
      "version": 1,
      "can_edit": true,
      "created_at": "2026-12-16T09:00:00Z",
      "updated_at": "2026-12-16T09:00:00Z"
    }
  },
  "previewAnalysisDraft": {
    "200": {
      "nodes": [],
      "status": null,
      "candidate": true
    }
  },
  "previewCanvasThreeWayMerge": {
    "200": {
      "canvas_id": "00000000-0000-0000-0000-00000000000a",
      "base_version": 1,
      "server_version": 2,
      "can_auto_merge": true,
      "conflicts": [],
      "merged_name": "华东价格分析",
      "merged_definition": {
        "schema_version": 2,
        "nodes": [],
        "edges": []
      },
      "merged_parameters": [],
      "summary": {
        "added_nodes": 1,
        "updated_nodes": 0,
        "removed_nodes": 0,
        "added_edges": 0,
        "updated_edges": 0,
        "removed_edges": 0,
        "conflict_count": 0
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
  "proposeAnalysisDashboard": {
    "200": {
      "auto_saved": false,
      "suggested_name": "渠道经营全景看板草案",
      "suggested_description": "模型基于获准画布节点结构生成的 12 列看板草案，请人工核对后显式保存",
      "rationale": "按指标总览在上、趋势与明细在下的顺序排布",
      "layout": {
        "columns": 12,
        "widgets": []
      },
      "global_filters": [],
      "widget_reasons": {},
      "sources": [
        {
          "canvas_id": "00000000-0000-0000-0000-000000000001",
          "canvas_name": "华东渠道分析画布",
          "canvas_version": 1,
          "candidate_node_count": 2
        }
      ],
      "model_name": "deepseek-chat",
      "provider_code": "deepseek",
      "attempt": "primary",
      "effective_model_access_level": "schema",
      "input_tokens": 320,
      "output_tokens": 180,
      "cost_cny": "0.001200",
      "latency_ms": 420
    }
  },
  "publishAnalysisRuleVersion": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000015",
      "version": 1,
      "latest_version": 1,
      "rules_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
  },
  "publishAnalysisStaticReport": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000003e",
      "report_id": "00000000-0000-0000-0000-00000000003d",
      "publish_version": 1,
      "publish_note": "月度结账封版发布",
      "title": "华东月度渠道分析报告",
      "snapshot_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "published_by_account_id": "00000000-0000-0000-0000-000000000004",
      "published_by_employee_id": "00000000-0000-0000-0000-000000000003",
      "published_at": "2026-12-28T09:00:00Z",
      "brand_style": null,
      "frozen_blocks": [],
      "evidence": {}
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
  "purgeAnalysisCanvasCache": {
    "200": {
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "purged_count": 1,
      "released_file_count": 1
    }
  },
  "queryAnalysisDashboardData": {
    "200": {
      "dashboard_id": "00000000-0000-0000-0000-000000000033",
      "dashboard_version": 1,
      "executed_at": "2026-12-28T09:00:00Z",
      "applied_filters": {},
      "widgets": []
    }
  },
  "recommendAnalysisRuleMappings": {
    "200": {
      "run_id": "00000000-0000-0000-0000-000000000016",
      "dataset_id": "00000000-0000-0000-0000-000000000002",
      "column": "brand",
      "requires_human_review": true,
      "effective_model_access_level": "sample",
      "used_model_name": "qwen-plus",
      "used_attempt": "primary",
      "sampled_distinct_count": 3,
      "truncated": false,
      "sample_limitation": "仅基于获准脱敏唯一列值样本（3 项 / 全部 3 项）生成候选映射；所有推荐结果仅供人工核对勾选，确认保存或发布前不会自动生效。",
      "candidates": [
        {
          "candidate_id": "cand_1",
          "sources": [
            "HUAWEI",
            "华为技术"
          ],
          "target": "华为",
          "case_sensitive": false,
          "confidence": "high",
          "rationale": "同品牌中英文及全称变体统一为简称",
          "sample_count": 12
        }
      ]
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
  "refreshAnalysisDerivedDataset": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000029",
      "version": 1,
      "snapshot_id": "00000000-0000-0000-0000-00000000002a",
      "snapshot_version": 1,
      "source_canvas_id": "00000000-0000-0000-0000-000000000001",
      "source_canvas_version": 2,
      "source_node_id": "summary_1",
      "source_port": "output",
      "row_count": 128,
      "source_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "columns": {
        "channel": "dimension",
        "revenue": "measure"
      },
      "refresh_mode": "manual"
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
  "renderAnalysisDynamicReport": {
    "200": {
      "report_id": "00000000-0000-0000-0000-00000000003d",
      "report_version": 1,
      "title": "华东月度渠道分析报告",
      "mode": "dynamic",
      "rendered_at": "2026-12-28T09:00:00Z",
      "brand_style": null,
      "blocks": []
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
  "replaceAnalysisDatasetPolicies": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000001"
    }
  },
  "replaceAnalysisInternalShares": {
    "200": {
      "asset_type": "dashboard",
      "asset_id": "00000000-0000-4000-8000-000000000401",
      "asset_name": "华东渠道经营全景仪表盘",
      "asset_version": 3,
      "my_capabilities": {
        "can_view": true,
        "can_interact": true,
        "can_run": true,
        "can_edit": true,
        "can_export": true,
        "can_reshare": true,
        "is_owner": true,
        "via_manage_permission": false,
        "can_manage_all_entries": true
      },
      "items": []
    }
  },
  "replaceAnalysisProjectMembers": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000001",
      "version": 1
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
  "resumeAnalysisAutonomousTask": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000004d",
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "project_id": "00000000-0000-0000-0000-000000000049",
      "goal": "排查近三月各品牌销售额异常波动",
      "mode": "autonomous",
      "status": "running",
      "max_steps": 6,
      "used_steps": 1,
      "remaining_steps": 5,
      "token_budget": 20000,
      "used_tokens": 680,
      "remaining_tokens": 19320,
      "actual_cost_cny": null,
      "estimated_cost_micro_usd": 2040,
      "tokens_is_estimated": true,
      "nodes_executed": false,
      "model_access_level_ceiling": "summary",
      "working_plan_json": {
        "schema_version": 2,
        "nodes": [],
        "edges": []
      },
      "base_canvas_version": 1,
      "branch_anchor_node_id": null,
      "branch_anchor_port": null,
      "source_task_id": null,
      "findings": [],
      "applied_to_draft": false,
      "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
      "version": 2,
      "steps": [
        {
          "id": "00000000-0000-0000-0000-00000000004f",
          "task_id": "00000000-0000-0000-0000-00000000004d",
          "step_no": 1,
          "action_kind": "add_summary",
          "status": "completed",
          "summary": "已在工作副本配置汇总节点 auto_agg_s1（按品牌汇总销售额）",
          "plan_before_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "plan_after_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "evidence_json": {
            "action_kind": "add_summary",
            "decision_source": "model",
            "model_id": "00000000-0000-0000-0000-000000000050",
            "model_name": "deepseek-chat",
            "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
            "ai_run_id": "00000000-0000-0000-0000-000000000051",
            "nodes_executed": false,
            "tokens_accounting_mode": "estimated"
          },
          "tokens_used": 680,
          "input_tokens": 0,
          "output_tokens": 0,
          "actual_cost_cny": null,
          "tokens_is_estimated": true,
          "nodes_executed": false,
          "execution_status": null,
          "execution_run_id": null,
          "execution_summary": null,
          "decision_source": "model",
          "model_id": "00000000-0000-0000-0000-000000000050",
          "model_name": "deepseek-chat",
          "effective_model_access_level": null,
          "data_scope_kind": null,
          "sample_limitation": null,
          "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
          "ai_run_id": "00000000-0000-0000-0000-000000000051",
          "created_at": "2026-12-16T09:00:00Z"
        }
      ],
      "created_at": "2026-12-16T09:00:00Z",
      "updated_at": "2026-12-16T09:00:00Z",
      "finished_at": null
    }
  },
  "resumeAnalysisSchedule": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000048",
      "project_id": "00000000-0000-0000-0000-000000000049",
      "name": "每日销售画布自动刷新",
      "description": "每天早 9 点自动运行销售指标画布",
      "target_kind": "canvas_run",
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "derived_dataset_id": null,
      "report_id": null,
      "report_template_id": null,
      "trigger_kind": "cron",
      "cron_expr": "0 9 * * *",
      "timezone": "Asia/Shanghai",
      "status": "active",
      "parameters": {},
      "delivery_config": {},
      "owner_account_id": "00000000-0000-0000-0000-00000000004a",
      "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
      "next_run_at": "2026-12-16T09:00:00Z",
      "last_run_at": null,
      "last_run_status": null,
      "version": 1,
      "can_edit": true,
      "created_at": "2026-12-16T09:00:00Z",
      "updated_at": "2026-12-16T09:00:00Z"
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
  "reviewAnalysisProposal": {
    "200": {
      "proposal_id": "00000000-0000-0000-0000-000000000001",
      "state": "expired",
      "candidate": null,
      "operation_count": 2,
      "output_count": 0,
      "column_count": 0,
      "stale": false,
      "stale_reason": null,
      "plan_revision": null,
      "source_versions": {},
      "effective_model_access_level": null,
      "used_model_id": null,
      "field_bindings": [],
      "fact_citations": []
    }
  },
  "reviewAnalysisScheduleRun": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000004c",
      "schedule_id": "00000000-0000-0000-0000-000000000048",
      "idempotency_key": "sched:sample:manual:202612160900",
      "trigger_source": "manual",
      "status": "succeeded",
      "attempt_count": 1,
      "outbox_id": null,
      "result_summary": {
        "node_count": 2
      },
      "draft_report_snapshot": null,
      "reviewed_by_employee_id": null,
      "reviewed_at": null,
      "published_snapshot_version": null,
      "delivered_at": "2026-12-16T09:00:00Z",
      "error_code": null,
      "error_message": null,
      "started_at": "2026-12-16T09:00:00Z",
      "finished_at": "2026-12-16T09:00:00Z",
      "created_at": "2026-12-16T09:00:00Z",
      "deduplicated": false
    }
  },
  "revokeAnalysisShareLink": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000028",
      "project_id": null,
      "target_kind": "report_snapshot",
      "target_id": "00000000-0000-0000-0000-000000000032",
      "target_version": 1,
      "title": "Q4 市场价格静态月报",
      "token_prefix": "shr_a1b2",
      "allow_embed": false,
      "frame_ancestors": [],
      "max_views": 100,
      "view_count": 1,
      "expires_at": "2026-12-23T10:00:00Z",
      "revoked_at": null,
      "revoke_reason": null,
      "is_active": true,
      "status": "active",
      "creator_employee_id": "00000000-0000-0000-0000-000000000014",
      "last_accessed_at": "2026-12-16T10:00:00Z",
      "created_at": "2026-12-16T10:00:00Z",
      "updated_at": "2026-12-16T10:00:00Z"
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
  "rollbackCanvasVersion": {
    "200": {
      "canvas_id": "00000000-0000-0000-0000-000000000001",
      "from_version": 2,
      "new_version": 3,
      "restored_from_version": 1,
      "cleared_python_confirmations": false,
      "plan_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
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
  "saveAnalysisDraft": {
    "200": {
      "draft": null,
      "revision": null,
      "conflict": false,
      "unavailable": false
    }
  },
  "saveAnalysisReportAsTemplate": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000040",
      "version": 1
    }
  },
  "startAnalysisAutonomousTask": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000004d",
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "project_id": "00000000-0000-0000-0000-000000000049",
      "goal": "排查近三月各品牌销售额异常波动",
      "mode": "autonomous",
      "status": "running",
      "max_steps": 6,
      "used_steps": 1,
      "remaining_steps": 5,
      "token_budget": 20000,
      "used_tokens": 680,
      "remaining_tokens": 19320,
      "actual_cost_cny": null,
      "estimated_cost_micro_usd": 2040,
      "tokens_is_estimated": true,
      "nodes_executed": false,
      "model_access_level_ceiling": "summary",
      "working_plan_json": {
        "schema_version": 2,
        "nodes": [],
        "edges": []
      },
      "base_canvas_version": 1,
      "branch_anchor_node_id": null,
      "branch_anchor_port": null,
      "source_task_id": null,
      "findings": [],
      "applied_to_draft": false,
      "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
      "version": 2,
      "steps": [
        {
          "id": "00000000-0000-0000-0000-00000000004f",
          "task_id": "00000000-0000-0000-0000-00000000004d",
          "step_no": 1,
          "action_kind": "add_summary",
          "status": "completed",
          "summary": "已在工作副本配置汇总节点 auto_agg_s1（按品牌汇总销售额）",
          "plan_before_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "plan_after_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "evidence_json": {
            "action_kind": "add_summary",
            "decision_source": "model",
            "model_id": "00000000-0000-0000-0000-000000000050",
            "model_name": "deepseek-chat",
            "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
            "ai_run_id": "00000000-0000-0000-0000-000000000051",
            "nodes_executed": false,
            "tokens_accounting_mode": "estimated"
          },
          "tokens_used": 680,
          "input_tokens": 0,
          "output_tokens": 0,
          "actual_cost_cny": null,
          "tokens_is_estimated": true,
          "nodes_executed": false,
          "execution_status": null,
          "execution_run_id": null,
          "execution_summary": null,
          "decision_source": "model",
          "model_id": "00000000-0000-0000-0000-000000000050",
          "model_name": "deepseek-chat",
          "effective_model_access_level": null,
          "data_scope_kind": null,
          "sample_limitation": null,
          "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
          "ai_run_id": "00000000-0000-0000-0000-000000000051",
          "created_at": "2026-12-16T09:00:00Z"
        }
      ],
      "created_at": "2026-12-16T09:00:00Z",
      "updated_at": "2026-12-16T09:00:00Z",
      "finished_at": null
    }
  },
  "stepAnalysisAutonomousTask": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000004d",
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "project_id": "00000000-0000-0000-0000-000000000049",
      "goal": "排查近三月各品牌销售额异常波动",
      "mode": "autonomous",
      "status": "running",
      "max_steps": 6,
      "used_steps": 1,
      "remaining_steps": 5,
      "token_budget": 20000,
      "used_tokens": 680,
      "remaining_tokens": 19320,
      "actual_cost_cny": null,
      "estimated_cost_micro_usd": 2040,
      "tokens_is_estimated": true,
      "nodes_executed": false,
      "model_access_level_ceiling": "summary",
      "working_plan_json": {
        "schema_version": 2,
        "nodes": [],
        "edges": []
      },
      "base_canvas_version": 1,
      "branch_anchor_node_id": null,
      "branch_anchor_port": null,
      "source_task_id": null,
      "findings": [],
      "applied_to_draft": false,
      "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
      "version": 2,
      "steps": [
        {
          "id": "00000000-0000-0000-0000-00000000004f",
          "task_id": "00000000-0000-0000-0000-00000000004d",
          "step_no": 1,
          "action_kind": "add_summary",
          "status": "completed",
          "summary": "已在工作副本配置汇总节点 auto_agg_s1（按品牌汇总销售额）",
          "plan_before_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "plan_after_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "evidence_json": {
            "action_kind": "add_summary",
            "decision_source": "model",
            "model_id": "00000000-0000-0000-0000-000000000050",
            "model_name": "deepseek-chat",
            "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
            "ai_run_id": "00000000-0000-0000-0000-000000000051",
            "nodes_executed": false,
            "tokens_accounting_mode": "estimated"
          },
          "tokens_used": 680,
          "input_tokens": 0,
          "output_tokens": 0,
          "actual_cost_cny": null,
          "tokens_is_estimated": true,
          "nodes_executed": false,
          "execution_status": null,
          "execution_run_id": null,
          "execution_summary": null,
          "decision_source": "model",
          "model_id": "00000000-0000-0000-0000-000000000050",
          "model_name": "deepseek-chat",
          "effective_model_access_level": null,
          "data_scope_kind": null,
          "sample_limitation": null,
          "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
          "ai_run_id": "00000000-0000-0000-0000-000000000051",
          "created_at": "2026-12-16T09:00:00Z"
        }
      ],
      "created_at": "2026-12-16T09:00:00Z",
      "updated_at": "2026-12-16T09:00:00Z",
      "finished_at": null
    }
  },
  "stopAnalysisAutonomousTask": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000004d",
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "project_id": "00000000-0000-0000-0000-000000000049",
      "goal": "排查近三月各品牌销售额异常波动",
      "mode": "autonomous",
      "status": "running",
      "max_steps": 6,
      "used_steps": 1,
      "remaining_steps": 5,
      "token_budget": 20000,
      "used_tokens": 680,
      "remaining_tokens": 19320,
      "actual_cost_cny": null,
      "estimated_cost_micro_usd": 2040,
      "tokens_is_estimated": true,
      "nodes_executed": false,
      "model_access_level_ceiling": "summary",
      "working_plan_json": {
        "schema_version": 2,
        "nodes": [],
        "edges": []
      },
      "base_canvas_version": 1,
      "branch_anchor_node_id": null,
      "branch_anchor_port": null,
      "source_task_id": null,
      "findings": [],
      "applied_to_draft": false,
      "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
      "version": 2,
      "steps": [
        {
          "id": "00000000-0000-0000-0000-00000000004f",
          "task_id": "00000000-0000-0000-0000-00000000004d",
          "step_no": 1,
          "action_kind": "add_summary",
          "status": "completed",
          "summary": "已在工作副本配置汇总节点 auto_agg_s1（按品牌汇总销售额）",
          "plan_before_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "plan_after_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "evidence_json": {
            "action_kind": "add_summary",
            "decision_source": "model",
            "model_id": "00000000-0000-0000-0000-000000000050",
            "model_name": "deepseek-chat",
            "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
            "ai_run_id": "00000000-0000-0000-0000-000000000051",
            "nodes_executed": false,
            "tokens_accounting_mode": "estimated"
          },
          "tokens_used": 680,
          "input_tokens": 0,
          "output_tokens": 0,
          "actual_cost_cny": null,
          "tokens_is_estimated": true,
          "nodes_executed": false,
          "execution_status": null,
          "execution_run_id": null,
          "execution_summary": null,
          "decision_source": "model",
          "model_id": "00000000-0000-0000-0000-000000000050",
          "model_name": "deepseek-chat",
          "effective_model_access_level": null,
          "data_scope_kind": null,
          "sample_limitation": null,
          "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
          "ai_run_id": "00000000-0000-0000-0000-000000000051",
          "created_at": "2026-12-16T09:00:00Z"
        }
      ],
      "created_at": "2026-12-16T09:00:00Z",
      "updated_at": "2026-12-16T09:00:00Z",
      "finished_at": null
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
  "streamAnalysisAutonomousTask": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000004d",
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "project_id": "00000000-0000-0000-0000-000000000049",
      "goal": "排查近三月各品牌销售额异常波动",
      "mode": "autonomous",
      "status": "running",
      "max_steps": 6,
      "used_steps": 1,
      "remaining_steps": 5,
      "token_budget": 20000,
      "used_tokens": 680,
      "remaining_tokens": 19320,
      "actual_cost_cny": null,
      "estimated_cost_micro_usd": 2040,
      "tokens_is_estimated": true,
      "nodes_executed": false,
      "model_access_level_ceiling": "summary",
      "working_plan_json": {
        "schema_version": 2,
        "nodes": [],
        "edges": []
      },
      "base_canvas_version": 1,
      "branch_anchor_node_id": null,
      "branch_anchor_port": null,
      "source_task_id": null,
      "findings": [],
      "applied_to_draft": false,
      "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
      "version": 2,
      "steps": [
        {
          "id": "00000000-0000-0000-0000-00000000004f",
          "task_id": "00000000-0000-0000-0000-00000000004d",
          "step_no": 1,
          "action_kind": "add_summary",
          "status": "completed",
          "summary": "已在工作副本配置汇总节点 auto_agg_s1（按品牌汇总销售额）",
          "plan_before_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "plan_after_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "evidence_json": {
            "action_kind": "add_summary",
            "decision_source": "model",
            "model_id": "00000000-0000-0000-0000-000000000050",
            "model_name": "deepseek-chat",
            "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
            "ai_run_id": "00000000-0000-0000-0000-000000000051",
            "nodes_executed": false,
            "tokens_accounting_mode": "estimated"
          },
          "tokens_used": 680,
          "input_tokens": 0,
          "output_tokens": 0,
          "actual_cost_cny": null,
          "tokens_is_estimated": true,
          "nodes_executed": false,
          "execution_status": null,
          "execution_run_id": null,
          "execution_summary": null,
          "decision_source": "model",
          "model_id": "00000000-0000-0000-0000-000000000050",
          "model_name": "deepseek-chat",
          "effective_model_access_level": null,
          "data_scope_kind": null,
          "sample_limitation": null,
          "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
          "ai_run_id": "00000000-0000-0000-0000-000000000051",
          "created_at": "2026-12-16T09:00:00Z"
        }
      ],
      "created_at": "2026-12-16T09:00:00Z",
      "updated_at": "2026-12-16T09:00:00Z",
      "finished_at": null
    }
  },
  "streamAnalysisChat": {
    "200": "data: {\"type\":\"data-analysis-progress\",\"data\":{\"stage\":\"reading\"}}\n\ndata: [DONE]\n\n",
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
      "code": "AI_CONVERSATION_BUSY",
      "message": "该会话已有回复正在进行中",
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
  "transferStandaloneAssetOwner": {
    "200": {
      "asset_type": "dashboard",
      "asset_id": "00000000-0000-4000-8000-000000000401",
      "name": "华东渠道经营全景仪表盘",
      "previous_owner_employee_id": "00000000-0000-4000-8000-000000000301",
      "new_owner_employee_id": "00000000-0000-4000-8000-000000000302",
      "version": 3,
      "transferred_at": "2026-12-18T10:05:00Z"
    }
  },
  "transferStandaloneDatasetOwner": {
    "200": {
      "asset_type": "file_dataset",
      "asset_id": "00000000-0000-4000-8000-000000000501",
      "name": "华东门店历史台账",
      "previous_owner_employee_id": "00000000-0000-4000-8000-000000000301",
      "new_owner_employee_id": "00000000-0000-4000-8000-000000000302",
      "version": 3,
      "transferred_at": "2026-12-18T10:05:00Z"
    }
  },
  "triggerAnalysisSchedule": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000004c",
      "schedule_id": "00000000-0000-0000-0000-000000000048",
      "idempotency_key": "sched:sample:manual:202612160900",
      "trigger_source": "manual",
      "status": "succeeded",
      "attempt_count": 1,
      "outbox_id": null,
      "result_summary": {
        "node_count": 2
      },
      "draft_report_snapshot": null,
      "reviewed_by_employee_id": null,
      "reviewed_at": null,
      "published_snapshot_version": null,
      "delivered_at": "2026-12-16T09:00:00Z",
      "error_code": null,
      "error_message": null,
      "started_at": "2026-12-16T09:00:00Z",
      "finished_at": "2026-12-16T09:00:00Z",
      "created_at": "2026-12-16T09:00:00Z",
      "deduplicated": false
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
  "undoAnalysisAutonomousStep": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000004d",
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "project_id": "00000000-0000-0000-0000-000000000049",
      "goal": "排查近三月各品牌销售额异常波动",
      "mode": "autonomous",
      "status": "running",
      "max_steps": 6,
      "used_steps": 1,
      "remaining_steps": 5,
      "token_budget": 20000,
      "used_tokens": 680,
      "remaining_tokens": 19320,
      "actual_cost_cny": null,
      "estimated_cost_micro_usd": 2040,
      "tokens_is_estimated": true,
      "nodes_executed": false,
      "model_access_level_ceiling": "summary",
      "working_plan_json": {
        "schema_version": 2,
        "nodes": [],
        "edges": []
      },
      "base_canvas_version": 1,
      "branch_anchor_node_id": null,
      "branch_anchor_port": null,
      "source_task_id": null,
      "findings": [],
      "applied_to_draft": false,
      "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
      "version": 2,
      "steps": [
        {
          "id": "00000000-0000-0000-0000-00000000004f",
          "task_id": "00000000-0000-0000-0000-00000000004d",
          "step_no": 1,
          "action_kind": "add_summary",
          "status": "completed",
          "summary": "已在工作副本配置汇总节点 auto_agg_s1（按品牌汇总销售额）",
          "plan_before_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "plan_after_json": {
            "schema_version": 2,
            "nodes": [],
            "edges": []
          },
          "evidence_json": {
            "action_kind": "add_summary",
            "decision_source": "model",
            "model_id": "00000000-0000-0000-0000-000000000050",
            "model_name": "deepseek-chat",
            "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
            "ai_run_id": "00000000-0000-0000-0000-000000000051",
            "nodes_executed": false,
            "tokens_accounting_mode": "estimated"
          },
          "tokens_used": 680,
          "input_tokens": 0,
          "output_tokens": 0,
          "actual_cost_cny": null,
          "tokens_is_estimated": true,
          "nodes_executed": false,
          "execution_status": null,
          "execution_run_id": null,
          "execution_summary": null,
          "decision_source": "model",
          "model_id": "00000000-0000-0000-0000-000000000050",
          "model_name": "deepseek-chat",
          "effective_model_access_level": null,
          "data_scope_kind": null,
          "sample_limitation": null,
          "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
          "ai_run_id": "00000000-0000-0000-0000-000000000051",
          "created_at": "2026-12-16T09:00:00Z"
        }
      ],
      "created_at": "2026-12-16T09:00:00Z",
      "updated_at": "2026-12-16T09:00:00Z",
      "finished_at": null
    }
  },
  "updateAnalysisDashboard": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000033",
      "version": 1
    }
  },
  "updateAnalysisNodeComment": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000001",
      "canvas_id": "00000000-0000-4000-8000-000000000002",
      "node_id": "root",
      "author_employee_id": "00000000-0000-4000-8000-000000000003",
      "author_name": "张三",
      "body": "请核对华东一城去重口径",
      "resolved": false,
      "resolved_at": null,
      "resolved_by_employee_id": null,
      "resolved_by_name": null,
      "can_resolve": true,
      "can_delete": true,
      "created_at": "2026-12-15T00:00:00Z",
      "updated_at": "2026-12-15T00:00:00Z"
    }
  },
  "updateAnalysisProject": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000001",
      "version": 1
    }
  },
  "updateAnalysisReport": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000003d",
      "version": 1
    }
  },
  "updateAnalysisReportBrandSettings": {
    "200": {
      "header_title": "经营分析中心",
      "header_subtitle": "月度数据复盘报告",
      "footer_text": "内部数据报告 · 仅供授权人员查阅",
      "accent_color": "#1D4ED8",
      "header_bg_color": "#F8FAFC",
      "theme_preset": "classic",
      "logo_file_id": null,
      "version": 1,
      "can_edit": true,
      "updated_at": "2026-12-28T09:00:00Z"
    }
  },
  "updateAnalysisReportTemplate": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000040",
      "version": 1
    }
  },
  "updateAnalysisSchedule": {
    "200": {
      "id": "00000000-0000-0000-0000-000000000048",
      "project_id": "00000000-0000-0000-0000-000000000049",
      "name": "每日销售画布自动刷新",
      "description": "每天早 9 点自动运行销售指标画布",
      "target_kind": "canvas_run",
      "canvas_id": "00000000-0000-0000-0000-000000000047",
      "derived_dataset_id": null,
      "report_id": null,
      "report_template_id": null,
      "trigger_kind": "cron",
      "cron_expr": "0 9 * * *",
      "timezone": "Asia/Shanghai",
      "status": "active",
      "parameters": {},
      "delivery_config": {},
      "owner_account_id": "00000000-0000-0000-0000-00000000004a",
      "owner_employee_id": "00000000-0000-0000-0000-00000000004b",
      "next_run_at": "2026-12-16T09:00:00Z",
      "last_run_at": null,
      "last_run_status": null,
      "version": 1,
      "can_edit": true,
      "created_at": "2026-12-16T09:00:00Z",
      "updated_at": "2026-12-16T09:00:00Z"
    }
  },
  "updateAnalysisSubflow": {
    "200": {
      "id": "00000000-0000-0000-0000-00000000001f",
      "version": 1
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
  "updateDataSource": {
    "200": {
      "id": "00000000-0000-4000-8000-000000000901",
      "code": "sales_dw",
      "name": "销售业务数仓（只读）",
      "description": "用于分析订单与回款数据",
      "db_kind": "postgresql",
      "host": "10.0.10.21",
      "port": 5432,
      "database_name": "sales_analytics",
      "schema_name": "public",
      "username": "analytics_ro",
      "password_masked": "••••••••9012",
      "password_last4": "9012",
      "ssl_mode": "prefer",
      "allowed_tables": [
        "monthly_sales_metrics",
        "employee_targets"
      ],
      "connector_config": {},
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
        "ai_requests_per_user_per_minute": 10,
        "max_analysis_projects": 50,
        "max_analysis_concurrent_runs": 6,
        "max_analysis_schedules": 20,
        "max_analysis_share_links": 20,
        "analysis_history_retention_days": 90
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
        "ai_requests_per_user_per_minute": 10,
        "max_analysis_projects": 50,
        "max_analysis_concurrent_runs": 6,
        "max_analysis_schedules": 20,
        "max_analysis_share_links": 20,
        "analysis_history_retention_days": 90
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
  "updateTenantAiBudgetSettings": {
    "200": {
      "user_monthly_budget_cny": "50.00",
      "budget_warn_percent": 80,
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
  "updateTenantAiModelTierGrants": {
    "200": {
      "config_version": 2,
      "allowed_model_access_levels": [
        "none",
        "schema",
        "summary"
      ],
      "grants": {
        "00000000-0000-4000-8000-000000000601": "summary"
      },
      "corrupted": false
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
  "uploadAnalysisReportImage": {
    "200": {
      "file_id": "00000000-0000-0000-0000-00000000003f",
      "original_name": "trend_chart.png",
      "extension": "png",
      "mime_type": "image/png",
      "size_bytes": 24576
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
  },
  "validateAnalysisDraft": {
    "200": {
      "nodes": [],
      "status": null,
      "issues": [],
      "sql_pending": []
    }
  },
  "verifyAnalysisExport": {
    "200": {
      "export_id": "00000000-0000-4000-8000-000000000001",
      "verified": true,
      "status": "verified",
      "reason": "从当前源数据重算复核通过：行数、结果规范化哈希与核心数值指标均与导出证据完全一致",
      "hash_matched": true,
      "row_count_matched": true,
      "metrics_matched": true,
      "expected_row_count": 3,
      "recomputed_row_count": 3,
      "expected_result_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "recomputed_result_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "verified_at": "2026-12-15T00:00:00Z"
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
  "cancelAnalysisPlan": {
    "404": http.post("*/api/v1/tenant/ai/analysis/conversations/:conversation_id/plans/:plan_id/cancel", () => HttpResponse.json(responseExamples["cancelAnalysisPlan"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/ai/analysis/conversations/:conversation_id/plans/:plan_id/cancel", () => HttpResponse.json(responseExamples["cancelAnalysisPlan"]["409"], { status: 409 })),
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
  "deleteAnalysisConversation": {
    "404": http.delete("*/api/v1/tenant/ai/analysis/conversations/:conversation_id", () => HttpResponse.json(responseExamples["deleteAnalysisConversation"]["404"], { status: 404 })),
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
  "downloadAnalysisExport": {
    "401": http.get("*/api/v1/tenant/analysis/exports/:export_id/download", () => HttpResponse.json(responseExamples["downloadAnalysisExport"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/analysis/exports/:export_id/download", () => HttpResponse.json(responseExamples["downloadAnalysisExport"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/analysis/exports/:export_id/download", () => HttpResponse.json(responseExamples["downloadAnalysisExport"]["404"], { status: 404 })),
    "409": http.get("*/api/v1/tenant/analysis/exports/:export_id/download", () => HttpResponse.json(responseExamples["downloadAnalysisExport"]["409"], { status: 409 })),
  },
  "downloadAnalysisReportBrandLogo": {
    "401": http.get("*/api/v1/tenant/analysis/reports/brand-settings/logo", () => HttpResponse.json(responseExamples["downloadAnalysisReportBrandLogo"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/analysis/reports/brand-settings/logo", () => HttpResponse.json(responseExamples["downloadAnalysisReportBrandLogo"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/analysis/reports/brand-settings/logo", () => HttpResponse.json(responseExamples["downloadAnalysisReportBrandLogo"]["404"], { status: 404 })),
  },
  "downloadAnalysisReportImage": {
    "401": http.get("*/api/v1/tenant/analysis/reports/:report_id/images/:file_id", () => HttpResponse.json(responseExamples["downloadAnalysisReportImage"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/analysis/reports/:report_id/images/:file_id", () => HttpResponse.json(responseExamples["downloadAnalysisReportImage"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/analysis/reports/:report_id/images/:file_id", () => HttpResponse.json(responseExamples["downloadAnalysisReportImage"]["404"], { status: 404 })),
  },
  "downloadAnalysisReportStagedImage": {
    "401": http.get("*/api/v1/tenant/analysis/reports/images/:file_id", () => HttpResponse.json(responseExamples["downloadAnalysisReportStagedImage"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/analysis/reports/images/:file_id", () => HttpResponse.json(responseExamples["downloadAnalysisReportStagedImage"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/analysis/reports/images/:file_id", () => HttpResponse.json(responseExamples["downloadAnalysisReportStagedImage"]["404"], { status: 404 })),
  },
  "downloadAnalysisReportTemplateImage": {
    "401": http.get("*/api/v1/tenant/analysis/report-templates/:template_id/images/:file_id", () => HttpResponse.json(responseExamples["downloadAnalysisReportTemplateImage"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/analysis/report-templates/:template_id/images/:file_id", () => HttpResponse.json(responseExamples["downloadAnalysisReportTemplateImage"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/analysis/report-templates/:template_id/images/:file_id", () => HttpResponse.json(responseExamples["downloadAnalysisReportTemplateImage"]["404"], { status: 404 })),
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
  "exportAnalysisReportSnapshot": {
    "401": http.get("*/api/v1/tenant/analysis/reports/:report_id/snapshots/:publish_version/export", () => HttpResponse.json(responseExamples["exportAnalysisReportSnapshot"]["401"], { status: 401 })),
    "403": http.get("*/api/v1/tenant/analysis/reports/:report_id/snapshots/:publish_version/export", () => HttpResponse.json(responseExamples["exportAnalysisReportSnapshot"]["403"], { status: 403 })),
    "404": http.get("*/api/v1/tenant/analysis/reports/:report_id/snapshots/:publish_version/export", () => HttpResponse.json(responseExamples["exportAnalysisReportSnapshot"]["404"], { status: 404 })),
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
  "getAnalysisConversation": {
    "404": http.get("*/api/v1/tenant/ai/analysis/conversations/:conversation_id", () => HttpResponse.json(responseExamples["getAnalysisConversation"]["404"], { status: 404 })),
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
  "streamAnalysisChat": {
    "403": http.post("*/api/v1/tenant/ai/analysis/conversations/:conversation_id/chat", () => HttpResponse.json(responseExamples["streamAnalysisChat"]["403"], { status: 403 })),
    "404": http.post("*/api/v1/tenant/ai/analysis/conversations/:conversation_id/chat", () => HttpResponse.json(responseExamples["streamAnalysisChat"]["404"], { status: 404 })),
    "409": http.post("*/api/v1/tenant/ai/analysis/conversations/:conversation_id/chat", () => HttpResponse.json(responseExamples["streamAnalysisChat"]["409"], { status: 409 })),
    "422": http.post("*/api/v1/tenant/ai/analysis/conversations/:conversation_id/chat", () => HttpResponse.json(responseExamples["streamAnalysisChat"]["422"], { status: 422 })),
    "429": http.post("*/api/v1/tenant/ai/analysis/conversations/:conversation_id/chat", () => HttpResponse.json(responseExamples["streamAnalysisChat"]["429"], { status: 429 })),
    "503": http.post("*/api/v1/tenant/ai/analysis/conversations/:conversation_id/chat", () => HttpResponse.json(responseExamples["streamAnalysisChat"]["503"], { status: 503 })),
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
  "updateTenantAiBudgetSettings": {
    "409": http.put("*/api/v1/tenant/ai/budget-settings", () => HttpResponse.json(responseExamples["updateTenantAiBudgetSettings"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/ai/budget-settings", () => HttpResponse.json(responseExamples["updateTenantAiBudgetSettings"]["422"], { status: 422 })),
  },
  "updateTenantAiKey": {
    "409": http.put("*/api/v1/tenant/ai/keys/:provider_code", () => HttpResponse.json(responseExamples["updateTenantAiKey"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/ai/keys/:provider_code", () => HttpResponse.json(responseExamples["updateTenantAiKey"]["422"], { status: 422 })),
  },
  "updateTenantAiModelTierGrants": {
    "409": http.put("*/api/v1/tenant/ai/model-tier-grants", () => HttpResponse.json(responseExamples["updateTenantAiModelTierGrants"]["409"], { status: 409 })),
    "422": http.put("*/api/v1/tenant/ai/model-tier-grants", () => HttpResponse.json(responseExamples["updateTenantAiModelTierGrants"]["422"], { status: 422 })),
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
  http.get("*/api/v1/tenant/analysis/reports/brand-settings/logo", () => new HttpResponse(Uint8Array.from(atob(responseExamples["downloadAnalysisReportBrandLogo"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/octet-stream" } })),
  http.post("*/api/v1/tenant/ai/analysis/conversations/:conversation_id/plans/:plan_id/cancel", () => HttpResponse.json(responseExamples["cancelAnalysisPlan"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/ai/analysis/conversations/:conversation_id/chat", () => new HttpResponse(responseExamples["streamAnalysisChat"]["200"], { status: 200, headers: { 'Content-Type': 'text/event-stream; charset=utf-8' } })),
  http.post("*/api/v1/tenant/analysis/autonomous/tasks/:task_id/apply-draft", () => HttpResponse.json(responseExamples["applyAnalysisAutonomousDraft"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/autonomous/tasks/:task_id/pause", () => HttpResponse.json(responseExamples["pauseAnalysisAutonomousTask"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/autonomous/tasks/:task_id/resume", () => HttpResponse.json(responseExamples["resumeAnalysisAutonomousTask"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/autonomous/tasks/:task_id/step", () => HttpResponse.json(responseExamples["stepAnalysisAutonomousTask"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/autonomous/tasks/:task_id/stop", () => HttpResponse.json(responseExamples["stopAnalysisAutonomousTask"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/autonomous/tasks/:task_id/stream", () => HttpResponse.json(responseExamples["streamAnalysisAutonomousTask"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/autonomous/tasks/:task_id/undo", () => HttpResponse.json(responseExamples["undoAnalysisAutonomousStep"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/governance/standalone-datasets/:dataset_id/transfer-owner", () => HttpResponse.json(responseExamples["transferStandaloneDatasetOwner"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/governance/standalone-assets/:asset_type/:asset_id/transfer-owner", () => HttpResponse.json(responseExamples["transferStandaloneAssetOwner"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/ai/analysis/conversations/:conversation_id", () => new HttpResponse(null, { status: 204 })),
  http.get("*/api/v1/tenant/ai/analysis/conversations/:conversation_id", () => HttpResponse.json(responseExamples["getAnalysisConversation"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/autonomous/tasks/:task_id", () => HttpResponse.json(responseExamples["getAnalysisAutonomousTask"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/reports/images/:file_id", () => new HttpResponse(Uint8Array.from(atob(responseExamples["downloadAnalysisReportStagedImage"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/octet-stream" } })),
  http.get("*/api/v1/tenant/ai/analysis/conversations", () => HttpResponse.json(responseExamples["listAnalysisConversations"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/ai/analysis/conversations", () => HttpResponse.json(responseExamples["createAnalysisConversation"]["201"], { status: 201 })),
  http.get("*/api/v1/tenant/analysis/autonomous/budget", () => HttpResponse.json(responseExamples["getAnalysisAutonomousBudget"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/autonomous/tasks", () => HttpResponse.json(responseExamples["listAnalysisAutonomousTasks"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/autonomous/tasks", () => HttpResponse.json(responseExamples["startAnalysisAutonomousTask"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/cache/cleanup", () => HttpResponse.json(responseExamples["cleanupExpiredAnalysisCache"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases/inspect-node-diff", () => HttpResponse.json(responseExamples["inspectAnalysisNodeDiff"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/dashboards/propose", () => HttpResponse.json(responseExamples["proposeAnalysisDashboard"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/datasets/file", () => HttpResponse.json(responseExamples["createAnalysisFileDataset"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/draft/preview", () => HttpResponse.json(responseExamples["previewAnalysisDraft"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/draft/validate", () => HttpResponse.json(responseExamples["validateAnalysisDraft"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/excel/inspect", () => HttpResponse.json(responseExamples["inspectAnalysisExcel"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/governance/standalone-assets", () => HttpResponse.json(responseExamples["listStandaloneGovernanceAssets"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/governance/standalone-datasets", () => HttpResponse.json(responseExamples["listStandaloneGovernanceDatasets"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/reports/append-finding", () => HttpResponse.json(responseExamples["appendFindingToAnalysisReport"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/reports/brand-settings", () => HttpResponse.json(responseExamples["getAnalysisReportBrandSettings"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/analysis/reports/brand-settings", () => HttpResponse.json(responseExamples["updateAnalysisReportBrandSettings"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/reports/images", () => HttpResponse.json(responseExamples["uploadAnalysisReportImage"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/rules/recommend-mappings", () => HttpResponse.json(responseExamples["recommendAnalysisRuleMappings"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/workspace/overview", () => HttpResponse.json(responseExamples["getTenantWorkspaceOverview"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/me/delegations/delegatable", () => HttpResponse.json(responseExamples["listDelegatablePermissions"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases/:canvas_id/collab/ws-ticket", () => HttpResponse.json(responseExamples["issueCanvasCollabWsTicket"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/canvases/:canvas_id/versions/diff", () => HttpResponse.json(responseExamples["diffCanvasVersions"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases/:canvas_id/versions/rollback", () => HttpResponse.json(responseExamples["rollbackCanvasVersion"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/dictionaries/types/:type_id/items/order", () => HttpResponse.json(responseExamples["reorderDictionaryItems"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/users/employees/:employee_id/transfer/preview", () => HttpResponse.json(responseExamples["previewEmployeeTransfer"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/items/:item_id/decide", () => HttpResponse.json(responseExamples["decideAccessReviewItem"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases/:canvas_id/python-nodes/:node_id/confirm", () => HttpResponse.json(responseExamples["confirmAnalysisPython"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/reports/:report_id/snapshots/:publish_version/export", () => new HttpResponse(Uint8Array.from(atob(responseExamples["exportAnalysisReportSnapshot"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/octet-stream" } })),
  http.get("*/api/v1/tenant/analysis/schedules/:schedule_id/runs/:run_id/draft", () => HttpResponse.json(responseExamples["getAnalysisScheduleRunDraft"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/schedules/:schedule_id/runs/:run_id/review", () => HttpResponse.json(responseExamples["reviewAnalysisScheduleRun"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/analysis/canvases/:canvas_id/comments/:comment_id", () => HttpResponse.json(responseExamples["deleteAnalysisNodeComment"]["200"], { status: 200 })),
  http.patch("*/api/v1/tenant/analysis/canvases/:canvas_id/comments/:comment_id", () => HttpResponse.json(responseExamples["updateAnalysisNodeComment"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/analysis/datasets/:dataset_id/batches/:batch_id", () => HttpResponse.json(responseExamples["deleteAnalysisDatasetBatch"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/report-templates/:template_id/images/:file_id", () => new HttpResponse(Uint8Array.from(atob(responseExamples["downloadAnalysisReportTemplateImage"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/octet-stream" } })),
  http.get("*/api/v1/tenant/analysis/reports/:report_id/images/:file_id", () => new HttpResponse(Uint8Array.from(atob(responseExamples["downloadAnalysisReportImage"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/octet-stream" } })),
  http.get("*/api/v1/tenant/analysis/reports/:report_id/snapshots/:publish_version", () => HttpResponse.json(responseExamples["getAnalysisReportSnapshot"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/files/multipart/:session_id/parts/:part_number", () => HttpResponse.json(responseExamples["uploadMultipartPart"]["200"], { status: 200 })),
  http.post("*/api/v1/platform/ai/providers/:provider_code/models", () => HttpResponse.json(responseExamples["createPlatformAiModel"]["201"], { status: 201 })),
  http.post("*/api/v1/platform/ai/providers/:provider_code/test", () => HttpResponse.json(responseExamples["testPlatformAiProvider"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/cancel", () => HttpResponse.json(responseExamples["cancelAccessReviewCampaign"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/access-reviews/campaigns/:campaign_id/items", () => HttpResponse.json(responseExamples["listAccessReviewItems"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/ai/confirmations/:confirmation_id/decision", () => HttpResponse.json(responseExamples["saveAiConfirmationDecision"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/ai/conversations/:conversation_id/chat", () => new HttpResponse(responseExamples["streamAiChat"]["200"], { status: 200, headers: { 'Content-Type': 'text/event-stream; charset=utf-8' } })),
  http.post("*/api/v1/tenant/ai/keys/:provider_code/test", () => HttpResponse.json(responseExamples["testTenantAiKey"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/analysis/canvases/:canvas_id/cache", () => HttpResponse.json(responseExamples["purgeAnalysisCanvasCache"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/canvases/:canvas_id/cache", () => HttpResponse.json(responseExamples["listAnalysisCanvasCache"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/canvases/:canvas_id/comments", () => HttpResponse.json(responseExamples["listAnalysisNodeComments"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases/:canvas_id/comments", () => HttpResponse.json(responseExamples["createAnalysisNodeComment"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases/:canvas_id/execute", () => HttpResponse.json(responseExamples["executeAnalysisCanvas"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases/:canvas_id/exports", () => HttpResponse.json(responseExamples["createAnalysisExport"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases/:canvas_id/merge-apply", () => HttpResponse.json(responseExamples["applyCanvasThreeWayMerge"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases/:canvas_id/merge-preview", () => HttpResponse.json(responseExamples["previewCanvasThreeWayMerge"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/canvases/:canvas_id/presence", () => HttpResponse.json(responseExamples["getCanvasPresence"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases/:canvas_id/presence", () => HttpResponse.json(responseExamples["heartbeatCanvasPresence"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/canvases/:canvas_id/proactive-insights", () => HttpResponse.json(responseExamples["getAnalysisProactiveInsights"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases/:canvas_id/proactive-insights", () => HttpResponse.json(responseExamples["generateAnalysisProactiveInsights"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/canvases/:canvas_id/runs", () => HttpResponse.json(responseExamples["listAnalysisCanvasRuns"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases/:canvas_id/schema", () => HttpResponse.json(responseExamples["deriveAnalysisSchema"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/canvases/:canvas_id/versions", () => HttpResponse.json(responseExamples["listCanvasVersions"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/dashboards/:dashboard_id/query", () => HttpResponse.json(responseExamples["queryAnalysisDashboardData"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/datasets/:dataset_id/batches", () => HttpResponse.json(responseExamples["listAnalysisDatasetBatches"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/datasets/:dataset_id/batches", () => HttpResponse.json(responseExamples["appendAnalysisDatasetBatch"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/datasets/:dataset_id/lineage", () => HttpResponse.json(responseExamples["getAnalysisDatasetLineage"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/datasets/:dataset_id/policies", () => HttpResponse.json(responseExamples["listAnalysisDatasetPolicies"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/analysis/datasets/:dataset_id/policies", () => HttpResponse.json(responseExamples["replaceAnalysisDatasetPolicies"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/derived-datasets/:dataset_id/refresh", () => HttpResponse.json(responseExamples["refreshAnalysisDerivedDataset"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/exports/:export_id/download", () => new HttpResponse(Uint8Array.from(atob(responseExamples["downloadAnalysisExport"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/octet-stream" } })),
  http.post("*/api/v1/tenant/analysis/exports/:export_id/verify", () => HttpResponse.json(responseExamples["verifyAnalysisExport"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/analysis/projects/:project_id/members", () => HttpResponse.json(responseExamples["replaceAnalysisProjectMembers"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/report-templates/:template_id/create-report", () => HttpResponse.json(responseExamples["createAnalysisReportFromTemplate"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/reports/:report_id/publish", () => HttpResponse.json(responseExamples["publishAnalysisStaticReport"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/reports/:report_id/render", () => HttpResponse.json(responseExamples["renderAnalysisDynamicReport"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/reports/:report_id/save-as-template", () => HttpResponse.json(responseExamples["saveAnalysisReportAsTemplate"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/reports/:report_id/snapshots", () => HttpResponse.json(responseExamples["listAnalysisReportSnapshots"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/reviews/:review_id/decision", () => HttpResponse.json(responseExamples["decideAnalysisDeliverableReview"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/rules/:rule_set_id/diff", () => HttpResponse.json(responseExamples["diffAnalysisRuleVersions"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/rules/:rule_set_id/impact", () => HttpResponse.json(responseExamples["explainAnalysisRuleImpact"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/rules/:rule_set_id/versions", () => HttpResponse.json(responseExamples["publishAnalysisRuleVersion"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/runs/:run_id/cancel", () => HttpResponse.json(responseExamples["cancelAnalysisRun"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/schedules/:schedule_id/pause", () => HttpResponse.json(responseExamples["pauseAnalysisSchedule"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/schedules/:schedule_id/resume", () => HttpResponse.json(responseExamples["resumeAnalysisSchedule"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/schedules/:schedule_id/runs", () => HttpResponse.json(responseExamples["listAnalysisScheduleRuns"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/schedules/:schedule_id/trigger", () => HttpResponse.json(responseExamples["triggerAnalysisSchedule"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/share-links/:share_link_id/access-logs", () => HttpResponse.json(responseExamples["listAnalysisShareLinkAccessLogs"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/share-links/:share_link_id/revoke", () => HttpResponse.json(responseExamples["revokeAnalysisShareLink"]["200"], { status: 200 })),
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
  http.get("*/api/v1/tenant/analysis/internal-shares/:asset_type/:asset_id", () => HttpResponse.json(responseExamples["listAnalysisInternalShares"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/analysis/internal-shares/:asset_type/:asset_id", () => HttpResponse.json(responseExamples["replaceAnalysisInternalShares"]["200"], { status: 200 })),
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
  http.delete("*/api/v1/tenant/analysis/dashboards/:dashboard_id", () => HttpResponse.json(responseExamples["deleteAnalysisDashboard"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/dashboards/:dashboard_id", () => HttpResponse.json(responseExamples["getAnalysisDashboard"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/analysis/dashboards/:dashboard_id", () => HttpResponse.json(responseExamples["updateAnalysisDashboard"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/analysis/datasets/:dataset_id", () => HttpResponse.json(responseExamples["deleteAnalysisDataset"]["200"], { status: 200 })),
  http.patch("*/api/v1/tenant/analysis/datasets/:dataset_id", () => HttpResponse.json(responseExamples["renameAnalysisDataset"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/projects/:project_id", () => HttpResponse.json(responseExamples["getAnalysisProject"]["200"], { status: 200 })),
  http.patch("*/api/v1/tenant/analysis/projects/:project_id", () => HttpResponse.json(responseExamples["updateAnalysisProject"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/proposals/:conversation_id", () => HttpResponse.json(responseExamples["reviewAnalysisProposal"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/analysis/report-templates/:template_id", () => HttpResponse.json(responseExamples["deleteAnalysisReportTemplate"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/report-templates/:template_id", () => HttpResponse.json(responseExamples["getAnalysisReportTemplate"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/analysis/report-templates/:template_id", () => HttpResponse.json(responseExamples["updateAnalysisReportTemplate"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/analysis/reports/:report_id", () => HttpResponse.json(responseExamples["deleteAnalysisReport"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/reports/:report_id", () => HttpResponse.json(responseExamples["getAnalysisReport"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/analysis/reports/:report_id", () => HttpResponse.json(responseExamples["updateAnalysisReport"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/analysis/rules/:rule_set_id", () => HttpResponse.json(responseExamples["deleteAnalysisRuleSet"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/rules/:rule_set_id", () => HttpResponse.json(responseExamples["getAnalysisRuleSet"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/runs/:run_id", () => HttpResponse.json(responseExamples["getAnalysisRun"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/analysis/schedules/:schedule_id", () => HttpResponse.json(responseExamples["deleteAnalysisSchedule"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/schedules/:schedule_id", () => HttpResponse.json(responseExamples["getAnalysisSchedule"]["200"], { status: 200 })),
  http.patch("*/api/v1/tenant/analysis/schedules/:schedule_id", () => HttpResponse.json(responseExamples["updateAnalysisSchedule"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/analysis/subflows/:subflow_id", () => HttpResponse.json(responseExamples["deleteAnalysisSubflow"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/subflows/:subflow_id", () => HttpResponse.json(responseExamples["getAnalysisSubflow"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/analysis/subflows/:subflow_id", () => HttpResponse.json(responseExamples["updateAnalysisSubflow"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/announcements/assets/:file_id", () => new HttpResponse(Uint8Array.from(atob(responseExamples["downloadAnnouncementStagedAsset"]["200"]), (c) => c.charCodeAt(0)), { status: 200, headers: { 'Content-Type': "application/octet-stream" } })),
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
  http.get("*/api/v1/public/analysis-shares/embed-policy", () => new HttpResponse(null, { status: 204 })),
  http.get("*/api/v1/tenant/access-reviews/campaigns", () => HttpResponse.json(responseExamples["listAccessReviewCampaigns"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/access-reviews/campaigns", () => HttpResponse.json(responseExamples["createAccessReviewCampaign"]["201"], { status: 201 })),
  http.put("*/api/v1/tenant/ai/budget-settings", () => HttpResponse.json(responseExamples["updateTenantAiBudgetSettings"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/ai/conversations", () => HttpResponse.json(responseExamples["listAiConversations"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/ai/conversations", () => HttpResponse.json(responseExamples["createAiConversation"]["201"], { status: 201 })),
  http.post("*/api/v1/tenant/ai/form-fill", () => HttpResponse.json(responseExamples["runAiFormFill"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/ai/list-filter", () => HttpResponse.json(responseExamples["runAiListFilter"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/ai/model-tier-grants", () => HttpResponse.json(responseExamples["updateTenantAiModelTierGrants"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/ai/record-summary", () => HttpResponse.json(responseExamples["runAiRecordSummary"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/ai/settings", () => HttpResponse.json(responseExamples["getTenantAiSettings"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/ai/usage", () => HttpResponse.json(responseExamples["getTenantAiUsage"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/ai/writing-assist", () => HttpResponse.json(responseExamples["runAiWritingAssist"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/canvases", () => HttpResponse.json(responseExamples["listAnalysisCanvases"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/canvases", () => HttpResponse.json(responseExamples["saveAnalysisCanvas"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/dashboards", () => HttpResponse.json(responseExamples["listAnalysisDashboards"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/dashboards", () => HttpResponse.json(responseExamples["createAnalysisDashboard"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/datasets", () => HttpResponse.json(responseExamples["listAnalysisDatasets"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/datasets", () => HttpResponse.json(responseExamples["saveAnalysisDataset"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/derived-datasets", () => HttpResponse.json(responseExamples["createAnalysisDerivedDataset"]["200"], { status: 200 })),
  http.delete("*/api/v1/tenant/analysis/draft", () => HttpResponse.json(responseExamples["discardAnalysisDraft"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/draft", () => HttpResponse.json(responseExamples["getAnalysisDraft"]["200"], { status: 200 })),
  http.put("*/api/v1/tenant/analysis/draft", () => HttpResponse.json(responseExamples["saveAnalysisDraft"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/exports", () => HttpResponse.json(responseExamples["listAnalysisExports"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/model-access-records", () => HttpResponse.json(responseExamples["listAnalysisModelAccessRecords"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/node-types", () => HttpResponse.json(responseExamples["listAnalysisNodeTypes"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/projects", () => HttpResponse.json(responseExamples["listAnalysisProjects"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/projects", () => HttpResponse.json(responseExamples["createAnalysisProject"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/quotas", () => HttpResponse.json(responseExamples["getAnalysisQuotas"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/report-templates", () => HttpResponse.json(responseExamples["listAnalysisReportTemplates"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/report-templates", () => HttpResponse.json(responseExamples["createAnalysisReportTemplate"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/reports", () => HttpResponse.json(responseExamples["listAnalysisReports"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/reports", () => HttpResponse.json(responseExamples["createAnalysisReport"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/reviews", () => HttpResponse.json(responseExamples["listAnalysisDeliverableReviews"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/reviews", () => HttpResponse.json(responseExamples["createAnalysisDeliverableReview"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/rules", () => HttpResponse.json(responseExamples["listAnalysisRuleSets"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/rules", () => HttpResponse.json(responseExamples["createAnalysisRuleSet"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/schedules", () => HttpResponse.json(responseExamples["listAnalysisSchedules"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/schedules", () => HttpResponse.json(responseExamples["createAnalysisSchedule"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/share-links", () => HttpResponse.json(responseExamples["listAnalysisShareLinks"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/share-links", () => HttpResponse.json(responseExamples["createAnalysisShareLink"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/analysis/subflows", () => HttpResponse.json(responseExamples["listAnalysisSubflows"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/analysis/subflows", () => HttpResponse.json(responseExamples["createAnalysisSubflow"]["200"], { status: 200 })),
  http.post("*/api/v1/tenant/announcements/assets", () => HttpResponse.json(responseExamples["uploadAnnouncementAsset"]["200"], { status: 200 })),
  http.get("*/api/v1/tenant/announcements/target-options", () => HttpResponse.json(responseExamples["listAnnouncementTargetOptions"]["200"], { status: 200 })),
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
  http.get("*/api/v1/public/analysis-shares/:tenant_code/:token", () => HttpResponse.json(responseExamples["getPublicAnalysisShare"]["200"], { status: 200 })),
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
