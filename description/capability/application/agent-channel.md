# 主 Agent 双向消息总线服务

本模块为 `ops-platform`（中央指挥台）与各业务应用主 Agent 提供应用无关（App-Agnostic）的双向异步消息总线（`agent-channel`），基于 Redis + Lua FIFO 租约队列与临时 PDF 磁盘中转目录实现，不依赖 RabbitMQ 流拓扑。对外 HTTP 契约见[主 Agent 双向消息总线 API](../../api/agent-channel.md)。

---

## 1. 双向通道拓扑与隔离

```mermaid
flowchart LR
    APP1["业务应用 A 主 Agent"] -->|"to-ops/publish"| QUP["上行全局队列 to-ops"]
    APP2["业务应用 B 主 Agent"] -->|"to-ops/publish"| QUP
    QUP -->|"to-ops/pull & ack"| OPS["ops-platform（中央指挥台）"]
    OPS -->|"to-app/publish（target=app-a）"| QDOWN1["下行隔离队列 to-app:app-a"]
    OPS -->|"to-app/publish（target=app-b）"| QDOWN2["下行隔离队列 to-app:app-b"]
    QDOWN1 -->|"to-app/pull & ack"| APP1
    QDOWN2 -->|"to-app/pull & ack"| APP2
```

- **上行全局队列（`to-ops`）**：所有允许接入的业务应用共用上行队列投递，`source_platform_code` 严格从 Bearer 平台令牌提取，禁止请求体伪造。非运维业务应用必须在 `platform.yaml` 显式配置 `supports_agent_channel: true` 方可接入（`ops-platform` 作为中央指挥台无需配置该标记；未开启的业务应用在调用上行发送、下行拉取确认、PDF 预上传或作为下行目标时均返回 `403`；可选环境变量 `AGENT_CHANNEL_ALLOWED_PLATFORMS` 在开启该标记的基础上进一步收窄白名单）。
- **下行按应用物理隔离（`to-app:{platform_code}`）**：每个业务应用独占一条队列与序号空间，某应用短时离线或堆积不会阻塞其他应用主 Agent。
- **无映射引用锚点**：发送方预先生成全局唯一 `message_id`，中间件直接复用为队列主键与去重键，同时通过 Redis `INCR` 为每条队列分配严格单调的整数 `seq`。

---

## 2. Redis 键空间与 Lua 原子机制

实现位于 [redis_agent_channel.py](../../../app/infrastructure/redis_agent_channel.py)，按 `<channel>`（`to-ops` 或 `to-app:{platform_code}`）组织键值：

| Key 模式 | 类型 | 职责说明 |
| --- | --- | --- |
| `<prefix>:agent_channel:<channel>:seq` | String | 队列单调递增序号计数器（`INCR`） |
| `<prefix>:agent_channel:<channel>:ready` | List | 待投递 `message_id` FIFO 队列（`RPUSH` / `LPOP`） |
| `<prefix>:agent_channel:<channel>:inflight` | ZSet | 已认领未 `ack` 的在途消息（`score=lease_expires_at_ms`） |
| `<prefix>:agent_channel:<channel>:payload` | Hash | `message_id -> 原始 UTF-8 JSON 正文`（Lua 不做 `cjson` 编解码，保留完整原文） |
| `<prefix>:agent_channel:<channel>:meta` | Hash | `message_id -> {seq, created_at_unix, file_ids, attachments}` |
| `<prefix>:agent_channel:<channel>:dedup:<message_id>` | String (TTL) | 发布幂等记录（`fingerprint`、`seq`、`created_at_unix`、`attachment_count`） |
| `<prefix>:agent_channel:<channel>:acked:<message_id>` | String (TTL) | 已确认记录，在 `AGENT_CHANNEL_DEDUP_TTL_SECONDS` 内支持幂等 `ack` |
| `<prefix>:agent_channel:file:<file_id>` | String (TTL) | PDF 元信息与归属绑定状态（`uploader`、`consumer`、`bound_channel`、`bound_message_id`） |

### 原子流转与恢复约定

- **Publish Lua**：先校验 `dedup`（指纹一致幂等返回 `duplicate=true`、不一致返回 `409`）与深度上限 `LLEN(ready) + ZCARD(inflight) < max_queue_depth`（满队返回 `503`），再全量预检 `attachment_file_ids` 必须存在、归属当前上传方且未绑定其他消息，全部通过后原子更新文件绑定与 `file_ttl` 并写入消息队列。
- **Pull Lua**：优先从 `inflight` 中按 `ZRANGEBYSCORE` 查找已过期租约（`score <= now`），命中即原子续期 `now + lease_seconds` 并重新投递；无过期租约时再从 `ready` 头部 `LPOP` 并写入 `inflight`。
- **Ack Lua**：从 `inflight`、`payload`、`meta` 中原子清理消息并写入 `acked` 去重标记；对绑定在本 `(channel, message_id)` 上的全部文件元信息键执行 `DEL`，并将待清理 `file_id` 列表返回服务端立即删除磁盘文件。

