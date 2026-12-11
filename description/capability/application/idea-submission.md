# 创意提审与处理结果双向队列服务

本模块为「创意园（`idea-garden`）」与「运维平台（`ops-platform`）」提供纯 JSON 双向 Redis FIFO 队列，实现创意打包提审、多阶段审批与落地状态的解耦流转；完全复用异步 Redis + Lua 原子脚本架构，无需持久化磁盘文件，也不触碰 RabbitMQ Stream 拓扑。对外 HTTP 契约见[创意提审与处理结果 API](../../api/idea-submission.md)。

---

## 1. 双向通道架构

```mermaid
flowchart LR
    subgraph Uplink ["上行提审队列 ({idea-submission})"]
        IG1["idea-garden"] -->|"POST /idea-submissions/publish (按 submission_id 去重)"| Q1["Redis FIFO + 租约"]
        Q1 -->|"POST /idea-submissions/pull & ack"| OPS1["ops-platform"]
    end
    subgraph Downlink ["下行处理结果队列 ({idea-submission-result})"]
        OPS2["ops-platform"] -->|"POST /idea-submission-results/publish (按 submission_id+status 去重)"| Q2["Redis FIFO + 租约"]
        Q2 -->|"POST /idea-submission-results/pull & ack"| IG2["idea-garden"]
    end
```

---

## 2. 角色权限与启动校验

- 所有接口复用 [dependencies.py](../../../app/router/dependencies.py) 的 `require_platform`，调用方 `platform_code` 仅从服务端有效平台会话令牌解析：
  - `require_idea_garden_platform`：读取 `application.state.idea_submission_source_platform_code`（来自 `IDEA_SUBMISSION_SOURCE_PLATFORM_CODE`，默认 `idea-garden`），保护 `idea-submissions/publish` 与 `idea-submission-results/pull|ack`。
  - `require_ops_platform`：复用 `application.state.ops_platform_code`（来自 `FEEDBACK_OPS_PLATFORM_CODE`，默认 `ops-platform`），保护 `idea-submissions/pull|ack` 与 `idea-submission-results/publish`。
  - 其余平台（含 `registry`、`contract-pheno`、`knowledge-accumulation` 等）调用以上任意接口一律返回 `403`。
- 应用启动时要求 `IDEA_SUBMISSION_SOURCE_PLATFORM_CODE != FEEDBACK_OPS_PLATFORM_CODE`；在执行 `publish` 时检查对端消费平台必须存在于 `platform.yaml` 配置白名单中（不存在时返回 `422`）。

---

## 3. Redis 键空间与 Lua 原子机制

实现位于 [redis_idea_submission.py](../../../app/infrastructure/redis_idea_submission.py)，两条队列共用同一通用实现 `RedisIdeaFifoQueueStore`，通过不同 hash tag 彻底隔离：

- 上行提审队列：`<prefix>:{idea-submission}:*`
- 下行结果队列：`<prefix>:{idea-submission-result}:*`

| 键后缀 | 类型 | 用途 |
| --- | --- | --- |
| `:ready` | ZSet | 待认领严格 FIFO 队列；`score=0`，member 为 `20 位零填充单调序号:message_id`。 |
| `:payload` | Hash | 存储 `message_id -> 纯 UTF-8 JSON 字符串`（**Lua 不对载荷正文执行 `cjson.decode/encode`**，避免 2 MiB Markdown 解析损耗及空数组 `[]` 畸变为空对象 `{}`）。 |
| `:meta` | Hash | 存储 `message_id -> "<timestamp_unix>\n<encoded_dedup_key>"`，供 `pull` 返回服务端入队时间及 `ack` 精确清理去重键。 |
| `:sequence` | String | 递增单调序列号。 |
| `:inflight` | Hash | 当前租约在途条目（`message_id`、`member`、`score`、`expires_at` 毫秒时间戳）；超时后由下一次 `pull` 原子归还原 `member` 到 `ready` 队头，防止乱序。 |
| `:active-dedup` | Hash | `encoded_dedup_key -> message_id`，拦截待拉取/在途期间同业务键重复发布（返回 `409` 及已有 `message_id`）。 |
| `:ack-receipt:<message_id>` | String (TTL) | 确认回执，在 `receipt_ttl_seconds` 内重复 `ack` 幂等返回 `duplicate: true`。 |
| `:dedup-receipt:<dedup_key>` | String (TTL) | 去重回执，在 `receipt_ttl_seconds` 内以同一去重键重发仍返回 `409` 及原 `message_id`，防止消费者刚确认后生产端网络重试产生重复投递。 |

去重键在 Python 侧以 `urllib.parse.quote(..., safe="")` 编码避免特殊字符和分隔符冲突：上行提审使用 `quote(submission_id)`，下行结果使用 `f"{quote(submission_id)}:{status}"`。

---

## 4. 业务校验与配置参数

服务层与校验模型位于 [idea_submission.py](../../../app/service/idea_submission.py)，配置加载位于 [idea_submission.py](../../../app/config/idea_submission.py)：

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `IDEA_SUBMISSION_SOURCE_PLATFORM_CODE` | `idea-garden` | 创意园平台代号，必须符合合法平台代号格式且存在于 `platform.yaml`。 |
| `IDEA_SUBMISSION_QUEUE_MAX_SIZE` | `1000` | 单通道 FIFO 队列最大待确认条目数（上行与下行各自独立计算）。 |
| `IDEA_SUBMISSION_LEASE_SECONDS` | `300` | 单条认领租约秒数；在途重复 `pull` 自动续期至当前时刻加该秒数。 |
| `IDEA_SUBMISSION_RECEIPT_TTL_SECONDS` | `86400` | `ack` 回执与同键去重回执保留秒数，不能小于 `IDEA_SUBMISSION_LEASE_SECONDS`。 |

上行提审载荷强校验包括：`previous_version_no < from_version_no <= to_version_no`、`versions` 严格递增连续覆盖 `from_version_no..to_version_no`、单版 `markdown_content` UTF-8 不超过 `200 KiB`、整包总计不超过 `2 MiB`、64 位小写十六进制 `sha256`、以及拒绝数字/布尔值和无时区 `datetime`。

---

## 5. 验证记录

2026-12-08 使用本机 Redis、随机测试前缀与真实 ASGI 路由完成本机忽略测试 `tests/test_idea_submission.py` 及相关回归（共 27 项测试全部通过），覆盖六个接口的 `401/403` 权限隔离、上行 `submission_id` 与下行 `(submission_id, status)` 去重、严格 FIFO 顺序、单条租约续期与过期归还队头、回执幂等与 `409`/`429`/`422`/`503` 边界、单版 `200 KiB` 与整包 `2 MiB` UTF-8 限制、OpenAPI 嵌套 Schema 字段描述完整性，以及反馈、用户画像、用户基础资料与平台配置回归；测试结束后自动清理全部测试前缀。
