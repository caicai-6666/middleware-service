# 用户反馈与结果队列服务

本模块为知更生态半自动化运维平台（`ops-platform`）与各业务子平台提供「上行用户反馈批次暂存」与「下行反馈处理结果队列」两项能力，完全基于项目现有的异步 Redis + Lua 原子脚本实现，不改动 RabbitMQ Stream 初始化拓扑。对外 HTTP 契约见[用户反馈与处理结果 API](../../api/feedback.md)与[读取用户反馈截图](../../api/resource.md#读取用户反馈截图)。

---

## 1. 双链路解耦设计

```mermaid
flowchart LR
    subgraph Uplink ["上行批次收集链路 (全局单活跃批次)"]
        S1["子平台前端/后端"] -->|"POST /feedbacks/publish"| FB["Redis 批次暂存 + data/feedback/file"]
        OPS1["ops-platform"] -->|"channel-switch / pull / resource / ack"| FB
    end
    subgraph Downlink ["下行处理结果链路 (按子平台独立 FIFO)"]
        OPS2["ops-platform"] -->|"POST /feedback-results/publish"| FQ["Redis 子平台独立结果队列"]
        FQ -->|"POST /feedback-results/pull & ack"| S2["目标业务子平台"]
    end
```

- **上行链路按批次管理**：任意时刻全局最多存在一个未结清活跃批次 `batch_id`；通道关闭后重开（在未 `ack` 前）会续接原 `batch_id`，保证不会误删或中断本轮收集；整批结清 `ack` 必须先关闭通道，随后一次性清理本批 Redis 数据、唯一性索引与磁盘截图。
- **下行链路按目标子平台单条流转**：不按 `batch_id` 组织，每个目标业务子平台拥有独立的 FIFO 队列与单条认领租约；上行 `feedbacks/ack` 不会触碰或清除下行结果队列中的任何消息。

---

## 2. 角色权限与认证边界

- 所有接口复用 [dependencies.py](../../../app/router/dependencies.py) 的 `require_platform`，平台代号仅取自服务端会话令牌。
- 通过 `FEEDBACK_OPS_PLATFORM_CODE`（默认 `ops-platform`）区分角色：
  - `require_ops_platform`：保护 `channel-switch`、`feedbacks/pull`、`feedbacks/ack`、`resource/feedbacks/{file_id}`、`feedback-results/publish`，非运维平台一律返回 `403`。
  - `require_feedback_business_platform`：保护 `feedbacks/publish`、`feedback-results/pull`、`feedback-results/ack`，禁止运维平台自身调用业务子平台接口（返回 `403`）。
  - `GET /feedbacks/channel-status`：允许所有已认证平台（包含 `ops-platform`）探测通道状态。

---

## 3. Redis 键空间与 Lua 原子保障

实现位于 [redis_feedback.py](../../../app/infrastructure/redis_feedback.py)，全部多键读写都在 Redis Lua 脚本内原子完成，并将 Redis 异常统一转换为 `FeedbackStorageUnavailableError`（HTTP `503`）。

### 上行批次暂存键（`{feedback}` hash tag）

| 键模板 | 类型 | 用途 |
| --- | --- | --- |
| `<prefix>:{feedback}:channel` | Hash | 记录 `enabled`、`active_batch_id`、`created_at_unix`、`updated_at_unix`。 |
| `<prefix>:{feedback}:batch:<batch_id>:items` | Hash | 存储 `feedback_id -> 完整反馈 JSON`。 |
| `<prefix>:{feedback}:batch:<batch_id>:order` | List | 严格记录提交顺序，保证 `pull` 输出有序。 |
| `<prefix>:{feedback}:batch:<batch_id>:user-index` | Hash | `[source_platform_code, userid] -> feedback_id`，原子强制「一人一平台一批次限 1 条」。 |
| `<prefix>:{feedback}:batch:<batch_id>:requests` | Hash | `[source_platform_code, request_id] -> {fingerprint, payload}`，实现同内容幂等与异内容 `409` 拦截。 |
| `<prefix>:{feedback}:batch-ack:<batch_id>` | String (TTL) | 结批回执，保存 `deleted_feedback_count` 与 `files` 清单，支持清理中断后的幂等重试。 |

### 下行处理结果队列键（按 `{target_platform_code}` 隔离）

| 键模板 | 类型 | 用途 |
| --- | --- | --- |
| `<prefix>:feedback-result:{platform}:ready` | ZSet | 待认领 FIFO 队列，score 为 `0`，member 为 `20 位零填充序号:message_id`。 |
| `<prefix>:feedback-result:{platform}:payload` | Hash | 存储 `message_id -> 处理结果 JSON`。 |
| `<prefix>:feedback-result:{platform}:sequence` | String | 递增单调序号，避免浮点精度丢失并保持严格 FIFO。 |
| `<prefix>:feedback-result:{platform}:inflight` | Hash | 当前已认领未确认的消息状态与 `expires_at` 租约截止时间；过期后自动归还 `ready` 原位。 |
| `<prefix>:feedback-result:{platform}:active-feedbacks` | Hash | `feedback_id -> message_id`，防止同一 `(target_platform_code, feedback_id)` 未确认前重复发布。 |
| `<prefix>:feedback-result:{platform}:ack-receipt:<message_id>` | String (TTL) | 确认回执，支持重复 `ack` 幂等返回。 |

---

## 4. 截图存储与零残留策略

- 实现位于 [feedback_file.py](../../../app/service/feedback_file.py)，文件落盘至 `data/feedback/file/<file_id>.<file_extension>`，仅允许小写无点后缀 `png`、`jpg`、`jpeg`、`webp`。
- **落盘前拦截**：通道未开启时直接在内存/Redis 预检拦截，不写入任何磁盘文件。
- **失败与幂等零残留**：写盘过程中任意单张超限、取消或磁盘错误会回滚已写文件；若后续 Lua 脚本返回通道关闭、`409` 一人限一条、`409` 请求冲突、`429` 批次已满，或命中 `request_id` 幂等重放，`FeedbackService.publish` 均立即清理本次上传的冗余文件。
- **流式读取**：[resource.py](../../../app/service/resource.py) 使用 `O_NOFOLLOW`、`S_ISREG` 与 1 MiB 线程池分块读取，仅 `ops-platform` 可下载，下载行为无状态变更或删除副作用。

---

## 5. 配置项

配置加载逻辑位于 [app/config/feedback.py](../../../app/config/feedback.py)，环境变量汇总如下：

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `FEEDBACK_OPS_PLATFORM_CODE` | `ops-platform` | 运维平台代号，必须对应平台 YAML 的 `code`。 |
| `FEEDBACK_MAX_FILES` | `5` | 单条用户反馈最多附带截图数。 |
| `FEEDBACK_MAX_FILE_BYTES` | `10485760` | 单张反馈截图最大字节数（10 MiB）。 |
| `FEEDBACK_MAX_ITEMS_PER_BATCH` | `5000` | 单个活跃批次最多暂存的反馈条数。 |
| `FEEDBACK_BATCH_ACK_RECEIPT_TTL_SECONDS` | `86400` | 结批 `ack` 幂等回执保留秒数。 |
| `FEEDBACK_RESULT_MAX_PER_PLATFORM` | `1000` | 各子平台反馈处理结果队列容量上限。 |
| `FEEDBACK_RESULT_LEASE_SECONDS` | `300` | 单条结果认领租约秒数。 |
| `FEEDBACK_RESULT_RECEIPT_TTL_SECONDS` | `86400` | 单条结果 `ack` 幂等回执保留秒数（不能小于租约）。 |

---

## 6. 验证方式

本模块端到端集成测试位于 `tests/test_feedback.py`（使用随机 Redis 前缀和临时目录隔离），覆盖角色权限、通道状态机、并发限一条与零残留、截图流式下载与结批清理、下行结果队列租约与双链路解耦以及 OpenAPI 字段描述校验：

```bash
/Users/caicai/miniconda3/envs/middleware-service/bin/python -m unittest tests/test_feedback.py -v
```
