# 主 Agent 双向消息总线 API

面向中央指挥台（`ops-platform`）与各业务应用主 Agent（如 `idea-garden`）之间的**应用无关（App-Agnostic）双向异步消息总线**（`agent-channel`）契约，支持线性对话、`proposal` 方案申请、引用回复锚点以及纯 PDF 临时附件安全中转。架构与 Redis 实现见[主 Agent 双向消息总线服务](../capability/application/agent-channel.md)。

## 接口目录

| 接口 | 方法 | 完整路径 |
| --- | --- | --- |
| [业务应用发布上行消息](#业务应用发布上行消息) | `POST` | `/middleware-service/api/agent-channel/to-ops/publish` |
| [运维平台认领上行消息](#运维平台认领上行消息) | `POST` | `/middleware-service/api/agent-channel/to-ops/pull` |
| [运维平台确认上行消息](#运维平台确认上行消息) | `POST` | `/middleware-service/api/agent-channel/to-ops/ack` |
| [运维平台发布下行消息](#运维平台发布下行消息) | `POST` | `/middleware-service/api/agent-channel/to-app/publish` |
| [业务应用认领下行消息](#业务应用认领下行消息) | `POST` | `/middleware-service/api/agent-channel/to-app/pull` |
| [业务应用确认下行消息](#业务应用确认下行消息) | `POST` | `/middleware-service/api/agent-channel/to-app/ack` |
| [预上传纯 PDF 临时附件](#预上传纯-pdf-临时附件) | `POST` | `/middleware-service/api/agent-channel/files/upload` |
| [下载已授权的临时 PDF 附件](#下载已授权的临时-pdf-附件) | `GET` | `/middleware-service/api/agent-channel/files/{file_id}` |

---

## 通用约定与权限矩阵

全部 8 个接口均强制在 Header 携带平台会话令牌：`Authorization: Bearer <platform_access_token>`，并固定返回 `Cache-Control: no-store`。调用方 `platform_code` 严格从平台会话令牌解析，禁止客户端在请求体中伪造来源或消费方字段。

| 接口 | 允许调用方 | 禁止调用方与状态码 |
| --- | --- | --- |
| `to-ops/publish` | 非 `ops-platform` 且在 YAML 开启 `supports_agent_channel: true` 的应用（并受 `AGENT_CHANNEL_ALLOWED_PLATFORMS` 可选叠加约束） | `ops-platform`、未开启 `supports_agent_channel` 或未授权应用返回 `403` |
| `to-ops/pull` / `to-ops/ack` | 仅 `FEEDBACK_OPS_PLATFORM_CODE`（默认 `ops-platform`，无需开启 `supports_agent_channel`） | 其他任何平台返回 `403` |
| `to-app/publish` | 仅 `FEEDBACK_OPS_PLATFORM_CODE`（默认 `ops-platform`）；目标应用须已注册且 `supports_agent_channel: true` | 非运维平台或目标未开启接入返回 `403`（目标未注册返回 `404`） |
| `to-app/pull` / `to-app/ack` | 非 `ops-platform` 且开启 `supports_agent_channel: true` 的应用（仅操作 `to-app:{platform_code}`） | `ops-platform`、未开启 `supports_agent_channel` 或未授权应用返回 `403` |
| `files/upload` | `ops-platform` 与开启 `supports_agent_channel: true` 的授权业务应用 | 未开启 `supports_agent_channel` 或未授权应用返回 `403` |
| `files/{file_id}` | 仅该文件上传方或已通过 `publish` 绑定的目标消费方 | 其他平台返回 `403` |

- **全局无映射 `message_id`**：发送方先行生成全局唯一 `message_id`（正则 `^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$`，长度 `8..128`），中间件直接作为主键、租约键、确认键和去重键复用，方便双方在任意时刻通过 `reply_to_message_id` 互相引用。
- **双阶段幂等**：同一 `(channel, message_id)` 且载荷 SHA-256 一致重投返回 `201 Created` 与 `"duplicate": true`（回填原 `seq` 与 `created_at`）；同一 `message_id` 携带不同载荷内容（含 `attachment_file_ids` 变更）返回 `409 Conflict`。

---

## 业务应用发布上行消息

`POST /middleware-service/api/agent-channel/to-ops/publish`，业务应用主 Agent 向中央指挥台发送常规汇报、回复或正式提案（`proposal`）。

### 请求参数

`application/json`，禁止额外字段：

| 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `message_id` | string | 是 | 长度 `8..128`，匹配 `^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$`。 |
| `message_type` | string | 是 | 枚举：`message` \| `proposal`。 |
| `content` | string | 是 | Markdown 正文（UTF-8 上限由 `AGENT_CHANNEL_MAX_CONTENT_BYTES` 控制，默认 `256 KiB`）。`proposal` 必须去空白非空且以 `---` Markdown Frontmatter 块开头；`message` 在无附件时必须去空白非空，有附件时允许空字符串 `""`。 |
| `attachment_file_ids` | string[] | 否 | 默认 `[]`，最多 `AGENT_CHANNEL_MAX_ATTACHMENTS_PER_MESSAGE`（默认 `5`）个去重 `file_id`；每个文件须由当前调用方上传且未绑定其他消息。 |
| `reply_to_message_id` | string \| null | 否 | 被引用的历史消息 `message_id`（格式同 `message_id`），仅作格式校验并原样透传。 |
| `sent_at` | string | 是 | 带时区的 ISO-8601 时间戳（拒绝数字/布尔值和无时区时间）。 |

### 成功响应（`201 Created`）

```json
{
  "message_id": "msg_ig_01JFB8K9P2X7Y3M4N5Q6R7S8T9",
  "source_platform_code": "idea-garden",
  "seq": 1024,
  "status": "published",
  "duplicate": false,
  "attachment_count": 1,
  "created_at": "2026-12-15T06:30:01.123456Z"
}
```

### 错误响应

`401`（平台令牌无效）、`403`（`ops-platform`、未授权应用或绑定他人 PDF）、`404`（`file_id` 不存在或已过期）、`409`（同 `message_id` 载荷冲突或 `file_id` 已被绑定）、`413`（`content` 超出 `256 KiB`）、`422`（格式错误或缺少 Frontmatter）、`503`（队列达到 `AGENT_CHANNEL_MAX_QUEUE_DEPTH` 上限或 Redis 不可用）。

---

## 运维平台认领上行消息

`POST /middleware-service/api/agent-channel/to-ops/pull`，无请求体；仅 `ops-platform` 调用。

### 响应

- 队列无可用消息（且无已过期可回收租约）时返回 `204 No Content`。
- 认领成功返回 `200 OK`：

```json
{
  "message": {
    "message_id": "msg_ig_01JFB8K9P2X7Y3M4N5Q6R7S8T9",
    "source_platform_code": "idea-garden",
    "seq": 1024,
    "message_type": "proposal",
    "content": "---\ntype: proposal\ntitle: 拆分持续积累原则校验粒度\n---\n\n正文",
    "attachments": [
      {
        "file_id": "file_01JFB8J5A1B2C3D4E5F6G7H8J9",
        "filename": "2026-W50-卡点分析报告.pdf",
        "mime_type": "application/pdf",
        "size_bytes": 482910,
        "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
      }
    ],
    "reply_to_message_id": null,
    "sent_at": "2026-12-15T14:30:00+08:00",
    "created_at": "2026-12-15T06:30:01.123456Z"
  },
  "lease_expires_at": "2026-12-15T06:31:01.100000Z"
}
```

无附件时 `attachments` 固定返回 `[]`。若客户端拉取后超过 `AGENT_CHANNEL_LEASE_SECONDS` 未 `ack`，下一次 `pull` 将自动重新认领到该消息并续期租约。

---

## 运维平台确认上行消息

`POST /middleware-service/api/agent-channel/to-ops/ack`，仅 `ops-platform` 调用。必须在**本地收件箱落盘且所有附件 PDF 下载校验完成后**调用。

- **请求体（JSON）**：`{"message_id": "msg_ig_01JFB8K9P2X7Y3M4N5Q6R7S8T9"}`
- **成功响应（`200 OK`）**：`{"message_id": "...", "status": "acknowledged", "duplicate": false}`（去重窗口内重复确认返回 `duplicate: true`）。
- **错误响应**：未处于在途且不在去重窗口内返回 `404`。确认后中间件同步释放绑定临时 PDF 元数据与磁盘文件。

---

## 运维平台发布下行消息

`POST /middleware-service/api/agent-channel/to-app/publish`，仅 `ops-platform` 调用，向指定应用专属下行队列投递指令、回复或 Guidance。

### 请求参数

`application/json`，禁止额外字段：

| 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `target_platform_code` | string | 是 | 目标应用代号，须匹配平台代号正则、已在 `platform.yaml` 注册、开启 `supports_agent_channel: true` 且不能为运维平台自身（未注册返回 `404`，未开启 `supports_agent_channel` 返回 `403`，指向自身返回 `422`）。 |
| `message_id` | string | 是 | 长度 `8..128`，匹配 `^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$`。 |
| `message_type` | string | 否 | 固定为 `message`（默认值）。 |
| `content` | string | 是 | Markdown 正文；无附件时必须去空白非空，有附件时允许空字符串 `""`，UTF-8 上限同上行。 |
| `attachment_file_ids` | string[] | 否 | 默认 `[]`；必须全部由 `ops-platform` 预上传且未绑定，绑定后自动授权给 `target_platform_code` 下载。 |
| `reply_to_message_id` | string \| null | 否 | 可选引用历史消息 ID。 |
| `sender` | object \| null | 否 | 可选操作人信息 `{"userid": "...", "username": "..."}`。 |
| `sent_at` | string | 是 | 带时区的 ISO-8601 时间戳。 |

### 成功响应（`201 Created`）

```json
{
  "message_id": "msg_ops_01JFB8Q0W1E2R3T4Y5U6I7O8P9",
  "target_platform_code": "idea-garden",
  "seq": 88,
  "status": "published",
  "duplicate": false,
  "attachment_count": 0,
  "created_at": "2026-12-15T07:10:01.123456Z"
}
```

---

## 业务应用认领下行消息

`POST /middleware-service/api/agent-channel/to-app/pull`，无请求体；由非运维的已注册业务应用调用，中间件根据 Bearer 令牌自动路由到 `to-app:{platform_code}`。

- 队列为空返回 `204 No Content`；认领成功返回 `200 OK`（含 `message` 与 `lease_expires_at`），`message` 中包含 `target_platform_code`、`seq`、`attachments`（默认 `[]`）、`reply_to_message_id`、`sender`、`sent_at`、`created_at`。

---

## 业务应用确认下行消息

`POST /middleware-service/api/agent-channel/to-app/ack`，由业务应用调用，严格核验 `message_id` 必须属于当前平台自身 `to-app:{platform_code}` 的已认领条目。

- **请求体（JSON）**：`{"message_id": "msg_ops_01JFB8Q0W1E2R3T4Y5U6I7O8P9"}`
- **成功响应（`200 OK`）**：`{"message_id": "...", "status": "acknowledged", "duplicate": false}`。
- 试图确认其他应用队列中的消息或未知 ID 返回 `404 Not Found`。

---

## 预上传纯 PDF 临时附件

`POST /middleware-service/api/agent-channel/files/upload`，`ops-platform` 与允许接入总线的业务应用在发布消息前预上传单个 PDF 附件。

- **请求格式**：`multipart/form-data`，必须且仅包含单个文件字段 `file`。
- **严格校验**：
  - 清洗后的文件名必须以 `.pdf` 结尾；`Content-Type` 必须为 `application/pdf`；内容前 5 字节必须为 `%PDF-`（否则返回 `415 Unsupported Media Type`）；
  - `0` 字节空文件返回 `422`；超出 `AGENT_CHANNEL_MAX_FILE_BYTES`（默认 `20 MiB`）返回 `413`。
- **成功响应（`201 Created`）**：

```json
{
  "file_id": "file_01JFB8J5A1B2C3D4E5F6G7H8J9",
  "filename": "2026-W50-卡点分析报告.pdf",
  "mime_type": "application/pdf",
  "size_bytes": 482910,
  "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
  "expires_at": "2026-12-15T07:30:00.123456Z"
}
```

---

## 下载已授权的临时 PDF 附件

`GET /middleware-service/api/agent-channel/files/{file_id}`，流式返回 PDF 原始二进制流。

- **权限控制**：未绑定消息前仅允许上传方下载；随消息 `publish` 绑定后，仅允许上传方与该消息对应的目标消费方下载（其余已认证平台一律返回 `403 Forbidden`）。
- **响应头**：`Content-Type: application/pdf`、`Content-Disposition: attachment; filename="..."; filename*=UTF-8''...`、`X-File-Sha256: <sha256>`、`Content-Length: <size_bytes>`、`Cache-Control: no-store`、`X-Content-Type-Options: nosniff`。

---

## 统一状态码说明

| 状态码 | 适用场景 |
| --- | --- |
| `200` | `pull` 认领成功、`ack` 确认成功（含去重窗口内重复确认）或 PDF 下载成功 |
| `201` | `publish` 入队成功（含同载荷幂等重投 `duplicate=true`）或 PDF 预上传成功 |
| `204` | `pull` 时队列无可用消息 |
| `401` | 平台 Bearer Token 缺失、无效或已过期 |
| `403` | 跨角色调用、未在允许白名单内的应用、或越权绑定/下载他人 PDF |
| `404` | `to-app/publish` 目标平台未注册、`ack` 消息不存在，或引用/下载的 `file_id` 不存在/已过期 |
| `409` | 同 `message_id` 携带不同载荷内容重复投递，或试图绑定已被其他消息占用的 `file_id` |
| `413` | `content` UTF-8 字节数超限或上传 PDF 超过单文件大小上限 |
| `415` | 上传文件非 `.pdf`、`application/pdf` 或缺少 `%PDF-` 魔数，或上传接口非 `multipart/form-data` |
| `422` | 字段校验失败、`proposal` 缺 Frontmatter、无附件空正文、`target_platform_code` 指向 `ops-platform` 或 0 字节文件 |
| `503` | 队列积压达到安全上限（`AGENT_CHANNEL_MAX_QUEUE_DEPTH`）或 Redis/磁盘存储暂不可用 |
