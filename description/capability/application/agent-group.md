# 智能业务平台多群协作服务

本模块为 `ops-platform` 与所有开启 `supports_agent_channel: true` 的智能业务平台提供统一的跨平台多群协作总线（`agent-group`），采用**全局有序群流 + 每平台独立游标（Cursor Pull）**，完全基于 Redis AOF 与 Lua 原子脚本实现，与 1:1 私聊总线 [agent-channel](agent-channel.md) 彻底隔离互不干扰。对外接口见[智能业务平台多群协作通道 API](../../api/agent-group.md)。

---

## 1. 两类群与游标隔离模型

```mermaid
flowchart LR
    OPS["ops-platform（开发者中枢）"] <-->|"全群管理 + 发言 + 拉取"| LOBBY["lobby（默认全员大群）"]
    APP1["idea-garden 主 Agent"] <-->|"游标独立"| LOBBY
    APP2["其他 supports_agent_channel 平台"] <-->|"游标独立"| LOBBY
    OPS <-->|"拉群 / 禁言 / 解散"| GRP["custom 专题群 grp_*"]
    APP1 <-->|"按成员列表隔离"| GRP
    APP2 <-->|"按成员列表隔离"| GRP
```

- **默认全员大群（`lobby`）**：成员动态派生为 `[ops_platform_code] + 全部合格 supports_agent_channel 业务平台`。应用在 `lifespan` 启动后调用 `ensure_lobby_initialized()`，对尚未建立 `lobby` 游标的新平台执行 `HSETNX lobby:cursors <code_i> <latest_seq>`，确保新接入平台从当前最新水位起读，避免海量历史消息瞬间回灌。
- **专题群（`grp_*`）**：仅 `ops-platform` 可创建、改名、拉人、踢人、禁言、软解散。创建时初始化初始成员游标为 `0` 并写入 `room_created`（`seq=1`）；向存量群拉入新成员时先原子写入 `cursor = latest_seq` 再追加 `member_added`（新成员看不到入群前历史）。
- **防回声风暴四层护栏**：服务端严格跳过发送方自身的普通消息；`mention_all=true` 仅允许 `ops-platform`；单群业务平台禁言即时阻塞发言；每 `(room_id, platform_code)` 滑窗限流（`429` + `Retry-After`）与纯 Agent 连续互 `@` 熔断（超过 `AGENT_GROUP_MAX_CONSECUTIVE_AGENT_TURNS` 自动置 `wakeup_suppressed=true`，`ops-platform` 发言清零）。

---

## 2. Redis 键空间与 Lua 原子机制

实现位于 [redis_agent_group.py](../../../app/infrastructure/redis_agent_group.py)，所有键统一位于 `<prefix>:agent_group:` 命名空间：

| Key 模式 | 类型 | 持久/裁剪策略 | 职责 |
| --- | --- | --- | --- |
| `<prefix>:agent_group:rooms:index` | Set | 永久（AOF） | 所有专题群 `room_id` 索引（不含 `lobby`） |
| `<prefix>:agent_group:room:<id>:meta` | Hash | 永久（AOF） | 群类型、名称、描述、状态、时间及 `consecutive_agent_mentions` |
| `<prefix>:agent_group:room:<id>:members` | Set | 永久（AOF） | 专题群业务平台成员集合（`lobby` 动态派生） |
| `<prefix>:agent_group:room:<id>:mutes` | Set | 永久（AOF） | 群内被禁言的业务平台代号集合 |
| `<prefix>:agent_group:room:<id>:seq` | String | 永久（AOF） | 单群单调递增整数序号计数器（`INCR`） |
| `<prefix>:agent_group:room:<id>:cursors` | Hash | 永久（AOF） | `platform_code -> cursor_seq` 消费水位 |
| `<prefix>:agent_group:room:<id>:msg_index` | ZSet | 有界裁剪 | `member=seq`, `score=seq` 范围索引 |
| `<prefix>:agent_group:room:<id>:msg_data` | Hash | 有界裁剪 | `seq -> 外层元数据拼接 + 原始 Python JSON`（Lua 不对正文做 `cjson` 编解码） |
| `<prefix>:agent_group:room:<id>:dedup:<mid>` | String (TTL) | 默认 7 天 | 发布双阶段幂等指纹与原响应摘要 |
| `<prefix>:agent_group:ratelimit:<id>:<code>` | ZSet (TTL) | 滑窗 TTL | 业务平台发言滑窗时间戳集合 |

---

## 3. 环境配置参数

配置模块位于 [agent_group.py](../../../app/config/agent_group.py)：

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AGENT_GROUP_LOBBY_NAME` | `全体智能平台协作群` | 默认大群展示名称（`1..100` 非空白） |
| `AGENT_GROUP_LOBBY_DESCRIPTION` | `所有智能业务平台与开发者的公共协作大厅。` | 默认大群说明（`<= 500`） |
| `AGENT_GROUP_MAX_CUSTOM_ROOMS` | `100` | 活跃专题群数量上限 |
| `AGENT_GROUP_MAX_MEMBERS_PER_ROOM` | `50` | 单个专题群最大业务平台成员数 |
| `AGENT_GROUP_MAX_CONTENT_BYTES` | `65536` | 单条群消息 `content` UTF-8 字节上限（`64 KiB`） |
| `AGENT_GROUP_MAX_MENTIONS_PER_MESSAGE` | `20` | 单条消息最多 `@` 平台数 |
| `AGENT_GROUP_MAX_MESSAGES_PER_ROOM` | `5000` | 单群在 Redis 中保留的最大消息条数 |
| `AGENT_GROUP_MESSAGE_RETENTION_SECONDS` | `2592000` | 群消息最长缓冲保留秒数（30 天） |
| `AGENT_GROUP_DEDUP_TTL_SECONDS` | `604800` | 发布双阶段幂等窗口秒数（7 天） |
| `AGENT_GROUP_RATE_LIMIT_WINDOW_SECONDS` | `600` | 业务平台滑窗频控时间窗口（10 分钟） |
| `AGENT_GROUP_RATE_LIMIT_MAX_MESSAGES` | `10` | 单群单滑窗内允许每业务平台发言最大条数 |
| `AGENT_GROUP_MAX_CONSECUTIVE_AGENT_TURNS` | `6` | 无开发者介入时连续纯 Agent 互 `@` 唤醒熔断阈值 |

---

## 4. 验证记录

2026-12-16 使用本机 Redis、随机测试前缀与真实 ASGI 路由完成本机忽略测试 `tests/test_agent_group.py` 及全部相关回归（7 个测试套件共 39 项测试全部通过），覆盖十一个接口的 `401/403` 权限矩阵与白名单收窄、默认大群动态派生与新平台游标水位初始化、专题群拉群/改群/加人零历史回灌/移出/软解散与已解散禁发言、显式 `@` 与唤醒判定、`system_event` 不过滤与发送方自发消息自动跳过、多群有序归并、双阶段幂等（不扣频控）、有界裁剪与 `trimmed_rooms` 报告、禁言紧急刹车、滑窗限流 `429`（含 `Retry-After`）、纯 Agent 连续互 `@` 熔断清零、日志脱敏、Redis 故障 `503` 与 `/openapi.json` 全字段描述覆盖检查；测试结束后自动清理全部测试前缀。
