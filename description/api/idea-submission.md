# 创意提审与处理结果 API

面向「创意园（`idea-garden`）」与「运维平台（`ops-platform`）」的双向纯 JSON Redis FIFO 队列接口契约，用于传递创意多版本打包提审包，以及运维平台多阶段审批与落地处理结果。内部存储、Lua 脚本与配置细节见[创意提审双向队列服务](../capability/application/idea-submission.md)。

## 接口目录

| 接口 | 方法 | 完整路径 |
| --- | --- | --- |
| [发布创意提审包](#发布创意提审包) | `POST` | `/middleware-service/api/idea-submissions/publish` |
| [认领一条创意提审包](#认领一条创意提审包) | `POST` | `/middleware-service/api/idea-submissions/pull` |
| [确认创意提审包已消费](#确认创意提审包已消费) | `POST` | `/middleware-service/api/idea-submissions/ack` |
| [发布创意提审处理结果](#发布创意提审处理结果) | `POST` | `/middleware-service/api/idea-submission-results/publish` |
| [认领一条创意提审处理结果](#认领一条创意提审处理结果) | `POST` | `/middleware-service/api/idea-submission-results/pull` |
| [确认创意提审处理结果已消费](#确认创意提审处理结果已消费) | `POST` | `/middleware-service/api/idea-submission-results/ack` |

## 通用约定

- **认证与严格隔离**：全部 6 个接口请求头均强制校验 `Authorization: Bearer <platform_access_token>`，调用方平台身份仅由平台会话令牌解析，不接收任何请求体伪造参数。仅 `IDEA_SUBMISSION_SOURCE_PLATFORM_CODE`（默认 `idea-garden`）和 `FEEDBACK_OPS_PLATFORM_CODE`（默认 `ops-platform`）可按分工访问，其余平台一律返回 `403`。
- **响应头**：所有成功及业务错误响应均携带 `Cache-Control: no-store`。
- **时间契约**：请求中的所有 `datetime` 字段均须为带时区信息的 ISO-8601 字符串，拒绝数字时间戳、布尔值及无时区时间；服务端生成的时间戳统一返回 UTC ISO-8601 字符串。

---

## 发布创意提审包

`POST /middleware-service/api/idea-submissions/publish`，由创意园将本次新增的不可变版本列表打包投递至上行 FIFO 队列。

### 认证方式

必填 Header `Authorization: Bearer <idea_garden_access_token>`，仅允许创意园平台调用；其他已登录平台（含 `ops-platform`）返回 `403`。

### 请求参数

无 path、query 参数；请求体为 `application/json`，禁止未知字段（`extra="forbid"`）：

| 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `submission_id` | string | 是 | `1..64` 字符，非空白；全局唯一且作为上行队列去重键。 |
| `idea_id` | string | 是 | `1..64` 字符，非空白。 |
| `title` | string | 是 | `1..200` 字符，非空白。 |
| `summary` | string | 否 | `0..1000` 字符，默认 `""`。 |
| `owner` | object | 是 | 主理人快照：`{"userid": str(1..128), "username": str(1..200), "departments": list[str]}`，`userid`/`username`/部门元素均不可为空白。 |
| `contributors` | array | 否 | 共创成员列表，结构同 `owner`，默认 `[]`。 |
| `first_published_at` | string \| null | 否 | 首次公开时间（带时区 ISO-8601），未公开为 `null`，默认 `null`。 |
| `submitted_at` | string | 是 | 本次提审时间（带时区 ISO-8601）。 |
| `previous_version_no` | integer | 是 | 前次已提交最大版本号（`>= 0`，首次提审为 `0`）。 |
| `from_version_no` | integer | 是 | 本次起始版本号（`>= 1`，且必须满足 `previous_version_no < from_version_no`）。 |
| `to_version_no` | integer | 是 | 本次结束版本号（必须满足 `to_version_no >= from_version_no`）。 |
| `submission_note` | string | 否 | `0..2000` 字符，默认 `""`。 |
| `versions` | array | 是 | 非空数组，且版本号必须严格递增连续覆盖 `from_version_no..to_version_no`；所有版本 `markdown_content` UTF-8 合计 `<= 2 MiB`。 |
| `versions[].version_no` | integer | 是 | 版本号（`>= 1`）。 |
| `versions[].change_summary` | string | 否 | 变更摘要（`0..1000`），默认 `""`。 |
| `versions[].markdown_content` | string | 是 | Markdown 正文（非空且非纯空白；单版 UTF-8 `<= 200 KiB`）。 |
| `versions[].sha256` | string | 是 | 64 位小写十六进制（`^[0-9a-f]{64}$`）。 |
| `versions[].created_at` | string | 是 | 该版本创建时间（带时区 ISO-8601）。 |

### 成功响应

状态码 `201`，`application/json`：

```json
{
  "message_id": "2c91a4f7c9e74f63a849f1e9c210e305",
  "status": "published",
  "submission_id": "sub-001",
  "created_at": "2026-12-08T06:50:12.123456Z"
}
```

### 错误响应

| 状态码 | 响应 | 触发条件 |
| --- | --- | --- |
| `401` | `{"detail":"令牌缺失、无效或已过期"}` | 平台令牌缺失、无效或已过期。 |
| `403` | `{"detail":"仅创意园平台可以执行此操作"}` | 非创意园平台调用。 |
| `409` | `{"detail":{"message":"...","message_id":"<已有message_id>"}}` | 该 `submission_id` 在队列中仍有未确认消息，或处于 `ack` 后回执保留期内；调用方可据 `detail.message_id` 识别幂等重投。 |
| `422` | FastAPI 校验错误列表或业务 `detail` 字符串 | 参数非法、版本区间不连续、Markdown 超出 200 KiB/2 MiB 上限，或运维平台未在 `platform.yaml` 配置。 |
| `429` | `{"detail":"创意提审队列已达到容量上限"}` | 上行队列待消费及在途总条数达到 `IDEA_SUBMISSION_QUEUE_MAX_SIZE`。 |
| `503` | `{"detail":"创意提审队列存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"}` | Redis 故障或响应异常。 |

### 请求示例

```bash
curl -X POST 'http://127.0.0.1:22000/middleware-service/api/idea-submissions/publish' \
  -H 'Authorization: Bearer replace-with-idea-garden-token' \
  -H 'Content-Type: application/json' \
  -d '{"submission_id":"sub-001","idea_id":"idea-001","title":"内部工单助手","summary":"摘要","owner":{"userid":"u1","username":"张三","departments":["研发部"]},"contributors":[],"first_published_at":null,"submitted_at":"2026-12-08T14:50:00+08:00","previous_version_no":0,"from_version_no":1,"to_version_no":1,"submission_note":"首次提审","versions":[{"version_no":1,"change_summary":"初版","markdown_content":"# 正文","sha256":"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855","created_at":"2026-12-08T14:40:00+08:00"}]}'
```

---

## 认领一条创意提审包

`POST /middleware-service/api/idea-submissions/pull`，由运维平台按 FIFO 认领队列头部的一条未处理提审包并持有租约。

### 认证方式

必填 Header `Authorization: Bearer <ops_platform_access_token>`，仅 `FEEDBACK_OPS_PLATFORM_CODE` 指定的运维平台可以调用，其他平台返回 `403`。无请求体与查询参数。

### 成功响应

- 队列为空时返回 `204 No Content`（无响应体，`Cache-Control: no-store`）。
- 存在待消费消息时返回 `200 OK`：

```json
{
  "message": {
    "message_id": "2c91a4f7c9e74f63a849f1e9c210e305",
    "submission_id": "sub-001",
    "idea_id": "idea-001",
    "title": "内部工单助手",
    "summary": "摘要",
    "owner": {"userid": "u1", "username": "张三", "departments": ["研发部"]},
    "contributors": [],
    "first_published_at": null,
    "submitted_at": "2026-12-08T14:50:00+08:00",
    "previous_version_no": 0,
    "from_version_no": 1,
    "to_version_no": 1,
    "submission_note": "首次提审",
    "versions": [
      {
        "version_no": 1,
        "change_summary": "初版",
        "markdown_content": "# 正文",
        "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "created_at": "2026-12-08T14:40:00+08:00"
      }
    ],
    "created_at": "2026-12-08T06:50:12.123456Z"
  },
  "lease_expires_at": "2026-12-08T06:55:13.100000Z"
}
```

### 错误响应

| 状态码 | 响应 | 触发条件 |
| --- | --- | --- |
| `401` | `{"detail":"令牌缺失、无效或已过期"}` | 平台令牌缺失、无效或已过期。 |
| `403` | `{"detail":"仅运维平台可以执行此操作"}` | 非运维平台调用。 |
| `503` | `{"detail":"创意提审队列存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"}` | Redis 故障。 |

### 行为与边界

在当前认领租约未到期且未 `ack` 前重复调用 `pull`，始终返回同一条 `message` 并原子续租 `IDEA_SUBMISSION_LEASE_SECONDS`；若超过租约未 `ack`，下一次 `pull` 会先将该消息按原序号归还至队列头部，再交由消费者认领，保证严格 FIFO。

---

## 确认创意提审包已消费

`POST /middleware-service/api/idea-submissions/ack`，运维平台在本地落库后显式确认消费完成。

### 认证方式

必填 Header `Authorization: Bearer <ops_platform_access_token>`，仅运维平台可以调用，其他平台返回 `403`。

### 请求参数

`application/json`，禁止额外字段：

| 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `message_id` | string | 是 | `1..128` 字符，非空白，须为当前正在认领处理的提审包标识。 |

### 成功响应

状态码 `200 OK`：

```json
{
  "message_id": "2c91a4f7c9e74f63a849f1e9c210e305",
  "status": "acknowledged",
  "duplicate": false
}
```

### 错误响应

| 状态码 | 响应 | 触发条件 |
| --- | --- | --- |
| `401` | `{"detail":"令牌缺失、无效或已过期"}` | 平台令牌无效。 |
| `403` | `{"detail":"仅运维平台可以执行此操作"}` | 非运维平台调用。 |
| `409` | `{"detail":"该 message_id 不是当前待确认的提审包"}` | 消息不存在、尚未被 `pull` 认领、或与当前租约中的 `message_id` 不匹配。 |
| `422` | FastAPI 校验错误列表 | `message_id` 非法或包含额外字段。 |
| `503` | `{"detail":"创意提审队列存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"}` | Redis 故障。 |

### 行为与边界

确认成功后删除消息正文与活跃去重索引，并按 `IDEA_SUBMISSION_RECEIPT_TTL_SECONDS` 写入 `ack-receipt` 与 `dedup-receipt`：回执期内重复提交同一 `message_id` 返回 `200` 且 `duplicate: true`；同一 `submission_id` 在去重回执期内重新 `publish` 会返回 `409` 及原 `message_id`。

---

## 发布创意提审处理结果

`POST /middleware-service/api/idea-submission-results/publish`，由运维平台向下行 FIFO 队列投递审核或落地结果。

### 认证方式

必填 Header `Authorization: Bearer <ops_platform_access_token>`，仅运维平台可以调用，其他平台返回 `403`。

### 请求参数

`application/json`，禁止额外字段：

| 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `submission_id` | string | 是 | `1..64` 字符，非空白。 |
| `idea_id` | string | 是 | `1..64` 字符，非空白。 |
| `status` | string | 是 | 枚举：`returned`（退回补充）、`rejected`（不予采纳）、`adopted_landing`（已采纳落地中）、`landed`（已正式落地）。 |
| `reason` | string | 否 | `0..2000` 字符，默认 `""`；当 `status` 为 `returned` 或 `rejected` 时必须为非空白字符串。 |
| `reviewer` | string | 是 | `1..200` 字符，非空白。 |
| `external_ref` | string \| null | 否 | 可选运维工单/需求编号，最多 128 字符，默认 `null`。 |
| `decided_at` | string | 是 | 处理决定时间（带时区 ISO-8601）。 |

### 成功响应

状态码 `201 Created`：

```json
{
  "message_id": "9f21a1e04b78432ba78300e12d4b0f10",
  "status": "published",
  "message": {
    "message_id": "9f21a1e04b78432ba78300e12d4b0f10",
    "submission_id": "sub-001",
    "idea_id": "idea-001",
    "status": "adopted_landing",
    "reason": "已立项排期",
    "reviewer": "运维审批员",
    "external_ref": "OPS-2026-01",
    "decided_at": "2026-12-08T15:00:00+08:00",
    "created_at": "2026-12-08T07:00:05.123456Z"
  }
}
```

### 错误响应

| 状态码 | 响应 | 触发条件 |
| --- | --- | --- |
| `401` | `{"detail":"令牌缺失、无效或已过期"}` | 平台令牌无效。 |
| `403` | `{"detail":"仅运维平台可以执行此操作"}` | 非运维平台调用。 |
| `409` | `{"detail":{"message":"...","message_id":"<已有message_id>"}}` | 相同 `(submission_id, status)` 在队列中尚未确认或处于回执期内。 |
| `422` | FastAPI 校验错误列表或业务 `detail` 字符串 | `returned`/`rejected` 缺少非空白 `reason`、非法字段，或创意园未在 `platform.yaml` 配置。 |
| `429` | `{"detail":"创意提审处理结果队列已达到容量上限"}` | 下行队列达到 `IDEA_SUBMISSION_QUEUE_MAX_SIZE`。 |
| `503` | `{"detail":"创意提审队列存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"}` | Redis 故障。 |

### 行为与边界

下行去重键使用 `(submission_id, status)` 组合键，允许对同一 `submission_id` 先后发布 `adopted_landing` 与 `landed` 等不同阶段结果而互不阻塞。

---

## 认领一条创意提审处理结果

`POST /middleware-service/api/idea-submission-results/pull`，由创意园平台从下行 FIFO 队列认领一条处理结果。

### 认证方式

必填 Header `Authorization: Bearer <idea_garden_access_token>`，仅创意园平台可以调用，其他平台返回 `403`。无请求体与查询参数。

### 成功响应

- 队列为空时返回 `204 No Content`（无响应体，`Cache-Control: no-store`）。
- 存在待消费结果时返回 `200 OK`：

```json
{
  "message": {
    "message_id": "9f21a1e04b78432ba78300e12d4b0f10",
    "submission_id": "sub-001",
    "idea_id": "idea-001",
    "status": "adopted_landing",
    "reason": "已立项排期",
    "reviewer": "运维审批员",
    "external_ref": "OPS-2026-01",
    "decided_at": "2026-12-08T15:00:00+08:00",
    "created_at": "2026-12-08T07:00:05.123456Z"
  },
  "lease_expires_at": "2026-12-08T07:05:05.100000Z"
}
```

### 错误响应

| 状态码 | 响应 | 触发条件 |
| --- | --- | --- |
| `401` | `{"detail":"令牌缺失、无效或已过期"}` | 平台令牌无效。 |
| `403` | `{"detail":"仅创意园平台可以执行此操作"}` | 非创意园平台调用。 |
| `503` | `{"detail":"创意提审队列存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"}` | Redis 故障。 |

---

## 确认创意提审处理结果已消费

`POST /middleware-service/api/idea-submission-results/ack`，创意园在本地更新提审记录与创意状态后显式确认移除该处理结果。

### 认证方式

必填 Header `Authorization: Bearer <idea_garden_access_token>`，仅创意园平台可以调用，其他平台返回 `403`。

### 请求参数

`application/json`，禁止额外字段：

| 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `message_id` | string | 是 | `1..128` 字符，非空白。 |

### 成功响应

状态码 `200 OK`：

```json
{
  "message_id": "9f21a1e04b78432ba78300e12d4b0f10",
  "status": "acknowledged",
  "duplicate": false
}
```

### 错误响应

| 状态码 | 响应 | 触发条件 |
| --- | --- | --- |
| `401` | `{"detail":"令牌缺失、无效或已过期"}` | 平台令牌无效。 |
| `403` | `{"detail":"仅创意园平台可以执行此操作"}` | 非创意园平台调用。 |
| `409` | `{"detail":"该 message_id 不是当前待确认的处理结果"}` | 消息不存在、尚未被认领、或与当前租约中 `message_id` 不匹配。 |
| `422` | FastAPI 校验错误列表 | `message_id` 非法或携带额外字段。 |
| `503` | `{"detail":"创意提审队列存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"}` | Redis 故障。 |
