# 用户反馈与处理结果 API

知更生态半自动化运维平台（`ops-platform`）与各业务子平台围绕用户反馈协同的 HTTP 契约，涵盖上行反馈批次收集（`POST` 提交、通道开关、状态探测、整批拉取与结批清理）以及下行处理结果标准 FIFO 队列（单条发布、单条认领、单条确认）。两条链路存储容器与生命周期完全解耦，截图读取入口见[附件读取接口](resource.md#读取用户反馈截图)。

## 接口目录

| 接口 | 方法 | 完整路径 |
| --- | --- | --- |
| [切换反馈通道开关](#切换反馈通道开关) | `POST` | `/middleware-service/api/feedbacks/channel-switch` |
| [探测反馈通道状态](#探测反馈通道状态) | `GET` | `/middleware-service/api/feedbacks/channel-status` |
| [提交用户反馈](#提交用户反馈) | `POST` | `/middleware-service/api/feedbacks/publish` |
| [整批拉取当前活跃反馈](#整批拉取当前活跃反馈) | `POST` | `/middleware-service/api/feedbacks/pull` |
| [结批确认并清理反馈批次](#结批确认并清理反馈批次) | `POST` | `/middleware-service/api/feedbacks/ack` |
| [发布反馈处理结果](#发布反馈处理结果) | `POST` | `/middleware-service/api/feedback-results/publish` |
| [认领一条反馈处理结果](#认领一条反馈处理结果) | `POST` | `/middleware-service/api/feedback-results/pull` |
| [确认反馈处理结果](#确认反馈处理结果) | `POST` | `/middleware-service/api/feedback-results/ack` |

## 通用约定

- **认证与角色隔离**：全部接口强制携带 `Authorization: Bearer <platform_access_token>`，调用方平台代号严格由平台会话令牌解析，禁止在请求体或参数中伪造来源平台。
- **运维平台代号**：通过环境变量 `FEEDBACK_OPS_PLATFORM_CODE` 配置（默认 `ops-platform`）。通道开关、整批拉取、结批 `ack`、截图读取与处理结果发布仅允许运维平台调用；反馈提交与处理结果 `pull` / `ack` 仅允许业务子平台调用；通道状态探测对所有已认证平台开放。
- **存储与配置**：基于异步 Redis + Lua 原子脚本实现，截图落盘至 `data/feedback/file/`，配置参数见[用户反馈与结果队列能力说明](../capability/application/feedback.md)。

---

## 切换反馈通道开关

`POST /middleware-service/api/feedbacks/channel-switch`，由运维平台开启或关闭全局用户反馈接收通道，并按规则创建或续接活跃收集批次 `batch_id`。

### 认证方式

Header 必填 `Authorization: Bearer <ops_platform_access_token>`，仅 `FEEDBACK_OPS_PLATFORM_CODE` 指定的运维平台可以调用，其他平台返回 `403`。

### 请求参数

无 path、query 参数，媒体类型为 `application/json`，禁止额外字段：

| body 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `enabled` | boolean | 是 | 严格布尔值：`true` 开启接收，`false` 关闭接收。 |

### 成功响应

状态码 `200`，`application/json`，响应头 `Cache-Control: no-store`：

```json
{
  "enabled": true,
  "batch_id": "2c91a4f7c9e74f63a849f1e9c210e305",
  "changed": true,
  "created_at": "2026-11-27T02:50:12.123456Z",
  "updated_at": "2026-11-27T02:50:12.123456Z"
}
```

### 错误响应

| 状态码 | 响应 | 触发条件 |
| --- | --- | --- |
| `401` | `{"detail":"令牌缺失、无效或已过期"}` | 平台令牌缺失、无效或已过期。 |
| `403` | `{"detail":"仅运维平台可以执行此操作"}` | 非运维平台调用。 |
| `422` | FastAPI 校验错误列表 | `enabled` 缺失、非严格布尔值或携带额外字段。 |
| `503` | `{"detail":"用户反馈存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"}` | Redis 连接或脚本执行失败。 |

### 请求示例

```bash
curl -X POST 'http://127.0.0.1:22000/middleware-service/api/feedbacks/channel-switch' \
  -H 'Authorization: Bearer <ops_platform_access_token>' \
  -H 'Content-Type: application/json' \
  -d '{"enabled":true}'
```

### 行为与边界

- 初始默认状态为 `enabled=false`、`batch_id=null`。
- 当前无未结清活跃批次时，设为 `enabled=true` 会自动生成全新的 `batch_id` 并开放提交。
- 存在未 `ack` 的活跃批次且当前为 `enabled=false` 时，重新设为 `enabled=true` 会恢复接收并**继续归入原 `batch_id`**，保留已有反馈与创建时间。
- 重复设置相同布尔值时幂等返回（`changed=false`），关闭状态下重复关闭不会凭空创建空批次。

---

## 探测反馈通道状态

`GET /middleware-service/api/feedbacks/channel-status`，供各业务平台探测当前全局反馈通道是否开放，并可按当前平台与 `userid` 查询用户在本批次是否已提交反馈。

### 认证方式

Header 必填 `Authorization: Bearer <platform_access_token>`，所有已认证活跃平台均可调用。

### 请求参数

无 path 参数、无请求体。

| 位置 | 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- | --- |
| query | `userid` | string | 否 | 1～128 字符，不能仅包含空白；传入时额外返回该用户在当前平台、当前活跃批次下是否已提交。 |

### 成功响应

状态码 `200`，`application/json`，响应头 `Cache-Control: no-store`：

```json
{
  "enabled": true,
  "batch_id": "2c91a4f7c9e74f63a849f1e9c210e305",
  "created_at": "2026-11-27T02:50:12.123456Z",
  "updated_at": "2026-11-27T02:50:12.123456Z",
  "has_submitted": false,
  "feedback_id": null
}
```

未传 `userid` 时，`has_submitted` 与 `feedback_id` 均为 `null`；传入 `userid` 且当前无活跃批次时，`has_submitted=false`、`feedback_id=null`。

### 错误响应

| 状态码 | 响应 | 触发条件 |
| --- | --- | --- |
| `401` | `{"detail":"令牌缺失、无效或已过期"}` | 平台令牌缺失、无效或已过期。 |
| `422` | FastAPI 校验错误列表 | `userid` 长度超限或仅包含空白字符。 |
| `503` | `{"detail":"用户反馈存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"}` | Redis 读取失败。 |

### 请求示例

```bash
curl 'http://127.0.0.1:22000/middleware-service/api/feedbacks/channel-status?userid=user-001' \
  -H 'Authorization: Bearer <platform_access_token>'
```

### 行为与边界

只读查询接口，不修改通道状态、不创建批次、不续期平台会话。

---

## 提交用户反馈

`POST /middleware-service/api/feedbacks/publish`，业务子平台提交单条用户反馈及可选截图附件至当前活跃批次。

### 认证方式

Header 必填 `Authorization: Bearer <business_platform_access_token>`，仅业务子平台可以调用；运维平台自身调用返回 `403`。

### 请求参数

无 path、query 参数；支持 `application/json`（无截图）和 `multipart/form-data`（可带截图）两种媒体类型，禁止未知字段。

| 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `userid` | string | 是 | 提交反馈的用户唯一标识，1～128 字符，不能纯空白。 |
| `page_url` | string | 是 | 触发反馈时的前端路由或页面路径，1～512 字符，不能纯空白。 |
| `page_title` | string | 否 | 页面标题，1～128 字符，不能纯空白；可省略或为 `null`。 |
| `category` | string | 是 | 枚举：`bug`（功能异常）、`feature`（需求建议）、`data_issue`（数据/内容异常）。 |
| `description` | string | 是 | 问题描述正文，1～2000 字符，不能纯空白。 |
| `suggestion` | string | 否 | 改进建议，1～2000 字符；可省略或为 `null`。 |
| `request_id` | string | 否 | 请求幂等重试标识，1～128 字符，不能纯空白；可省略或为 `null`。 |
| `files` | binary[] | 否 | 仅 `multipart/form-data` 支持；最多 `FEEDBACK_MAX_FILES`（默认 5）张，单张不超过 `FEEDBACK_MAX_FILE_BYTES`（默认 10 MiB）。 |
| `file_extensions` | string[] | 否 | 仅 `multipart/form-data` 支持；与 `files` 数量及顺序一一对应，仅允许小写无点后缀 `png`、`jpg`、`jpeg`、`webp`。 |

### 成功响应

状态码 `201`，`application/json`，响应头 `Cache-Control: no-store`：

```json
{
  "status": "published",
  "duplicate": false,
  "feedback": {
    "feedback_id": "9f8b3c1b2d4e4f709e8c33b4d2a19011",
    "batch_id": "2c91a4f7c9e74f63a849f1e9c210e305",
    "source_platform_code": "contract-pheno",
    "userid": "user-001",
    "page_url": "/contracts/detail",
    "page_title": "合同详情页",
    "category": "bug",
    "description": "点击导出按钮后页面无响应",
    "suggestion": "建议增加导出 loading 状态提示",
    "request_id": "req-001",
    "files": [
      {
        "file_id": "a1b2c3d4e5f64789a0b1c2d3e4f56789",
        "file_extension": "png"
      }
    ],
    "created_at": "2026-11-27T02:51:03.456789Z"
  }
}
```

### 错误响应

| 状态码 | 响应 | 触发条件 |
| --- | --- | --- |
| `401` | `{"detail":"令牌缺失、无效或已过期"}` | 平台令牌缺失、无效或已过期。 |
| `403` | `{"detail":"运维平台不能调用业务子平台反馈接口"}` | 运维平台调用该接口。 |
| `409` | `{"detail":"当前反馈通道未开启，暂不接收反馈"}` | 通道关闭或无活跃批次。 |
| `409` | `{"detail":{"message":"同一用户在当前批次及当前平台下已提交过反馈","feedback_id":"..."}}` | 同一批次、同一来源平台、同一 `userid` 已存在其他反馈记录。 |
| `409` | `{"detail":"同一平台、同一批次的 request_id 已用于不同反馈内容"}` | 相同 `request_id` 携带不同字段或图片内容。 |
| `413` | `{"detail":"单张反馈截图超过大小上限"}` | 单张图片超过 `FEEDBACK_MAX_FILE_BYTES`。 |
| `415` | `{"detail":"只支持 application/json 或 multipart/form-data"}` | 请求头 `Content-Type` 不支持。 |
| `422` | FastAPI 校验错误或业务 `detail` | 字段不合法、附件与后缀数量不匹配、超 5 张或后缀不在白名单内。 |
| `429` | `{"detail":"当前活跃反馈批次已达到容量上限"}` | 批次暂存条数达到 `FEEDBACK_MAX_ITEMS_PER_BATCH`。 |
| `503` | `{"detail":"反馈截图保存或冗余文件清理失败，请使用相同 request_id 重试"}` | 磁盘写入/清理异常或 Redis 不可用。 |

### 请求示例

```bash
curl -X POST 'http://127.0.0.1:22000/middleware-service/api/feedbacks/publish' \
  -H 'Authorization: Bearer <business_platform_access_token>' \
  -F 'userid=user-001' \
  -F 'page_url=/contracts/detail' \
  -F 'category=bug' \
  -F 'description=点击导出按钮后页面无响应' \
  -F 'file_extensions=png' \
  -F 'files=@./screenshot.png'
```

### 行为与边界

- 通道未开启时在任何文件落盘前直接拒绝；参数校验、`409`、`413`、`429` 拦截或幂等命中重复请求均不会在 `data/feedback/file/` 残留多余文件。
- 同一 `batch_id` 内，同一个 `(source_platform_code, userid)` 由 Redis Lua 脚本原子强制限提交 1 条；同一用户在不同的业务平台可各自提交 1 条，结清进入新批次后可重新提交。

---

## 整批拉取当前活跃反馈

`POST /middleware-service/api/feedbacks/pull`，由运维平台拉取当前尚未 `ack` 的活跃批次元数据与按来源平台分组的反馈列表。

### 认证方式

Header 必填 `Authorization: Bearer <ops_platform_access_token>`，仅运维平台可以调用，其他平台返回 `403`。

### 请求参数

无 path、query 参数；请求体可选，媒体类型 `application/json`，禁止额外字段：

| body 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `platform_code` | string | 否 | 必须为 `platform.yaml` 中已配置的平台代号；省略或为 `null` 时返回全部平台分组。 |

### 成功响应

- 当前存在未结清活跃批次时返回 `200`，`application/json`，响应头 `Cache-Control: no-store`：

```json
{
  "batch_id": "2c91a4f7c9e74f63a849f1e9c210e305",
  "enabled": false,
  "created_at": "2026-11-27T02:50:12.123456Z",
  "updated_at": "2026-11-27T02:55:00.000000Z",
  "total_count": 1,
  "platform_counts": {
    "contract-pheno": 1
  },
  "platforms": {
    "contract-pheno": [
      {
        "feedback_id": "9f8b3c1b2d4e4f709e8c33b4d2a19011",
        "batch_id": "2c91a4f7c9e74f63a849f1e9c210e305",
        "source_platform_code": "contract-pheno",
        "userid": "user-001",
        "page_url": "/contracts/detail",
        "page_title": null,
        "category": "bug",
        "description": "点击导出按钮后页面无响应",
        "suggestion": null,
        "request_id": "req-001",
        "files": [],
        "created_at": "2026-11-27T02:51:03.456789Z"
      }
    ]
  }
}
```

- 当前不存在尚未 `ack` 的活跃批次时返回 `204 No Content`，响应头 `Cache-Control: no-store`，无响应体。

### 错误响应

| 状态码 | 响应 | 触发条件 |
| --- | --- | --- |
| `401` | `{"detail":"令牌缺失、无效或已过期"}` | 平台令牌缺失、无效或已过期。 |
| `403` | `{"detail":"仅运维平台可以执行此操作"}` | 非运维平台调用。 |
| `422` | FastAPI 校验错误或业务 `detail` | `platform_code` 格式不合法、未配置或携带额外字段。 |
| `503` | `{"detail":"用户反馈存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"}` | Redis 读取失败。 |

### 请求示例

```bash
curl -X POST 'http://127.0.0.1:22000/middleware-service/api/feedbacks/pull' \
  -H 'Authorization: Bearer <ops_platform_access_token>' \
  -H 'Content-Type: application/json' \
  -d '{"platform_code":"contract-pheno"}'
```

### 行为与边界

只读幂等接口：在调用[结批确认并清理反馈批次](#结批确认并清理反馈批次)之前，无论重复调用多少次 `pull`，均完整返回当前批次全部数据，不会隐藏或删除记录。

---

## 结批确认并清理反馈批次

`POST /middleware-service/api/feedbacks/ack`，由运维平台在整批修复与重部署完成后，一次性清除本批反馈缓存、唯一性索引及磁盘截图附件。

### 认证方式

Header 必填 `Authorization: Bearer <ops_platform_access_token>`，仅运维平台可以调用，其他平台返回 `403`。

### 请求参数

无 path、query 参数，媒体类型为 `application/json`，禁止额外字段：

| body 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `batch_id` | string | 是 | 要结清的批次标识，1～128 字符，不能纯空白，须与当前活跃 `batch_id` 一致。 |

### 成功响应

状态码 `200`，`application/json`，响应头 `Cache-Control: no-store`：

```json
{
  "batch_id": "2c91a4f7c9e74f63a849f1e9c210e305",
  "status": "acknowledged",
  "duplicate": false,
  "deleted_feedback_count": 12,
  "deleted_file_count": 5
}
```

### 错误响应

| 状态码 | 响应 | 触发条件 |
| --- | --- | --- |
| `401` | `{"detail":"令牌缺失、无效或已过期"}` | 平台令牌缺失、无效或已过期。 |
| `403` | `{"detail":"仅运维平台可以执行此操作"}` | 非运维平台调用。 |
| `409` | `{"detail":"反馈通道仍处于开启状态，请先关闭通道后再执行结批清理"}` | 当前通道仍为 `enabled=true`。 |
| `409` | `{"detail":"指定 batch_id 不存在或与当前未结清活跃批次不匹配"}` | 批次已过期结清或 `batch_id` 不匹配。 |
| `422` | FastAPI 校验错误列表 | `batch_id` 缺失、纯空白或携带额外字段。 |
| `503` | `{"detail":"批次缓存已清除但部分截图清理失败，请重试相同 ack 完成清理"}` | 磁盘文件删除异常或 Redis 不可用。 |

### 请求示例

```bash
curl -X POST 'http://127.0.0.1:22000/middleware-service/api/feedbacks/ack' \
  -H 'Authorization: Bearer <ops_platform_access_token>' \
  -H 'Content-Type: application/json' \
  -d '{"batch_id":"2c91a4f7c9e74f63a849f1e9c210e305"}'
```

### 行为与边界

- 前置强制要求通道必须已关闭（`enabled=false`），防止边清理边写入图片产生竞态。
- 结批后活跃批次指针重置，后续再次开启通道将进入全新批次；本次清理**不影响**下行处理结果队列中任何尚未被子平台消费的消息。
- 结批回执在 `FEEDBACK_BATCH_ACK_RECEIPT_TTL_SECONDS`（默认 86400 秒）内保留，重复调用返回 `duplicate=true` 并补齐遗漏的文件清理。

---

## 发布反馈处理结果

`POST /middleware-service/api/feedback-results/publish`，由运维平台将单条用户反馈的处理结论投递至目标业务子平台的独立 FIFO 结果队列。

### 认证方式

Header 必填 `Authorization: Bearer <ops_platform_access_token>`，仅运维平台可以调用，其他平台返回 `403`。

### 请求参数

无 path、query 参数，媒体类型为 `application/json`，禁止额外字段：

| body 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `target_platform_code` | string | 是 | 接收结果的目标业务子平台代号，必须在 `platform.yaml` 中配置且不能为运维平台自身。 |
| `feedback_id` | string | 是 | 对应的原用户反馈唯一标识，1～128 字符，不能纯空白。 |
| `userid` | string | 是 | 原提交反馈的用户唯一标识，1～128 字符，不能纯空白。 |
| `status` | string | 是 | 枚举：`resolved`（已修复）、`rejected`（驳回）、`deferred`（本轮暂缓）。 |
| `description` | string | 是 | 处理结果说明，最多 2000 字符；当 `status == "rejected"` 时必须为非空且非纯空白字符串，其他状态允许空字符串 `""`。 |

### 成功响应

状态码 `201`，`application/json`，响应头 `Cache-Control: no-store`：

```json
{
  "message_id": "f4c12a08b9d04e329f6e1a2b3c4d5e6f",
  "status": "published",
  "message": {
    "message_id": "f4c12a08b9d04e329f6e1a2b3c4d5e6f",
    "target_platform_code": "contract-pheno",
    "feedback_id": "9f8b3c1b2d4e4f709e8c33b4d2a19011",
    "userid": "user-001",
    "status": "resolved",
    "description": "已修复合同导出按钮无响应问题并完成发布。",
    "created_at": "2026-11-27T03:10:00.123456Z"
  }
}
```

### 错误响应

| 状态码 | 响应 | 触发条件 |
| --- | --- | --- |
| `401` | `{"detail":"令牌缺失、无效或已过期"}` | 平台令牌缺失、无效或已过期。 |
| `403` | `{"detail":"仅运维平台可以执行此操作"}` | 非运维平台调用。 |
| `409` | `{"detail":{"message":"目标平台队列中仍存在该 feedback_id 尚未确认的处理结果","message_id":"..."}}` | 同 `(target_platform_code, feedback_id)` 尚有未确认的结果消息。 |
| `422` | FastAPI 校验错误或业务 `detail` | 目标平台未配置、目标为运维平台自身、`rejected` 缺少非空白说明或字段不合法。 |
| `429` | `{"detail":"目标平台的反馈处理结果队列已达到容量上限"}` | 目标平台待处理结果达到 `FEEDBACK_RESULT_MAX_PER_PLATFORM`。 |
| `503` | `{"detail":"用户反馈存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"}` | Redis 写入失败。 |

### 请求示例

```bash
curl -X POST 'http://127.0.0.1:22000/middleware-service/api/feedback-results/publish' \
  -H 'Authorization: Bearer <ops_platform_access_token>' \
  -H 'Content-Type: application/json' \
  -d '{
    "target_platform_code": "contract-pheno",
    "feedback_id": "9f8b3c1b2d4e4f709e8c33b4d2a19011",
    "userid": "user-001",
    "status": "resolved",
    "description": "已修复合同导出按钮无响应问题并完成发布。"
  }'
```

### 行为与边界

下行队列按 `target_platform_code` 独立维护，不按 `batch_id` 隔离。目标子平台调用[确认反馈处理结果](#确认反馈处理结果)后，才允许为同一 `feedback_id` 再次投递更新结果。

---

## 认领一条反馈处理结果

`POST /middleware-service/api/feedback-results/pull`，业务子平台从本平台独立 FIFO 结果队列中认领 1 条待处理的反馈结果。

### 认证方式

Header 必填 `Authorization: Bearer <business_platform_access_token>`，仅业务子平台可以调用；运维平台调用返回 `403`。目标队列严格取自调用方平台令牌。

### 请求参数

无 path、query 参数，无需请求体。

### 成功响应

- 队列中存在待处理消息时返回 `200`，`application/json`，响应头 `Cache-Control: no-store`：

```json
{
  "message": {
    "message_id": "f4c12a08b9d04e329f6e1a2b3c4d5e6f",
    "target_platform_code": "contract-pheno",
    "feedback_id": "9f8b3c1b2d4e4f709e8c33b4d2a19011",
    "userid": "user-001",
    "status": "resolved",
    "description": "已修复合同导出按钮无响应问题并完成发布。",
    "created_at": "2026-11-27T03:10:00.123456Z"
  },
  "lease_expires_at": "2026-11-27T03:15:00.123000Z"
}
```

- 本平台队列为空时返回 `204 No Content`，响应头 `Cache-Control: no-store`，无响应体。

### 错误响应

| 状态码 | 响应 | 触发条件 |
| --- | --- | --- |
| `401` | `{"detail":"令牌缺失、无效或已过期"}` | 平台令牌缺失、无效或已过期。 |
| `403` | `{"detail":"运维平台不能调用业务子平台反馈接口"}` | 运维平台调用该接口。 |
| `503` | `{"detail":"用户反馈存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"}` | Redis 读取失败。 |

### 请求示例

```bash
curl -X POST 'http://127.0.0.1:22000/middleware-service/api/feedback-results/pull' \
  -H 'Authorization: Bearer <business_platform_access_token>'
```

### 行为与边界

每次最多返回 1 条消息。在完成 `ack` 之前（或租约 `FEEDBACK_RESULT_LEASE_SECONDS` 内），同一平台重复调用 `pull` 会返回同一条待确认消息并延长租约；租约过期后该消息自动回到队头等待重新认领，避免子平台处理中断造成丢失。

---

## 确认反馈处理结果

`POST /middleware-service/api/feedback-results/ack`，业务子平台在完成本地落库或用户通知后，正式确认移除已认领的处理结果消息。

### 认证方式

Header 必填 `Authorization: Bearer <business_platform_access_token>`，仅业务子平台可以调用；运维平台调用返回 `403`。

### 请求参数

无 path、query 参数，媒体类型为 `application/json`，禁止额外字段：

| body 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `message_id` | string | 是 | 当前认领到的结果消息唯一标识，1～128 字符，不能纯空白。 |

### 成功响应

状态码 `200`，`application/json`，响应头 `Cache-Control: no-store`：

```json
{
  "message_id": "f4c12a08b9d04e329f6e1a2b3c4d5e6f",
  "status": "acknowledged",
  "duplicate": false
}
```

### 错误响应

| 状态码 | 响应 | 触发条件 |
| --- | --- | --- |
| `401` | `{"detail":"令牌缺失、无效或已过期"}` | 平台令牌缺失、无效或已过期。 |
| `403` | `{"detail":"运维平台不能调用业务子平台反馈接口"}` | 运维平台调用该接口。 |
| `409` | `{"detail":"该 message_id 不是当前平台待确认的反馈处理结果"}` | 尚未 `pull`、已过期被重领或与当前待确认消息不匹配。 |
| `422` | FastAPI 校验错误列表 | `message_id` 缺失、纯空白或携带额外字段。 |
| `503` | `{"detail":"用户反馈存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"}` | Redis 写入失败。 |

### 请求示例

```bash
curl -X POST 'http://127.0.0.1:22000/middleware-service/api/feedback-results/ack' \
  -H 'Authorization: Bearer <business_platform_access_token>' \
  -H 'Content-Type: application/json' \
  -d '{"message_id":"f4c12a08b9d04e329f6e1a2b3c4d5e6f"}'
```

### 行为与边界

确认成功后，队列数据与同 `(target_platform_code, feedback_id)` 去重占位一并移除；回执在 `FEEDBACK_RESULT_RECEIPT_TTL_SECONDS`（默认 86400 秒）内保留，重复调用同一 `message_id` 幂等返回 `duplicate=true`。