---

## 3. 纯 PDF 中转与孤儿文件定期清理

实现位于 [agent_channel_file.py](../../../app/service/agent_channel_file.py) 与 [agent_channel.py](../../../app/service/agent_channel.py)：

- 上传严格校验：`sanitize_pdf_filename` 强制 `.pdf` 扩展名、`Content-Type == application/pdf`、流式校验前 5 字节必须为 `%PDF-` 魔数，并校验 `0` 字节空文件与 `AGENT_CHANNEL_MAX_FILE_BYTES`（默认 `20 MiB`）上限。
- 磁盘文件命名严格收敛为 `<file_dir>/file_<32位hex>.pdf`，下载时使用 `os.O_RDONLY | O_NOFOLLOW` 防止符号链接越权。
- 应用启动后通过后台异步任务 `run_janitor()` 周期性扫描 `AGENT_CHANNEL_FILE_DIR`，若磁盘 PDF 修改时间超过宽限期且 Redis 中对应元信息键已过期或被删除，则物理清理孤儿文件。
- 所有结构化运行日志仅记录 `message_id`、`file_id`、源/目标平台代号、`message_type`、`seq`、`byte_length` 与状态码，绝不打印平台令牌或消息 `content` 正文。

---

## 4. 环境配置参数

配置加载位于 [agent_channel.py](../../../app/config/agent_channel.py)：

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AGENT_CHANNEL_LEASE_SECONDS` | `60` | 单条消息认领租约时长（秒） |
| `AGENT_CHANNEL_DEDUP_TTL_SECONDS` | `604800` | 发布与确认幂等保留期（秒，默认 7 天，不得小于租约） |
| `AGENT_CHANNEL_MAX_CONTENT_BYTES` | `262144` | 单条消息 `content` UTF-8 字节上限（默认 256 KiB） |
| `AGENT_CHANNEL_MAX_QUEUE_DEPTH` | `10000` | 单队列待投递与在途总数上限，超出返回 `503` |
| `AGENT_CHANNEL_ALLOWED_PLATFORMS` | 空 | 逗号分隔的允许接入业务平台白名单，留空允许全部已注册非运维平台 |
| `AGENT_CHANNEL_FILE_DIR` | `data/agent-channel-files` | 临时 PDF 磁盘目录（相对路径按项目根目录解析） |
| `AGENT_CHANNEL_MAX_FILE_BYTES` | `20971520` | 单个 PDF 附件大小上限（默认 20 MiB） |
| `AGENT_CHANNEL_MAX_ATTACHMENTS_PER_MESSAGE` | `5` | 单条消息最多附带的 PDF 数量 |
| `AGENT_CHANNEL_UNBOUND_FILE_TTL_SECONDS` | `3600` | 上传后未绑定消息前的临时 PDF 有效期（秒） |
| `AGENT_CHANNEL_FILE_TTL_SECONDS` | `604800` | 绑定消息后的临时 PDF 最长保留期（秒，不得小于租约） |
| `AGENT_CHANNEL_JANITOR_INTERVAL_SECONDS` | `300` | 孤儿临时 PDF 扫描清理周期（秒） |

---

## 5. 验证记录

2026-12-15 使用本机 Redis、随机测试前缀、临时磁盘目录与真实 ASGI 路由完成本机忽略测试 `tests/test_agent_channel.py` 及相关回归（共 32 项测试全部通过），覆盖八个接口的 `401/403` 角色互斥、来源防伪造与可选平台白名单、上行全局与下行按应用物理隔离、无映射 `message_id` 与单调 `seq`、双阶段幂等（同载荷 `201 duplicate=true`、篡改 `409`、重复 `ack`）、租约到期回收、队列上限 `503`、`proposal` Frontmatter 与正文字节上限校验、纯 PDF 校验（`.pdf` / `application/pdf` / `%PDF-` / 空文件 / 超上限）、防劫持绑定与隔离下载、确认后释放与孤儿文件定期清理、日志脱敏、OpenAPI 全字段描述检查及前序模块回归；测试结束后自动清理全部测试前缀及临时目录。
